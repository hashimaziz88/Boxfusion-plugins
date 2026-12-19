import tempfile
import unittest
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem.vault import Note, Vault, safe_name, slugify


def make_note(**kw):
    base = dict(type="rule", title="Loans need two approvers", body="Body text.", project="lakesidecrm",
                modules=["Boxfusion.ServiceManagement"], source="WI 1234", status="accepted")
    base.update(kw)
    return Note(**base)


class VaultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Vault(Path(self.tmp.name) / "v")
        self.vault.init()

    def tearDown(self):
        self.tmp.cleanup()

    def rel(self, note):
        return note.path.relative_to(self.vault.root).as_posix()

    def test_routes_by_type_and_project(self):
        n = self.vault.write_note(make_note())
        self.assertEqual(self.rel(n), "projects/lakesidecrm/rules/loans-need-two-approvers.md")

    def test_no_source_is_forced_to_inbox(self):
        n = self.vault.write_note(make_note(source="", status="accepted"))
        self.assertEqual(n.status, "inbox")
        self.assertTrue(self.rel(n).startswith("inbox/"))

    def test_inbox_status_lands_in_inbox(self):
        n = self.vault.write_note(make_note(status="inbox"))
        self.assertTrue(self.rel(n).startswith("inbox/"))

    def test_accepting_moves_the_file_and_keeps_the_id(self):
        n = self.vault.write_note(make_note(status="inbox"))
        old = n.path
        n.status = "accepted"
        n2 = self.vault.write_note(n)
        self.assertEqual(n2.id, n.id)
        self.assertFalse(old.exists())
        self.assertEqual(self.rel(n2), "projects/lakesidecrm/rules/loans-need-two-approvers.md")
        self.assertEqual(len([x for x in self.vault.iter_notes() if x.id == n.id]), 1)

    def test_module_and_framework_routing(self):
        m = self.vault.write_note(make_note(type="module", title="Service Management", project="",
                                            modules=["Boxfusion.ServiceManagement"]))
        self.assertEqual(self.rel(m), "modules/Boxfusion.ServiceManagement/_module.md")
        g = self.vault.write_note(make_note(type="gotcha", title="Upgrade trap", project="", modules=[],
                                            shesha_version="0.46.6"))
        self.assertEqual(self.rel(g), "framework/0.46.6/upgrade-trap.md")
        mg = self.vault.write_note(make_note(type="gotcha", title="Module trap", project="",
                                             modules=["Shesha.Enterprise"]))
        self.assertEqual(self.rel(mg), "modules/Shesha.Enterprise/gotchas/module-trap.md")

    def test_secrets_never_reach_disk(self):
        n = self.vault.write_note(make_note(body="Use password=Sup3rS3cret in the file", title="token: abcdefghijklmnop123"))
        text = n.path.read_text(encoding="utf-8")
        self.assertNotIn("Sup3rS3cret", text)
        self.assertNotIn("abcdefghijklmnop123", text)
        self.assertIn("[REDACTED]", text)

    def test_same_title_different_id_does_not_overwrite(self):
        a = self.vault.write_note(make_note())
        b = self.vault.write_note(make_note(body="Different"))
        self.assertNotEqual(a.path, b.path)
        self.assertTrue(a.path.exists() and b.path.exists())

    def test_round_trip_read(self):
        n = self.vault.write_note(make_note(generated=True, extra={"item_type": "form"}))
        back = self.vault.read(n.path)
        self.assertEqual(back.title, n.title)
        self.assertEqual(back.modules, ["Boxfusion.ServiceManagement"])
        self.assertTrue(back.generated)
        self.assertEqual(back.extra.get("item_type"), "form")

    def test_rewriting_unchanged_note_is_a_no_op(self):
        n = self.vault.write_note(make_note(id="stable-1", generated=True))
        before = n.path.read_bytes()
        mtime = n.path.stat().st_mtime_ns
        again = self.vault.write_note(make_note(id="stable-1", generated=True))
        self.assertEqual(again.path, n.path)
        self.assertEqual(n.path.read_bytes(), before)
        self.assertEqual(n.path.stat().st_mtime_ns, mtime)
        self.assertEqual(again.updated, n.updated)

    def test_changed_note_updates_timestamp_and_keeps_created(self):
        n = self.vault.write_note(make_note(id="stable-2"))
        changed = self.vault.write_note(make_note(id="stable-2", body="New body"))
        self.assertEqual(changed.created, n.created)
        self.assertIn("New body", changed.path.read_text(encoding="utf-8"))

    def test_json_data_file_survives_redaction_and_is_idempotent(self):
        import json
        p = self.vault.write_json("modules/X/_inventory.json", {"items": [{"name": "password=abc12345"}]})
        self.assertNotIn("abc12345", p.read_text(encoding="utf-8"))
        self.assertEqual(json.loads(p.read_text(encoding="utf-8"))["items"][0]["name"].count("REDACTED"), 1)
        m = p.stat().st_mtime_ns
        self.vault.write_json("modules/X/_inventory.json", {"items": [{"name": "password=abc12345"}]})
        self.assertEqual(p.stat().st_mtime_ns, m)

    def test_unsafe_names_are_neutralised(self):
        self.assertEqual(safe_name("../../etc"), "etc")
        n = self.vault.write_note(make_note(project="../escape", title="../../x"))
        self.assertTrue(str(n.path.resolve()).startswith(str(self.vault.root.resolve())))
        self.assertEqual(slugify("A  B/C"), "a-b-c")


if __name__ == "__main__":
    unittest.main()
