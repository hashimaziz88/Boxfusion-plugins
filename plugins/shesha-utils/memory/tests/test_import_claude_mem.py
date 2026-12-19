"""The claude-mem importer, on a temp vault built from a small synthetic claude-mem database."""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem import config, graph, observations, search
from shmem.api import Engine
from shmem.importers import claude_mem as cm
from shmem.vault import Vault

FAKE_KEY = "sk-" + "A" * 24  # shape of a credential, not a real one

DDL = """
CREATE TABLE sdk_sessions(id INTEGER PRIMARY KEY, content_session_id TEXT, memory_session_id TEXT, project TEXT, cwd TEXT);
CREATE TABLE observations(id INTEGER PRIMARY KEY, memory_session_id TEXT, project TEXT, text TEXT, type TEXT, title TEXT,
  subtitle TEXT, facts TEXT, narrative TEXT, concepts TEXT, files_read TEXT, files_modified TEXT, prompt_number INTEGER,
  created_at TEXT, created_at_epoch INTEGER, merged_into_project TEXT);
CREATE TABLE session_summaries(id INTEGER PRIMARY KEY, memory_session_id TEXT, project TEXT, request TEXT,
  investigated TEXT, learned TEXT, completed TEXT, next_steps TEXT, files_read TEXT, files_edited TEXT, notes TEXT,
  prompt_number INTEGER, created_at TEXT, created_at_epoch INTEGER, merged_into_project TEXT);
"""


def make_db(path: Path) -> None:
    c = sqlite3.connect(path)
    c.executescript(DDL)
    c.executemany("INSERT INTO sdk_sessions VALUES(?,?,?,?,?)", [
        (1, "aaaaaaaa-1111", "mem-1", "lakesidecrm", "C:/repos/lakesidecrm"),
        (2, "bbbbbbbb-2222", "mem-2", "Boxfusion.ObsBank", "C:/repos/Boxfusion.ObsBank"),
    ])
    obs = [
        (1, "mem-1", "lakesidecrm", None, "discovery", "Reflist cache needs clearing after import",
         "subtitle one", json.dumps(["fact a", "fact, with comma", ""]), "The cache held stale items.\r\nSecond line.",
         json.dumps(["caching"]), json.dumps(["src/a.cs"]), json.dumps(["src/b.cs"]), 1,
         "2026-10-01T08:00:00.000Z", 1790841600000, None),
        (2, "mem-1", "lakesidecrm/subform-109823-852bc9", None, "security_alert", "Token found in a log line",
         None, "[]", f"The log line had api_key={FAKE_KEY} in it.", "[]", "[]", "[]", 2,
         "2026-10-01T08:05:00.000Z", 1790841900000, None),
        (3, "mem-1", "merge-x", None, "bugfix</parameter>\n  <type>discovery", "Odd type survives", None, None, None,
         None, None, None, 2, "2026-10-01T08:06:00.000Z", 1790841960000, "lakesidecrm"),
        (4, "mem-2", "Boxfusion.ObsBank", None, "decision", "Keep the vault as the source of truth", None, "[]",
         "Decided in review.", "[]", "[]", "[]", 1, "2026-12-15T14:00:00.000Z", 1797429600000, None),
        (5, "mem-9", "Myself", None, "overconfidence", "Claimed tests passed without running them", None, "[]",
         "No run shown.", "[]", "[]", "[]", 1, "2026-11-01T09:00:00.000Z", 1793523600000, None),
        (6, "mem-9", "", None, "change", "No project at all", None, "[]", "x", "[]", "[]", "[]", 1,
         "2026-11-01T09:01:00.000Z", 1793523660000, None),
    ]
    c.executemany("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", obs)
    sums = [
        (1, "mem-1", "lakesidecrm", "Fix the reflist cache", "Looked at the cache", "It holds stale data",
         "Cleared it", "Add a test", json.dumps(["src/a.cs"]), json.dumps(["src/b.cs"]), "", 2,
         "2026-10-01T08:10:00.000Z", 1790842200000, None),
        (2, "mem-2", "Boxfusion.ObsBank", "Vault design", "", "", "Agreed", "", "[]", "[]", "", 1,
         "2026-12-15T14:10:00.000Z", 1797430200000, None),
    ]
    c.executemany("INSERT INTO session_summaries VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", sums)
    c.commit()
    c.close()


def tree(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and ".shmem" not in p.relative_to(root).parts}


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.db = base / "claude-mem.db"
        make_db(self.db)
        self.vault = base / "vault"
        Vault(self.vault).init()
        (self.vault / config.VAULT_SETTINGS_FILE).write_text(
            json.dumps({"share": {"default": False, "projects": {"boxfusion.obsbank": True}}}), encoding="utf-8")
        self.settings_before = (self.vault / config.VAULT_SETTINGS_FILE).read_bytes()

    def tearDown(self):
        self.tmp.cleanup()

    def run_import(self, **kw):
        return cm.run(self.vault, self.db, **kw)

    def test_counts_mapping_and_skips(self):
        rep = self.run_import()
        self.assertEqual(rep["source_rows"], {"observations": 6, "session_summaries": 2})
        self.assertEqual(rep["notes"], {"observation": 5, "session": 1})
        self.assertEqual(rep["skipped"], {"observations:no_project:": 1})
        self.assertEqual(rep["held_back"], {"session_summaries:project_shares_to_hub:boxfusion.obsbank": 1})
        self.assertEqual(rep["held_back_ids"], ["cm-sum-0000002"])
        self.assertEqual(rep["by_project"], {"lakesidecrm": 4, "boxfusion.obsbank": 1, "myself": 1})
        self.assertEqual(rep["by_kind"], {"discovery": 2, "gotcha": 2, "decision": 1})
        self.assertEqual(rep["files_written"], 6)

    def test_second_run_changes_nothing(self):
        self.run_import()
        before = tree(self.vault)
        rep = self.run_import()
        self.assertEqual(rep["files_written"], 0)
        self.assertEqual(tree(self.vault), before)

    def test_no_inbox_no_sharing_change(self):
        self.run_import()
        self.assertEqual(list((self.vault / "inbox").iterdir()), [])
        self.assertEqual((self.vault / config.VAULT_SETTINGS_FILE).read_bytes(), self.settings_before)
        self.assertFalse(list(self.vault.rglob("cm-sum-0000002*")))
        for p in self.vault.rglob("*.md"):
            self.assertEqual(p.relative_to(self.vault).parts[0], "projects", p)

    def test_note_content_ids_dates_and_redaction(self):
        self.run_import()
        v = Vault(self.vault)
        o = v.get("cm-obs-0000001")
        self.assertEqual((o.type, o.status, o.scope, o.generated), ("observation", "accepted", "personal", True))
        self.assertEqual(o.source, "claude-mem:observation:1")
        self.assertEqual(o.project, "lakesidecrm")
        self.assertEqual(o.extra["kind"], "discovery")
        self.assertEqual(o.extra["facts"], ["fact a", "fact, with comma"])
        self.assertEqual(o.extra["session"], "aaaaaaaa-1111")
        self.assertEqual(o.extra["session_note"], "cm-sum-0000001")
        self.assertIn("[[cm-sum-0000001]]", o.body)
        self.assertNotIn("\r", o.body)
        local = cm._local("2026-10-01T08:00:00.000Z", 0)
        self.assertEqual(o.created, cm._stamp(local))
        self.assertEqual(o.updated, o.created)  # dated as claude-mem recorded it, not as the import ran
        self.assertEqual(o.path.relative_to(self.vault).parts[:3], ("projects", "lakesidecrm", "observations"))

        secret = v.get("cm-obs-0000002")
        self.assertEqual(secret.project, "lakesidecrm")  # worktree project folded into its repo
        self.assertEqual(secret.extra["kind"], "gotcha")
        self.assertEqual(secret.extra["cm_type"], "security_alert")
        self.assertNotIn(FAKE_KEY, secret.path.read_text(encoding="utf-8"))
        self.assertIn("[REDACTED]", secret.body)

        odd = v.get("cm-obs-0000003")
        self.assertEqual(odd.project, "lakesidecrm")  # merged_into_project wins
        self.assertEqual(odd.extra["kind"], "discovery")

        s = v.get("cm-sum-0000001")
        self.assertEqual((s.type, s.status, s.generated, s.source), ("session", "accepted", True, "claude-mem:summary:1"))
        self.assertTrue(s.title.startswith("Session "))
        self.assertIn("## Learned", s.body)
        self.assertEqual(s.path.relative_to(self.vault).parts[:3], ("projects", "lakesidecrm", "sessions"))

    def test_project_mapping_override_and_skip(self):
        rep = self.run_import(mapping={"Myself": "", "lakesidecrm": "lbc"})
        self.assertEqual(rep["skipped"]["observations:no_project:Myself"], 1)
        self.assertEqual(rep["by_project"]["lbc"], 4)  # the worktree project follows its repo's mapping

    def test_allow_shared_writes_held_summary(self):
        rep = self.run_import(allow_shared=True)
        self.assertEqual(rep["held_back"], {})
        self.assertIsNotNone(Vault(self.vault).get("cm-sum-0000002"))

    def test_dry_run_writes_nothing(self):
        before = tree(self.vault)
        rep = self.run_import(dry_run=True)
        self.assertEqual(rep["notes"], {"observation": 5, "session": 1})
        self.assertEqual(tree(self.vault), before)

    def test_watermark(self):
        rep = self.run_import(max_obs=2, max_sum=1)
        self.assertEqual(rep["source_rows"], {"observations": 2, "session_summaries": 1})
        self.assertEqual(rep["notes"], {"observation": 2, "session": 1})

    def test_searchable_and_listed_as_observations(self):
        self.run_import()
        with Engine(self.vault) as eng:
            eng.index.rebuild()
            hits = search.search(eng.index, "reflist cache", project="lakesidecrm")
            self.assertIn("cm-obs-0000001", [h.id for h in hits])
            rows = observations.rows(eng.index, project="lakesidecrm")
            self.assertEqual({r["id"] for r in rows}, {"cm-obs-0000001", "cm-obs-0000002", "cm-obs-0000003"})
            self.assertEqual(graph.project_context(eng.index, "lakesidecrm")["last_session"]["id"], "cm-sum-0000001")

    def test_source_is_opened_read_only(self):
        before = self.db.read_bytes()
        self.run_import()
        self.assertEqual(self.db.read_bytes(), before)
        with self.assertRaises(FileNotFoundError):
            cm.run(self.vault, Path(self.tmp.name) / "missing.db")

    def test_kind_and_project_helpers(self):
        self.assertEqual(cm.kind_for("Security_Note"), "gotcha")
        self.assertEqual(cm.kind_for("wp10-gate-inputs-inventory"), "discovery")
        self.assertEqual(cm.kind_for(None), "discovery")
        self.assertEqual(cm.project_for("shesha-plugins/team-standup-4e3e21", None, {}), "shesha-plugins")
        self.assertEqual(cm.project_for("test hive", None, {}), "test-hive")
        self.assertEqual(cm.obs_id(52577), "cm-obs-0052577")


if __name__ == "__main__":
    unittest.main()
