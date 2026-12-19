import json
import sys
import tempfile
import unittest
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem import migrate
from shmem.api import Engine


def write(p: Path, text: str):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


class MigrateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.home = base / "home"
        d = self.home / ".claude" / "project-dictionary" / "lakesidecrm"
        write(d / "entities.json", json.dumps([
            {"name": "LBAccount", "friendlyName": "Account", "base": "FullAuditedEntity<Guid>", "summary": "An account.",
             "file": "LBAccount.cs", "table": "Crm_Accounts", "module": "LakeSide.Crm.Domain", "kind": "entity",
             "properties": [{"name": "Name", "type": "string", "collection": False, "nullable": False, "doc": "n",
                             "limits": ["max 100"], "kind": "text"}]}]))
        write(d / "rules.json", json.dumps([{"title": "Two approvers", "text": "Loans need two approvers.",
                                             "entities": ["LBAccount"], "source": "WI 1234"}]))
        write(d / "links.json", json.dumps([{"title": "Wiki home", "url": "https://example.com/wiki", "note": "start"}]))
        write(d / "reflists.json", json.dumps([{"name": "RefListX", "listName": "X", "items": []}]))
        write(self.home / ".claude" / "script-vault" / "index.json", json.dumps({
            "projects": {"lakesidecrm": {"local": {"url": "http://localhost:21021", "scripts": {
                "reset-db": {"description": "Reset the DB", "risk": "destructive"}}}}}}))
        self.src = base / "old-vault"
        write(self.src / "decisions" / "Use Hangfire.md", "# Use Hangfire\nRetries use Hangfire. password=Sup3rS3cret\n")
        write(self.src / ".obsidian" / "app.json", "{}")
        self.vault = base / "vault"
        self.eng = Engine(self.vault)
        self.eng.vault.init()

    def tearDown(self):
        self.eng.close()
        self.tmp.cleanup()

    def run_migrate(self):
        return migrate.migrate(self.eng, home=self.home, source_vault=self.src)

    def test_imports_everything_and_is_rerunnable(self):
        first = self.run_migrate()
        notes = {n.title: n for n in self.eng.vault.iter_notes()}
        self.assertEqual(notes["Two approvers"].status, "accepted")
        self.assertEqual(notes["Two approvers"].project, "lakesidecrm")
        self.assertEqual(notes["LBAccount"].type, "entity")
        self.assertEqual(notes["Use Hangfire"].status, "inbox")
        self.assertIn("Wiki home", notes)
        self.assertTrue((self.vault / "projects/lakesidecrm/_entities.json").exists())
        self.assertTrue((self.vault / "projects/lakesidecrm/_scripts.json").exists())
        self.assertGreaterEqual(first["notes"], 4)
        second = self.run_migrate()
        self.assertEqual(second["changed"], 0)
        self.assertEqual(len(list(self.eng.vault.iter_notes())), len(notes))

    def test_originals_untouched_and_secrets_scrubbed(self):
        before = (self.src / "decisions" / "Use Hangfire.md").read_bytes()
        self.run_migrate()
        self.assertEqual((self.src / "decisions" / "Use Hangfire.md").read_bytes(), before)
        text = "".join(p.read_text(encoding="utf-8") for p in self.vault.rglob("*") if p.is_file() and p.suffix in (".md", ".json"))
        self.assertNotIn("Sup3rS3cret", text)

    def test_crud_flag_not_inverted(self):
        row = lambda flags: migrate.entity_row({"name": "E", "flags": flags})
        self.assertFalse(row(["no generic CRUD endpoints"])["has_crud_api"])
        self.assertTrue(row(["no [Entity] attribute"])["has_crud_api"])
        self.assertTrue(row([])["has_crud_api"])

    def test_entity_row_keeps_file_summary_kind_links(self):
        r = migrate.entity_row({"name": "LBAccount", "file": "LBAccount.cs", "summary": "An account.", "kind": "entity",
                                "friendlyName": "Account", "base": "FullAuditedEntity<Guid>", "module": "LakeSide.Crm.Domain",
                                "flags": ["x"], "linksTo": [{"entity": "LBContact", "via": "Owner", "many": False}]})
        self.assertEqual((r["file"], r["summary"], r["kind"], r["friendly_name"], r["base"]),
                         ("LBAccount.cs", "An account.", "entity", "Account", "FullAuditedEntity<Guid>"))
        self.assertEqual((r["namespace"], r["module"]), ("LakeSide.Crm.Domain", "LakeSide.Crm.Domain"))
        self.assertEqual(r["links_to"], [{"entity": "LBContact", "via": "Owner", "many": False}])
        self.assertEqual(r["flags"], ["x"])

    def test_full_namespace_survives_remigrate(self):
        self.run_migrate()
        path = self.vault / "projects/lakesidecrm/_entities.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["entities"][0]["full_namespace"] = "LakeSide.Crm.Domain.Accounts"
        self.eng.vault.write_json("projects/lakesidecrm/_entities.json", data)
        self.run_migrate()
        row = json.loads(path.read_text(encoding="utf-8"))["entities"][0]
        self.assertEqual(row["full_namespace"], "LakeSide.Crm.Domain.Accounts")
        self.assertEqual(row["summary"], "An account.")

    def test_entity_without_summary_is_not_rewritten_on_rerun(self):
        d = self.home / ".claude" / "project-dictionary" / "lakesidecrm" / "entities.json"
        data = json.loads(d.read_text(encoding="utf-8"))
        data[0]["summary"] = ""
        d.write_text(json.dumps(data), encoding="utf-8")
        self.run_migrate()
        self.assertEqual(self.run_migrate()["changed"], 0)

    def test_navigation_rules_keep_only_safe_fields(self):
        sample = ('rule my-local {"site": "http://localhost:3000", "username": "admin", "password": "***set***", '
                  '"role": "Administrator", "page": "/dynamic/x", "scope": "lakesidecrm/local", '
                  '"loginSteps": ["type secret"], "accessMode": "read-only"}\n')
        rules = migrate.parse_navigation(sample)
        self.assertEqual(rules, [{"name": "my-local", "site": "http://localhost:3000", "role": "Administrator",
                                  "page": "/dynamic/x", "scope": "lakesidecrm/local", "accessMode": "read-only"}])


if __name__ == "__main__":
    unittest.main()
