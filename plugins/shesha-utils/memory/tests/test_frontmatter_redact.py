import unittest

from . import ENGINE  # noqa: F401  (side effect: sys.path)
from shmem import frontmatter, redact


class FrontmatterTests(unittest.TestCase):
    def test_round_trip(self):
        meta = {"id": "n-1", "type": "rule", "modules": ["A.B", "C"], "generated": True,
                "title": 'He said "hi": ok', "source": "", "shesha_version": "0.46.6"}
        text = frontmatter.dump(meta, "Body line\n")
        parsed, body = frontmatter.parse(text)
        self.assertEqual(parsed["modules"], ["A.B", "C"])
        self.assertIs(parsed["generated"], True)
        self.assertEqual(parsed["title"], 'He said "hi": ok')
        self.assertEqual(parsed["source"], "")
        self.assertEqual(parsed["shesha_version"], "0.46.6")
        self.assertEqual(body, "Body line\n")

    def test_no_frontmatter(self):
        meta, body = frontmatter.parse("just text")
        self.assertEqual(meta, {})
        self.assertEqual(body, "just text")

    def test_inline_list_with_quotes_and_empty(self):
        meta, _ = frontmatter.parse('---\nmodules: ["a, b", c]\nempty: []\n---\nx')
        self.assertEqual(meta["modules"], ["a, b", "c"])
        self.assertEqual(meta["empty"], [])

    def test_dump_is_deterministic(self):
        a = frontmatter.dump({"b": "1", "id": "x", "a": "2"}, "")
        b = frontmatter.dump({"a": "2", "id": "x", "b": "1"}, "")
        self.assertEqual(a, b)


class RedactTests(unittest.TestCase):
    CASES = [
        "password = hunter2secret",
        "Password: 'p@ss w0rd!'",
        'api_key="abcd1234abcd1234"',
        "Server=db;Database=x;User Id=sa;Password=Sup3rS3cret;",
        "Authorization: Bearer abcdefghijklmnop1234567890",
        "token: ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijk",
        "https://user:s3cretpass@example.com/x",
        "key AKIAABCDEFGHIJKLMNOP end",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----",
        "client_secret=0123456789abcdef",
        "SMTP_PASSWORD=Zx9Qw8Er7Ty",
        "DB_PASSWORD: Zx9Qw8Er7Ty",
        "API_TOKEN=Zx9Qw8Er7Ty",
        "DbPassword=Zx9Qw8Er7Ty",
        "SharedAccessKey=Zx9Qw8Er7Ty",
        '{"accessToken": "Zx9Qw8Er7Ty"}',
    ]
    SECRETS = ["hunter2secret", "p@ss w0rd!", "abcd1234abcd1234", "Sup3rS3cret", "abcdefghijklmnop1234567890",
               "ghp_abcdefghijklmnopqrstuvwxyz0123456789", "eyJhbGciOiJIUzI1NiJ9", "s3cretpass",
               "AKIAABCDEFGHIJKLMNOP", "MIIabc", "0123456789abcdef", "Zx9Qw8Er7Ty"]

    def test_every_case_is_scrubbed(self):
        for text in self.CASES:
            out, n = redact.redact(text)
            self.assertGreater(n, 0, text)
            for secret in self.SECRETS:
                self.assertNotIn(secret, out, text)

    def test_clean_text_untouched(self):
        text = "The token budget is a design note. Use the password reset flow, see [[Auth]]."
        out, n = redact.redact(text)
        self.assertEqual(out, text)
        self.assertEqual(n, 0)

    def test_json_stays_valid(self):
        import json
        data = {"a": "password=abc12345", "b": ["token: ghp_abcdefghijklmnopqrstuvwxyz0123456789"], "n": 3}
        out = json.loads(json.dumps(redact.redact_json(data)))
        self.assertNotIn("abc12345", json.dumps(out))
        self.assertEqual(out["n"], 3)

    def test_idempotent(self):
        once, _ = redact.redact("password=abc12345")
        twice, n2 = redact.redact(once)
        self.assertEqual(once, twice)
        self.assertEqual(n2, 0)


if __name__ == "__main__":
    unittest.main()
