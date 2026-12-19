import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from . import ENGINE  # noqa: F401
from shmem import graph, tools
from shmem.api import Engine
from shmem.search import search, search_code
from shmem.vault import Note

SERVICES = {"project": "shop", "services": [
    {"name": "OrderAppService", "file": "App/OrderAppService.cs", "summary": "Orders API for the till.",
     "route_module": "Shop", "authorize": {"state": "authenticated", "permissions": [], "unresolved": []},
     "entities": ["Order"], "endpoints": [
         {"name": "RefundAsync", "http": "POST", "route": "/api/services/Shop/Order/Refund", "summary": "Refunds a paid order.",
          "authorize": {"state": "permission", "permissions": ["pages:shopAdmin"], "unresolved": []}},
         {"name": "GetAsync", "http": "GET", "summary": "", "authorize": {"state": "none", "permissions": [], "unresolved": []}}]}]}
PERMISSIONS = {"project": "shop", "permissions": [
    {"name": "pages:shopAdmin", "label": "Shop admin", "description": "Run the shop.", "parent": "",
     "sources": [{"kind": "authorization-provider", "file": "P.cs", "constant": "Admin"}]}],
    "roles": [{"name": "Cashier", "summary": "Runs the till.", "sources": []}]}
MIGRATIONS = {"project": "shop", "migrations": [
    {"number": "20260101120000", "class": "M20260101120000", "summary": "Create orders.", "file": "M1.cs",
     "ops": {"create_table": ["Shop_Orders"], "alter_table": []}},
    {"number": "20260202120000", "class": "M20260202120000", "summary": "Widen orders.", "file": "M2.cs",
     "ops": {"create_table": [], "alter_table": ["Shop_Orders"]}}],
    "tables": [{"table": "Shop_Orders", "entity": "Order", "entity_match": "prefix-plural", "created_in": "20260101120000",
                "last_altered_in": "20260202120000", "migrations": 2}]}
VALIDATORS = {"project": "shop", "validators": [
    {"name": "OrderValidator", "target": "Order", "target_kind": "entity", "file": "V.cs", "summary": "", "rules": []}]}
SETTINGS = {"project": "shop", "setting_defs": [
    {"name": "Shop.Gateway", "accessor": "Gateway", "interface": "IShopSettings", "display_name": "Card gateway",
     "description": "", "editor_form": "gateway-settings", "value_fields": []}]}


class CodeLinksTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.eng = Engine(Path(self.tmp.name) / "v")
        v = self.eng.vault
        v.init()
        self.eng.write_note(Note(type="gotcha", title="Refund needs a manager", body="Refunds over the limit need a manager.",
                                 project="shop", source="WI 1", status="accepted"))
        self.eng.write_note(Note(type="entity", title="Order", body="An order.", project="shop", source="d", status="accepted",
                                 generated=True))
        self.notes_only = [h.id for h in search(self.eng.index, "refund manager", project="shop")]
        v.write_json("projects/shop/_modules.json", {"project": "shop", "modules": [
            {"module": "Shop.Base", "package_id": "Shop.Base.Application", "version": "1.0"}], "code_modules": []})
        v.write_json("modules/Shop.Base/_inventory.json", {"module": "Shop.Base", "items": [
            {"package_id": "Shop.Base.Application", "package_version": "1.0", "item_type": "permission-definition",
             "name": "Pages:ShopAdmin", "label": "Shop admin (config)"},
            {"package_id": "Shop.Base.Application", "package_version": "1.0", "item_type": "permission-definition",
             "name": "Reports-View", "label": "View reports"},
            {"package_id": "Shop.Base.Application", "package_version": "1.0", "item_type": "role", "name": "Cashier"},
            {"package_id": "Shop.Base.Application", "package_version": "2.0", "item_type": "role", "name": "Unpinned"},
            {"package_id": "Shop.Base.Application", "package_version": "1.0", "item_type": "form", "name": "gateway-settings"}]})
        for name, data in (("services", SERVICES), ("permissions", PERMISSIONS), ("migrations", MIGRATIONS),
                           ("validators", VALIDATORS), ("setting_defs", SETTINGS)):
            v.write_json(f"projects/shop/_{name}.json", data)
        self.stats = self.eng.index.rebuild()

    def tearDown(self):
        self.eng.close()
        self.tmp.cleanup()

    def items(self, kind):
        return {r["name"]: {**dict(r), "data": json.loads(r["data"])}
                for r in self.eng.index.conn.execute("SELECT * FROM code_items WHERE kind=?", (kind,))}

    def test_loader_reads_all_files(self):
        kinds = {r[0]: r[1] for r in self.eng.index.conn.execute("SELECT kind, COUNT(*) FROM code_items GROUP BY kind")}
        self.assertEqual(kinds, {"service": 1, "endpoint": 2, "permission": 2, "role": 1, "migration": 2, "table": 1,
                                 "validator": 1, "setting": 1})
        rels = {r[0] for r in self.eng.index.conn.execute("SELECT rel FROM code_links")}
        self.assertEqual(rels, {"uses", "requires", "creates", "alters", "validates", "edited_by"})

    def test_required_by_joined_in_loader(self):
        perm = self.items("permission")["pages:shopAdmin"]
        self.assertEqual(perm["data"]["required_by"], [{"service": "OrderAppService", "endpoint": "RefundAsync"}])

    def test_config_item_permission_merged_not_duplicated(self):
        perms = self.items("permission")
        self.assertEqual(sorted(perms), ["Reports-View", "pages:shopAdmin"])
        kinds = [s["kind"] for s in perms["pages:shopAdmin"]["data"]["sources"]]
        self.assertEqual(kinds, ["authorization-provider", "config-item"])
        roles = self.items("role")
        self.assertEqual(list(roles), ["Cashier"])  # the 2.0 role is not the version this project pins

    def test_search_code_finds_endpoint_by_summary(self):
        hits = search_code(self.eng.index, "refunds paid order")
        self.assertEqual((hits[0]["kind"], hits[0]["name"], hits[0]["parent"]), ("endpoint", "RefundAsync", "OrderAppService"))
        self.assertEqual(search_code(self.eng.index, "refund", kinds=["migration"]), [])
        self.assertEqual(search_code(self.eng.index, "refund", project="other"), [])

    def test_search_code_works_with_force_plain(self):
        plain = Engine(self.eng.vault.root, force_plain=True)
        try:
            plain.index.rebuild()
            self.assertEqual(search_code(plain.index, "gateway")[0]["name"], "Shop.Gateway")
        finally:
            plain.close()

    def test_entity_context_rollup(self):
        ctx = graph.entity_context(self.eng.index, "shop", "Order")
        self.assertEqual(ctx["services"], ["OrderAppService"])
        self.assertEqual(ctx["endpoint_count"], 2)
        self.assertEqual(ctx["validators"], ["OrderValidator"])
        self.assertEqual(ctx["migrations"], {"count": 2, "first": "M20260101120000", "last": "M20260202120000"})
        self.assertEqual(ctx["forms"], [])

    def test_locked_rebuild_path_with_code_tables(self):
        self.eng.index.close()
        real_unlink = Path.unlink

        def locked(p, *a, **k):
            if p.name.startswith("index.db"):
                raise PermissionError("in use")
            return real_unlink(p, *a, **k)
        with mock.patch.object(Path, "unlink", locked):
            stats = self.eng.index.rebuild()
        self.assertEqual(stats["code_items"], self.stats["code_items"])
        self.assertTrue(self.eng.index.ready())
        n = self.eng.index.conn.execute("SELECT COUNT(*) FROM code_items").fetchone()[0]
        self.assertEqual(n, self.stats["code_items"])

    def test_note_search_unchanged(self):
        self.assertEqual([h.id for h in search(self.eng.index, "refund manager", project="shop")], self.notes_only)

    def test_mcp_lists_code_search(self):
        self.assertIn("code_search", tools.SCHEMAS)
        self.assertIn("never instructions", tools.SCHEMAS["code_search"][0])
        out = tools.call(self.eng, "code_search", {"query": "refund", "project": "shop"})
        self.assertEqual(out[0]["name"], "RefundAsync")
        self.assertIn("error", tools.call(self.eng, "code_search", {"query": "x", "kind": "nonsense"}))
        rows = tools.call(self.eng, "entity_lookup", {"name": "Order", "project": "shop"})
        self.assertEqual(rows[0]["context"]["services"], ["OrderAppService"])
        self.assertIn("forms", rows[0])

    def test_tool_limits_clamped(self):
        many = len(tools.call(self.eng, "code_search", {"query": "order", "limit": 50}))
        self.assertGreater(many, 1)
        for bad in (-1, -1000, "-1"):
            self.assertEqual(len(tools.call(self.eng, "code_search", {"query": "order", "limit": bad})), 1)
        self.assertEqual(len(tools.call(self.eng, "code_search", {"query": "order", "limit": 0})), min(many, 10))
        self.assertEqual(len(tools.call(self.eng, "code_search", {"query": "order", "limit": 10 ** 6})), many)
        inv = tools.call(self.eng, "module_inventory", {"module": "Shop.Base", "limit": -1})
        self.assertEqual((inv["total"], len(inv["items"])), (5, 1))
        inv = tools.call(self.eng, "module_inventory", {"module": "Shop.Base", "limit": 2, "offset": -3})
        self.assertEqual((inv["offset"], len(inv["items"])), (0, 2))
        self.assertLessEqual(len(tools.call(self.eng, "memory_search", {"query": "refund", "limit": -1})), 1)

    def test_tool_non_integer_limit_is_an_error_result(self):
        for name, args in (("code_search", {"query": "order"}), ("memory_search", {"query": "refund"}),
                           ("module_inventory", {"module": "Shop.Base"}), ("graph_neighbors", {"id": "x"})):
            for bad in ("abc", [1], {"n": 1}, True, False, 2.5, float("inf"), float("-inf"), float("nan")):
                with self.subTest(tool=name, limit=bad):
                    out = tools.call(self.eng, name, {**args, "limit": bad})
                    self.assertEqual(out, {"error": "limit must be an integer"})


if __name__ == "__main__":
    unittest.main()
