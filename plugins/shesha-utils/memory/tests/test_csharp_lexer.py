import json
import textwrap
import unittest

from . import ENGINE  # noqa: F401
from shmem.extractors import csharp, services
from tests.csharp_repo import context


def parse(text: str):
    text = textwrap.dedent(text)
    m = csharp.mask(text)
    return text, m, csharp.types(m, text)


class LexerTests(unittest.TestCase):
    def test_mask_verbatim_interpolated(self):
        text = 'var s = $@"{{ class Fake {{ ""x"" }}"; class Real { }'
        m = csharp.mask(text)
        self.assertEqual(len(m), len(text))
        self.assertEqual([t.name for t in csharp.types(m, text)], ["Real"])

    def test_mask_nested_string_in_interpolation_hole(self):
        text = 'var s = $"a {(x ? "}" : "{")} b"; class Real { void M() { } }'
        m = csharp.mask(text)
        self.assertEqual(len(m), len(text))
        self.assertEqual(m.count("{"), m.count("}"))
        self.assertEqual([t.name for t in csharp.types(m, text)], ["Real"])

    def test_block_comment_and_char_literal(self):
        text = "/* class Hidden { */ class Real { char a = '{'; char b = '\\''; // class Nope {\n }"
        m = csharp.mask(text)
        self.assertEqual(len(m), len(text))
        decls = csharp.types(m, text)
        self.assertEqual([t.name for t in decls], ["Real"])
        self.assertEqual(decls[0].body_span[1], len(text) - 1)

    def test_raw_string(self):
        text = 'var s = """\n  class Fake { "quoted" }\n  """; class Real { }'
        m = csharp.mask(text)
        self.assertEqual(len(m), len(text))
        self.assertEqual([t.name for t in csharp.types(m, text)], ["Real"])
        self.assertEqual(csharp.read_literal(text, text.index('"""')), '  class Fake { "quoted" }\n  ')

    def test_preprocessor_line_with_apostrophe(self):
        text = "#region Can't stop\nclass Real { }\n#endregion"
        m = csharp.mask(text)
        self.assertEqual([t.name for t in csharp.types(m, text)], ["Real"])

    def test_file_scoped_namespace(self):
        _, _, decls = parse("""
            namespace Acme.Orders;
            public class Order { }
            """)
        self.assertEqual(decls[0].namespace, "Acme.Orders")
        _, _, decls = parse("""
            namespace Acme { namespace Inner { class A { } } }
            """)
        self.assertEqual(decls[0].namespace, "Acme.Inner")

    def test_members_depth_one_only(self):
        text, m, decls = parse("""
            class Svc
            {
                /// <summary>Does <c>it</c>.</summary>
                [HttpGet("x")]
                public async Task<List<int>> GetAsync(Guid id, int top = 5)
                {
                    Func<int, int> f = x => { return x; };
                    int Local(int y) { return y; }
                    return null;
                }
                public string Name { get; set; } = "n";
                private const string Key = "k";
                public Svc(IRepository<Order, Guid> repo) : base() { }
            }
            """)
        mems = csharp.members(decls[0], m, text)
        self.assertEqual([(x.kind, x.name) for x in mems],
                         [("method", "GetAsync"), ("property", "Name"), ("field", "Key"), ("ctor", "Svc")])
        get = mems[0]
        self.assertEqual(get.return_type, "Task<List<int>>")
        self.assertEqual(get.params, ["Guid id", "int top"])
        self.assertEqual(get.doc, "Does it.")
        self.assertEqual(get.attrs, [{"name": "HttpGet", "args": [{"literal": "x"}]}])

    def test_where_class_constraint_is_not_a_type(self):
        _, _, decls = parse("class Repo<T> where T : class, new() { }")
        self.assertEqual([t.name for t in decls], ["Repo"])

    def test_const_resolve_cross_file_and_alias(self):
        ctx = context({
            "A/A.csproj": "",
            "A/Names.cs": 'namespace A { public static class Names { public const string Admin = "pages:admin"; '
                          'public const string Both = Admin + ":all"; } }',
            "A/Svc.cs": "namespace A { public class Svc { private const string Local = Names.Admin; } }",
        })
        self.assertEqual(ctx.consts.resolve("Names.Admin"), "pages:admin")
        self.assertEqual(ctx.consts.resolve("Local", "Svc"), "pages:admin")
        self.assertEqual(ctx.consts.resolve("Names.Both"), "pages:admin:all")
        self.assertEqual(ctx.consts.resolve("nameof(Names.Admin)"), "Admin")
        self.assertIsNone(ctx.consts.resolve("Unknown.Thing"))

    def test_unreferenced_const_absent(self):
        ctx = context({
            "A/A.csproj": "",
            "A/Keys.cs": 'namespace A { public static class Keys { public const string ApiKey = "zz-unreferenced-value"; } }',
            "A/OrderAppService.cs": "namespace A { [AbpAuthorize] public class OrderAppService : SheshaAppServiceBase "
                                    "{ public Task GetAsync() { return null; } } }",
        })
        out = json.dumps(services.extract(ctx))
        self.assertNotIn("zz-unreferenced-value", out)
        self.assertIn("OrderAppService", out)

    def type_attrs(self, text: str) -> dict:
        _, _, decls = parse(text)
        return {t.name: [a["name"] for a in t.attrs] for t in decls}

    def test_type_attribute_after_brace_on_same_line(self):
        self.assertEqual(self.type_attrs("namespace A { [X(1)] public class C { } }")["C"], ["X"])

    def test_type_attribute_after_previous_type_on_same_line(self):
        self.assertEqual(self.type_attrs("public class B { } [X(1)] public class C { }"), {"B": [], "C": ["X"]})

    def test_type_attribute_after_using_on_same_line(self):
        self.assertEqual(self.type_attrs("using Y; [X(1)] public class C { }")["C"], ["X"])

    def test_two_attribute_lists_on_one_line(self):
        self.assertEqual(self.type_attrs("namespace A { [X] [Z(2)] public class C { } }")["C"], ["X", "Z"])

    def test_attribute_after_preprocessor_lines_kept(self):
        self.assertEqual(self.type_attrs("namespace A {\n#region R\n[X] public class C { }\n#endregion\n}")["C"], ["X"])
        self.assertEqual(self.type_attrs("#if DEBUG\n[X]\n#endif\npublic class C { }")["C"], ["X"])

    def test_assembly_attribute_not_given_to_next_type(self):
        self.assertEqual(self.type_attrs('[assembly: TablePrefix("A_")]\n[X] public class C { }')["C"], ["X"])
        self.assertEqual(self.type_attrs('[assembly: TablePrefix("A_")]\npublic class C { }')["C"], [])

    def test_array_typed_member_before_type_is_not_an_attribute(self):
        attrs = self.type_attrs("class O { int[] a = new int[2]; } class C { }")
        self.assertEqual(attrs, {"O": [], "C": []})


if __name__ == "__main__":
    unittest.main()
