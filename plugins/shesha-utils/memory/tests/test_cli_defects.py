"""Regression tests for the defects found when the CLI stage was verified (one class per defect)."""
import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from . import ENGINE
from .test_cli import FixtureCase, MEMORY, no_configured_vault, run
from shmem import cli, findings, frontmatter, index as index_mod
from shmem.api import Engine
from shmem.index import SCHEMA_VERSION
from shmem.search import search
from shmem.vault import Note

UNICODE_NOTE = "n-20260102-aaa001"  # the fixture note whose title holds a check mark


def _bump(path: Path, seconds: float = 5.0) -> None:
    """Move a file's mtime forward, so the change is visible however coarse the file system's clock is."""
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + int(seconds * 1e9)))


def _hand_edit(path: Path, **meta) -> None:
    """Change a note's frontmatter the way an Obsidian edit would: straight to the file, no shmem involved."""
    text = path.read_text(encoding="utf-8")
    m, body = frontmatter.parse(text)
    m.update(meta)
    path.write_text(frontmatter.dump(m, body), encoding="utf-8", newline="\n")
    built = _index_db(path).stat().st_mtime_ns  # the edit lands after the last index write, as in real use
    os.utime(path, ns=(built + 1000, built + 1000))


def _index_db(note_path: Path) -> Path:
    root = next(p for p in note_path.parents if (p / ".shmem").is_dir())
    return root / ".shmem" / "index.db"


def _titles(v, query: str) -> list:
    with Engine(v) as eng:
        eng.ensure_fresh_index()
        return [h.title for h in search(eng.index, query, status=None)]


# ---------- defect 1: parallel rebuilds ----------
WORKER = r"""
import sys
sys.path.insert(0, sys.argv[1])
from shmem.api import Engine
from shmem.search import search
mode, vault = sys.argv[2], sys.argv[3]
with Engine(vault) as eng:
    if mode == "rebuild":
        eng.index.rebuild()
    elif mode == "fresh":
        eng.ensure_fresh_index()
    else:
        eng.ensure_index()
    n = eng.index.conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
    search(eng.index, "gotcha", status=None)
print(n)
"""

READER = r"""
import sqlite3, sys, time
path, until = sys.argv[1], float(sys.argv[2])
seen = set()
while time.time() < until:
    try:
        c = sqlite3.connect(path, timeout=30)
        v = c.execute("PRAGMA user_version").fetchone()[0]
        n = c.execute("SELECT COUNT(*) FROM notes").fetchone()[0] if v else -1
        c.close()
        seen.add((v, n))
    except sqlite3.Error as exc:
        seen.add(("error", str(exc)))
print(sorted(map(str, seen)))
"""


class ParallelRebuildTests(FixtureCase):
    """Several processes asking for a fresh index at once never corrupt it, never leave it empty."""

    def _start(self, mode):
        return subprocess.Popen([sys.executable, "-c", WORKER, str(ENGINE), mode, self.vault],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def _expected(self):
        with Engine(self.v) as eng:
            return sum(1 for _ in eng.vault.iter_notes())

    def _check_index(self, expected):
        c = sqlite3.connect(str(self.v / ".shmem" / "index.db"))
        try:
            self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM notes").fetchone()[0], expected)
        finally:
            c.close()

    def test_parallel_fresh_index_calls_on_a_stale_index(self):
        expected = self._expected()
        for trial in range(3):
            _bump(self.v / "inbox" / "first.md", 10 * (trial + 1))  # an Obsidian edit: every process sees it stale
            procs = [self._start(m) for m in ("fresh", "fresh", "fresh", "rebuild", "plain")]
            results = [(p.wait(timeout=120), p.stdout.read().strip(), p.stderr.read().strip()) for p in procs]
            for code, out, err in results:
                self.assertEqual(code, 0, (trial, results))
                self.assertEqual(out, str(expected), (trial, results))
            self._check_index(expected)

    def test_parallel_calls_with_no_index_at_all(self):
        expected = self._expected()
        (self.v / ".shmem" / "index.db").unlink()
        procs = [self._start(m) for m in ("fresh", "fresh", "plain", "fresh")]
        results = [(p.wait(timeout=120), p.stdout.read().strip(), p.stderr.read().strip()) for p in procs]
        for code, out, err in results:
            self.assertEqual(code, 0, results)
            self.assertEqual(out, str(expected), results)
        self._check_index(expected)

    def test_a_reader_never_sees_an_empty_or_half_built_index(self):
        expected = self._expected()
        until = time.time() + 6
        reader = subprocess.Popen([sys.executable, "-c", READER, str(self.v / ".shmem" / "index.db"), str(until)],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        while time.time() < until - 1:
            procs = [self._start("rebuild") for _ in range(2)]
            for p in procs:
                self.assertEqual(p.wait(timeout=120), 0, p.stderr.read())
        reader.wait(timeout=60)
        seen = reader.stdout.read().strip()
        self.assertEqual(seen, str([str((SCHEMA_VERSION, expected))]), reader.stderr.read())

    def test_a_stale_lock_from_a_crashed_process_is_taken_over(self):
        lock = self.v / ".shmem" / "index.lock"
        lock.write_text("999999999", encoding="utf-8")  # no such process
        old = time.time() - 3600
        os.utime(lock, (old, old))
        with Engine(self.v) as eng:
            started = time.monotonic()
            eng.index.rebuild()
            self.assertLess(time.monotonic() - started, 10)
        self.assertFalse(lock.exists())

    def test_a_busy_lock_with_a_ready_index_reads_the_existing_index(self):
        _bump(self.v / "inbox" / "first.md")
        with index_mod.rebuild_lock(self.v / ".shmem" / "index.lock", wait=0) as got:
            self.assertTrue(got)
            with Engine(self.v) as eng:
                started = time.monotonic()
                self.assertFalse(eng.ensure_fresh_index())  # someone else is rebuilding: do not start a second one
                self.assertLess(time.monotonic() - started, 2)
                self.assertTrue(eng.index.ready())
        with Engine(self.v) as eng:
            self.assertTrue(eng.ensure_fresh_index())  # the lock is free again: the edit is picked up

    def test_a_corrupt_index_file_is_replaced(self):
        (self.v / ".shmem" / "index.db").write_bytes(b"this is not a database" * 100)
        with Engine(self.v) as eng:
            self.assertTrue(eng.ensure_fresh_index())
            self.assertTrue(eng.index.ready())
        self._check_index(self._expected())


# ---------- defect 2: an Obsidian edit masked by a later shmem write ----------
class MaskedEditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.v = Path(self.tmp.name) / "v"
        with Engine(self.v) as eng:
            eng.vault.init()
            eng.index.rebuild()
            self.a = eng.write_note(Note(type="gotcha", title="Alpha note", body="alpha body", project="demo",
                                         source="manual", status="inbox"))

    def tearDown(self):
        self.tmp.cleanup()

    def _write_b(self):
        with Engine(self.v) as eng:
            eng.write_note(Note(type="gotcha", title="Bravo note", body="bravo body", project="demo", source="manual",
                                status="inbox"))
        _bump(self.v / ".shmem" / "index.db", 10)  # the index was written well after the edit

    def test_an_obsidian_edit_followed_by_a_shmem_write_is_still_seen(self):
        _hand_edit(self.a.path, title="Alpha EDITED IN OBSIDIAN")
        self._write_b()  # bumps index.db's mtime past the edit
        self.assertEqual(_titles(self.v, "alpha"), ["Alpha EDITED IN OBSIDIAN"])
        code, out, err = run(["--vault", str(self.v), "review", "list"])
        self.assertIn("Alpha EDITED IN OBSIDIAN", out)

    def test_a_status_changed_by_hand_is_still_seen(self):
        _hand_edit(self.a.path, status="accepted")
        self._write_b()
        with Engine(self.v) as eng:
            self.assertTrue(eng.ensure_fresh_index())
            inbox = [n["title"] for n in findings.collect(eng)["inbox"]]
        self.assertEqual(inbox, ["Bravo note"])

    def test_a_shmem_write_on_its_own_does_not_force_a_rebuild(self):
        self._write_b()
        with Engine(self.v) as eng:
            self.assertFalse(eng.ensure_fresh_index())
            self.assertEqual(sorted(h.title for h in search(eng.index, "note", status=None)), ["Alpha note", "Bravo note"])

    def test_a_shmem_write_that_moves_a_note_does_not_force_a_rebuild(self):
        with Engine(self.v) as eng:
            n = eng.vault.get(self.a.id)
            n.title = "Alpha renamed"  # a new title is a new file name
            eng.write_note(n)
        self.assertFalse(self.a.path.exists())
        with Engine(self.v) as eng:
            self.assertFalse(eng.ensure_fresh_index())


# ---------- defect 5: a deleted top-level folder or root-level note ----------
class DeletedFolderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.v = Path(self.tmp.name) / "v"
        with Engine(self.v) as eng:
            eng.vault.init()
            eng.write_note(Note(type="gotcha", title="Subform gotcha", body="Zebraword", shesha_version="0.46",
                                source="manual", status="accepted"))
            eng.index.rebuild()
        self.assertTrue((self.v / "framework" / "0.46").is_dir())

    def tearDown(self):
        self.tmp.cleanup()

    def test_removing_a_top_level_folder_drops_its_notes(self):
        self.assertEqual(_titles(self.v, "zebraword"), ["Subform gotcha"])
        shutil.rmtree(self.v / "framework")
        self.assertEqual(_titles(self.v, "zebraword"), [])

    def test_renaming_a_top_level_folder_is_seen(self):
        (self.v / "framework").rename(self.v / "framework-old")
        with Engine(self.v) as eng:
            self.assertTrue(eng.ensure_fresh_index())
            row = eng.index.conn.execute("SELECT path FROM notes WHERE title='Subform gotcha'").fetchone()
        self.assertTrue(row["path"].startswith("framework-old/"))

    def test_removing_a_root_level_note_drops_it(self):
        meta = {"id": "n-20261219-rootnt", "type": "gotcha", "title": "Root quokka", "status": "accepted",
                "source": "manual"}
        root_note = self.v / "loose.md"
        root_note.write_text(frontmatter.dump(meta, "quokka\n"), encoding="utf-8")
        self.assertEqual(_titles(self.v, "quokka"), ["Root quokka"])
        root_note.unlink()
        self.assertEqual(_titles(self.v, "quokka"), [])

    def test_a_settings_change_alone_does_not_rebuild(self):
        (self.v / "shmem.json").write_text('{"retrieval_mode": "fts"}\n', encoding="utf-8")
        _bump(self.v / "shmem.json")
        with Engine(self.v) as eng:
            self.assertFalse(eng.ensure_fresh_index())

    def test_a_note_file_that_is_not_a_note_does_not_rebuild_every_time(self):
        (self.v / "framework" / "scratch.md").write_text("just text, no frontmatter\n", encoding="utf-8")
        with Engine(self.v) as eng:
            self.assertTrue(eng.ensure_fresh_index())
        with Engine(self.v) as eng:
            self.assertFalse(eng.ensure_fresh_index())


# ---------- defect 3: output to the NUL device ----------
class NullDeviceOutputTests(FixtureCase):
    def _run_to_devnull(self, *argv):
        env = {k: v for k, v in os.environ.items()
               if k not in ("PYTHONIOENCODING", "PYTHONUTF8", "PYTHONLEGACYWINDOWSSTDIO", "SHMEM_DEBUG")}
        env["PYTHONIOENCODING"] = "cp1252" if os.name == "nt" else "ascii"  # what NUL gets without the fix
        p = subprocess.run([sys.executable, str(MEMORY / "shmem.py"), "--vault", self.vault, *argv],
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env, timeout=120)
        return p.returncode, p.stderr.decode("utf-8", "replace")

    def test_status_get_and_search_to_devnull(self):
        for argv in (["status"], ["get", UNICODE_NOTE], ["get", UNICODE_NOTE, "--json"], ["search", "caf\u00e9", "--all"],
                     ["review", "list"], ["findings"]):
            code, err = self._run_to_devnull(*argv)
            self.assertEqual(code, 0, (argv, err))

    @unittest.skipUnless(os.name == "nt", "the NUL device is a character device only on Windows")
    def test_nul_is_not_taken_for_a_console(self):
        from shmem import term
        with open(os.devnull, "w", encoding="cp1252") as nul:
            self.assertTrue(nul.isatty())  # why isatty() alone was the wrong test
            self.assertFalse(term.is_console(nul))


# ---------- defect 4: `shmem open` and a stale page ----------
class OpenRebuildsThePageTests(FixtureCase):
    def _sharing(self):
        data = (self.v / ".shmem" / "view" / "data.js").read_text(encoding="utf-8")
        payload = json.loads(data[len("window.VAULT_DATA = "):].rstrip().rstrip(";"))
        return {p["project"]: p["on"] for p in payload["findings"]["sharing"]["projects"]}

    def test_a_sharing_change_shows_on_the_next_open(self):
        with mock.patch("webbrowser.open"):
            self.assertEqual(self.main("open", "findings", "--print")[0], 0)
            self.assertFalse(self._sharing()["alpha"])
            code, out, err = self.main("share", "on", "alpha", "--yes")
            self.assertEqual(code, 0, err)
            self.assertEqual(self.main("open", "findings", "--print")[0], 0)
        self.assertTrue(self._sharing()["alpha"])


# ---------- defect 6: one-word titles and long queries ----------
class FitTests(unittest.TestCase):
    def test_a_long_single_word_is_cut_not_dropped(self):
        self.assertEqual(cli._fit("averyveryverylongwordwithoutspaces", 10), "averyve...")
        self.assertEqual(cli._fit("short", 10), "short")
        self.assertEqual(cli._fit("several short words here and more", 20), "several short...")
        self.assertEqual(cli._fit("abcdef", 3), "abc")
        self.assertEqual(cli._fit("abcdef", 0), "")

    def test_format_hits_keeps_a_long_query_and_title_readable(self):
        rows = [{"id": "entity-c00dbf12fa", "title": "ApplicationParticipantWithVerificationInfo", "type": "entity",
                 "project": "lakesidecrm", "status": "accepted", "snippet": ""}]
        lines = cli.format_hits(rows, "ApplicationParticipantWithVerificationInfo", "full-text", width=60)
        self.assertIn('"ApplicationPar', lines[0])
        self.assertIn("entity  ApplicationPart", lines[1])
        self.assertTrue(all(len(line) <= 60 for line in lines), lines)


# ---------- defect 7: `shmem init` with no vault ----------
class InitNeedsAVaultTests(unittest.TestCase):
    def test_init_with_no_vault_creates_nothing(self):
        with tempfile.TemporaryDirectory() as tmp, no_configured_vault():
            before = os.getcwd()
            os.chdir(tmp)
            try:
                code, out, err = run(["init"])
            finally:
                os.chdir(before)
            self.assertEqual(code, 2, (out, err))
            self.assertIn("--vault", err)
            self.assertEqual(os.listdir(tmp), [])


# ---------- defect 8: findings --limit ----------
class FindingsLimitTests(FixtureCase):
    def test_a_negative_limit_is_a_usage_error(self):
        code, out, err = self.main("findings", "--limit", "-1")
        self.assertEqual(code, 2)
        self.assertIn("--limit", err)

    def test_zero_shows_no_rows_and_counts_right(self):
        code, out, err = self.main("findings", "--limit", "0")
        self.assertEqual(code, 0, err)
        self.assertIn("... 2 more: `shmem review list`", out)

    def test_text_clamps_a_negative_limit(self):
        with Engine(self.v) as eng:
            data = findings.collect(eng)
        self.assertIn("... 2 more", findings.text(data, limit=-1))


if __name__ == "__main__":
    unittest.main()
