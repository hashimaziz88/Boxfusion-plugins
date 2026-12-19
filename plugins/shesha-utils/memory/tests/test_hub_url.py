import json
import tempfile
import unittest
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem import config, hub_url


class HubUrlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "repo" / "sub"
        self.dir.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def resolve(self, **kw):
        kw.setdefault("env", {})
        return hub_url.resolve(cwd=self.dir, **kw)

    def test_default_is_local(self):
        self.assertEqual(self.resolve(), ("http://localhost:21021", "default (local)"))

    def test_dotenv_beats_default_and_is_found_in_a_parent(self):
        (self.dir.parent / ".env").write_text("OTHER=1\nSHMEM_HUB_URL=https://hub.example.com/\nSHMEM_HUB_TOKEN=nope\n")
        url, src = self.resolve()
        self.assertEqual(url, "https://hub.example.com")
        self.assertTrue(src.endswith(".env"))

    def test_appsettings_url_is_used_and_only_the_url_is_read(self):
        (self.dir.parent / "appsettings.json").write_text(json.dumps({
            "KnowledgeHub": {"Url": "https://hub.internal:5001", "Token": "never-read"}, "App": {"ServerRootAddress": "http://localhost:21021"}}))
        self.assertEqual(self.resolve()[0], "https://hub.internal:5001")

    def test_precedence(self):
        (self.dir / ".env").write_text("SHMEM_HUB_URL=https://dotenv.example.com\n")
        (self.dir / "appsettings.json").write_text(json.dumps({"KnowledgeHub": {"Url": "https://appsettings.example.com"}}))
        self.assertEqual(self.resolve()[0], "https://dotenv.example.com")
        self.assertEqual(self.resolve(env={"SHMEM_HUB_URL": "https://env.example.com"})[0], "https://env.example.com")
        self.assertEqual(self.resolve(explicit="https://arg.example.com", env={"SHMEM_HUB_URL": "https://env.example.com"})[0],
                         "https://arg.example.com")

    def test_credentials_and_bad_schemes_are_refused(self):
        (self.dir / ".env").write_text("SHMEM_HUB_URL=https://user:pass@hub.example.com\n")
        self.assertEqual(self.resolve()[1], "default (local)")
        self.assertIsNone(hub_url.clean("ftp://hub"))
        self.assertIsNone(hub_url.clean("not a url"))

    def test_plugin_option_applies_only_when_not_the_default(self):
        self.assertEqual(self.resolve(plugin_option="https://opt.example.com")[0], "https://opt.example.com")
        self.assertEqual(self.resolve(plugin_option="http://localhost:21021")[1], "default (local)")

    def test_settings_carry_url_and_backend(self):
        (self.dir / ".env").write_text("SHMEM_HUB_URL=https://hub.example.com\n")
        s = config.load(env={"SHMEM_VAULT": str(self.dir / "v"), "SHMEM_MCP_BACKEND": "hub"}, cwd=self.dir)
        self.assertEqual((s.hub_url, s.mcp_backend), ("https://hub.example.com", "hub"))
        self.assertEqual(config.load(env={}, cwd=self.dir / "x" if False else self.dir).mcp_backend, "local")


if __name__ == "__main__":
    unittest.main()
