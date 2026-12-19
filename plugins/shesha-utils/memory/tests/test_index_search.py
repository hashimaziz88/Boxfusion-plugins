import json
import shutil
import tempfile
import unittest
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem.index import Index
from shmem.search import search
from shmem.vault import Note, Vault


def seed(vault: Vault):
    vault.init()
    rows = [
        ("rule", "Loans need two approvers", "Every loan above the limit requires two approvers before disbursement.",
         "lakesidecrm", ["Boxfusion.ServiceManagement"], "accepted", "WI 1"),
        ("gotcha", "Form overwrite on import", "Importing the module package overwrites customised forms silently.",
         "", ["Boxfusion.ServiceManagement"], "accepted", "WI 2"),
        ("decision", "Use Hangfire for retries", "Retries run through Hangfire recurring jobs.",
         "pe-assetmanagement2", [], "accepted", "WI 3"),
        ("how-to", "Restore the bacpac", "Use sqlpackage to restore the bacpac into local SQL Server.",
         "lakesidecrm", [], "accepted", "WI 4"),
        ("rule", "Unreviewed idea about approvers", "Maybe approvers should be three.",
         "lakesidecrm", [], "inbox", ""),
    ]
    for t, title, body, project, modules, status, source in rows:
        vault.write_note(Note(type=t, title=title, body=body, project=project, modules=modules, status=status,
                              source=source))
    vault.write_json("projects/lakesidecrm/_modules.json",
                     {"project": "lakesidecrm", "modules": [{"module": "Boxfusion.ServiceManagement",
                                                             "package_id": "Boxfusion.ServiceManagement.Application",
                                                             "version": "2.5.0-beta1", "source": "PackageReference"}]})


class IndexSearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Vault(Path(self.tmp.name) / "v")
        seed(self.vault)
        self.index = Index(self.vault)
        self.index.rebuild()

    def tearDown(self):
        self.index.close()
        self.tmp.cleanup()

    def titles(self, hits):
        return [h.title for h in hits]

    def test_finds_by_body_words(self):
        hits = search(self.index, "approvers disbursement", status="accepted")
        self.assertEqual(self.titles(hits)[0], "Loans need two approvers")

    def test_status_filter_hides_inbox(self):
        hits = search(self.index, "approvers", status="accepted")
        self.assertNotIn("Unreviewed idea about approvers", self.titles(hits))
        hits = search(self.index, "approvers", status=None)
        self.assertIn("Unreviewed idea about approvers", self.titles(hits))

    def test_project_scope_pulls_in_linked_module_notes(self):
        hits = search(self.index, "overwrites forms", project="lakesidecrm", status="accepted")
        self.assertIn("Form overwrite on import", self.titles(hits))
        hits = search(self.index, "overwrites forms", project="pe-assetmanagement2", status="accepted")
        self.assertNotIn("Form overwrite on import", self.titles(hits))

    def test_silent_when_nothing_scores(self):
        self.assertEqual(search(self.index, "zebra quantum", status="accepted"), [])

    def test_rebuild_after_deleting_shmem_gives_identical_results(self):
        before = [(h.id, round(h.score, 6)) for h in search(self.index, "approvers loan forms bacpac", status=None)]
        self.index.close()
        shutil.rmtree(self.vault.shmem_dir)
        self.index = Index(self.vault)
        self.index.rebuild()
        after = [(h.id, round(h.score, 6)) for h in search(self.index, "approvers loan forms bacpac", status=None)]
        self.assertEqual(before, after)

    def test_plain_scan_fallback_returns_the_same_top_hit(self):
        self.index.close()
        idx = Index(self.vault, force_plain=True)
        idx.rebuild()
        hits = search(idx, "approvers disbursement", status="accepted")
        idx.close()
        self.assertEqual(self.titles(hits)[0], "Loans need two approvers")

    def test_pins_are_indexed(self):
        self.assertEqual(self.index.pins_for_project("lakesidecrm")[0]["version"], "2.5.0-beta1")
        self.assertEqual(self.index.projects_using("Boxfusion.ServiceManagement")[0]["project"], "lakesidecrm")

    def test_ready_false_on_old_user_version(self):
        from shmem.index import SCHEMA_VERSION
        self.assertTrue(self.index.ready())
        self.index.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
        self.index.conn.commit()
        self.assertFalse(self.index.ready())

    def test_rebuild_sets_user_version(self):
        from unittest import mock
        from shmem.index import SCHEMA_VERSION
        self.assertEqual(self.index.conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.index.conn.execute("PRAGMA user_version = 1")
        self.index.conn.commit()
        self.index.close()
        real_unlink = Path.unlink

        def locked(p, *a, **k):  # Windows: another process holds index.db, so rebuild keeps the file
            if p.name.startswith("index.db"):
                raise PermissionError("in use")
            return real_unlink(p, *a, **k)
        with mock.patch.object(Path, "unlink", locked):
            self.index.rebuild()
        self.assertEqual(self.index.conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertTrue(self.index.ready())

    def test_rebuild_cut_short_is_not_ready(self):
        """A build cut short (a hook timeout, Ctrl+C) never leaves a half-built index that looks ready: with no index
        before, there is still none; with one, it is left exactly as it was (the build happens off to the side)."""
        from unittest import mock
        self.index.close()
        self.index.path.unlink(missing_ok=True)
        with mock.patch.object(Index, "_load_data_files", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.index.rebuild()
        self.index.close()
        fresh = Index(self.vault)
        try:
            self.assertFalse(fresh.ready())
            before = fresh.rebuild()
            with mock.patch.object(Index, "_load_data_files", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    fresh.rebuild()
            self.assertTrue(fresh.ready())
            self.assertEqual(fresh.conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0], before["notes"])
            self.assertEqual(fresh.conn.execute("SELECT COUNT(*) FROM pins").fetchone()[0], before["pins"])
            self.assertFalse(fresh.lock_path.exists())  # the lock goes with the interrupted build
        finally:
            fresh.close()

    def test_rebuild_time_is_logged_for_a_few_hundred_notes(self):
        import time
        for i in range(300):
            self.vault.write_note(Note(type="how-to", title=f"Fixture note {i}", body=f"Body {i} about forms and loans.",
                                       project="lakesidecrm", source="WI 9", status="accepted"))
        t = time.perf_counter()
        stats = self.index.rebuild()
        took = time.perf_counter() - t
        print(f"\n[index] rebuild of {stats['notes']} notes took {took:.2f}s")
        self.assertLess(took, 20)


if __name__ == "__main__":
    unittest.main()
