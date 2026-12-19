"""Token savings: measuring a session from its transcript, spreading it over the notes it produced, and reporting it
in the brief, `shmem load`, `shmem status`, `shmem tokens`, findings, the viewer payload and the Hub payload."""
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from . import ENGINE  # noqa: F401
from shmem import brief, cli, findings, observations, session_extract, status, sync, tokenomics, view
from shmem.api import Engine
from shmem.importers import claude_mem as cm
from shmem.vault import Note

FAKE = Path(__file__).with_name("fake_claude.py")


def usage(inp, create, out, read=0):
    return {"input_tokens": inp, "cache_creation_input_tokens": create, "output_tokens": out,
            "cache_read_input_tokens": read}


def write_transcript(path: Path, messages, pad_turns: int = 30) -> Path:
    """messages: (message id, usage, lines). A message is written as `lines` JSONL lines with the same usage, as
    Claude Code does for one line per content block."""
    lines = []
    for i in range(pad_turns):
        lines.append(json.dumps({"type": "user", "timestamp": "2026-12-14T08:00:00Z",
                                 "message": {"role": "user", "content": f"Question {i} about subform validation " * 3}}))
        lines.append(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": f"Answer {i} " * 10}]}}))
    for mid, u, count in messages:
        for k in range(count):
            lines.append(json.dumps({"type": "assistant", "requestId": f"req-{mid}", "uuid": f"{mid}-{k}",
                                     "message": {"id": mid, "role": "assistant", "usage": u,
                                                 "content": [{"type": "text", "text": f"block {k}"}]}}))
    lines.append(json.dumps({"type": "user", "message": {"role": "user", "content": "thanks"},
                             "toolUseResult": {"usage": usage(999, 999, 999)}}))  # a user line with a usage key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\nnot json at all\n", encoding="utf-8")
    return path


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.eng = Engine(self.root / "v")
        self.eng.vault.init()
        self.eng.index.rebuild()
        self.addCleanup(self.eng.close)

    def note(self, title, body="b" * 40, tokens=None, **kw):
        extra = {tokenomics.KEY: tokens} if tokens is not None else {}
        kw.setdefault("type", "rule")
        kw.setdefault("project", "alpha")
        kw.setdefault("status", "accepted")
        kw.setdefault("source", "WI 1")
        return self.eng.write_note(Note(title=title, body=body, extra=extra, **kw))


class RuleTests(unittest.TestCase):
    def test_usage_counts_each_message_once_and_skips_cache_reads(self):
        with tempfile.TemporaryDirectory() as d:
            t = write_transcript(Path(d) / "s.jsonl", [("msg_1", usage(2, 1000, 50, read=90000), 3),
                                                       ("msg_2", usage(10, 0, 200, read=5000), 1)])
            self.assertEqual(tokenomics.session_usage(t), 2 + 1000 + 50 + 10 + 200)

    def test_usage_none_when_missing_or_empty(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(tokenomics.session_usage(Path(d) / "nope.jsonl"))
            t = write_transcript(Path(d) / "s.jsonl", [])
            self.assertIsNone(tokenomics.session_usage(t))
            z = write_transcript(Path(d) / "z.jsonl", [("m", usage(0, 0, 0, read=10), 1)])
            self.assertIsNone(tokenomics.session_usage(z))

    def test_split_remainder_goes_to_the_summary(self):
        self.assertEqual(tokenomics.split(103, 3, True), ([25, 25, 25], 28))  # the summary is one of four parts
        self.assertEqual(tokenomics.split(100, 3, False), ([34, 33, 33], 0))
        self.assertEqual(tokenomics.split(100, 0, True), ([], 100))
        self.assertEqual(tokenomics.split(2, 3, True), ([0, 0, 0], 2))
        self.assertEqual(tokenomics.split(0, 0, False), ([], 0))

    def test_assign_leaves_zero_shares_unset(self):
        items = [Note(type="rule", title=f"r{i}") for i in range(3)]
        summary = Note(type="session", title="s")
        self.assertEqual(tokenomics.assign(2, items, summary), 1)  # 0 each: only the summary gets a value
        self.assertEqual([tokenomics.KEY in n.extra for n in items], [False] * 3)
        self.assertEqual(summary.extra[tokenomics.KEY], 2)
        self.assertEqual(tokenomics.assign(None, items, summary), 0)

    def test_parse_accepts_only_positive_integers(self):
        for good, want in ((5, 5), ("12", 12), (" 7 ", 7)):
            self.assertEqual(tokenomics.parse(good), want)
        for bad in (0, -3, "abc", "1.5", True, None, [], 2.0):
            self.assertIsNone(tokenomics.parse(bad))

    def test_read_tokens_is_ceil_of_a_quarter(self):
        self.assertEqual(tokenomics.read_tokens("abc", "d"), 1)
        self.assertEqual(tokenomics.read_tokens("abcd", "e"), 2)
        self.assertEqual(tokenomics.read_tokens("", ""), 0)

    def test_summary_and_line(self):
        s = tokenomics.summarize([(1000, 20000), (2100, 28000)] + [(0, None)] * 0)
        self.assertEqual((s["savings"], s["percent"]), (44900, 94))
        self.assertEqual(tokenomics.line(s), "Loaded 2 notes: ~3.1k tokens to read, ~48k it took to discover them "
                                             "(saves ~45k, 94%).")
        part = tokenomics.summarize([(1000, 20000), (500, None)])
        self.assertIn("1 of them took ~20k to discover", tokenomics.line(part))
        self.assertEqual(part["savings"], 19000)  # the unmeasured note's read cost is not counted
        none = tokenomics.summarize([(400, None)])
        self.assertIn("no discovery cost recorded", tokenomics.line(none))
        self.assertEqual(tokenomics.line(tokenomics.summarize([])), "")
        loss = tokenomics.summarize([(5000, 1000)])
        self.assertIn("no saving", tokenomics.line(loss))

    def test_short(self):
        self.assertEqual([tokenomics.short(x) for x in (850, 3100, 48000, 1_250_000)], ["850", "3.1k", "48k", "1.2M"])


class VaultAndIndexTests(Base):
    def test_value_round_trips_as_integer_and_lands_in_the_index(self):
        n = self.note("Measured", body="x" * 37, tokens="1234")
        text = n.path.read_text(encoding="utf-8")
        self.assertIn("\ndiscovery_tokens: 1234\n", text)
        row = self.eng.index.conn.execute("SELECT read_tokens, discovery_tokens FROM notes WHERE id=?", (n.id,)).fetchone()
        self.assertEqual(tuple(row), (tokenomics.read_tokens("Measured", "x" * 37 + "\n"[:0]), 1234))
        self.eng.index.rebuild()  # read back from the file: the same values
        row2 = self.eng.index.conn.execute("SELECT read_tokens, discovery_tokens FROM notes WHERE id=?", (n.id,)).fetchone()
        self.assertEqual(tuple(row), tuple(row2))

    def test_malformed_value_is_dropped_and_rewrite_is_a_no_op(self):
        bad = self.note("Bad", tokens="lots")
        self.assertNotIn("discovery_tokens", bad.path.read_text(encoding="utf-8"))
        self.assertIsNone(self.eng.index.conn.execute("SELECT discovery_tokens FROM notes WHERE id=?", (bad.id,)).fetchone()[0])
        good = self.note("Good", tokens=500)
        stamp = good.updated
        again = self.eng.write_note(self.eng.vault.get(good.id))
        self.assertEqual(again.updated, stamp)

    def test_keep_updated_keeps_the_timestamp(self):
        n = self.note("Old")
        before = self.eng.vault.get(n.id)
        before.extra[tokenomics.KEY] = 77
        with mock.patch("shmem.vault.now_iso", return_value="2099-01-01T00:00:00"):
            out = self.eng.write_note(before, keep_updated=True)
        self.assertEqual(out.updated, n.updated)
        self.assertIn("discovery_tokens: 77", out.path.read_text(encoding="utf-8"))


class FakeClaudeBase(Base):
    def setUp(self):
        super().setUp()
        env = {"SHMEM_CLAUDE_CMD": json.dumps([sys.executable, str(FAKE)]), "FAKE_CLAUDE_RECORD": str(self.root / "calls.jsonl")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)


class ExtractionTests(FakeClaudeBase):
    def test_session_total_is_spread_over_what_it_produced(self):
        t = write_transcript(self.root / "t.jsonl", [("m1", usage(5, 30000, 2000), 2), ("m2", usage(1, 0, 1001, 70000), 1)])
        total = 5 + 30000 + 2000 + 1 + 1001  # not a multiple of 4: the summary gets a remainder
        res = session_extract.extract_session(self.eng, "sess-tok", str(t), "lakesidecrm")
        self.assertEqual(res["discovery_tokens"], total)
        rows = self.eng.index.conn.execute("SELECT id, type, discovery_tokens FROM notes WHERE source='session:sess-tok'").fetchall()
        by_type = {}
        for r in rows:
            by_type.setdefault(r["type"], []).append(r["discovery_tokens"])
        self.assertEqual(len(by_type["observation"]), 2)  # the fake reply: 1 note, 2 observations, a summary
        self.assertEqual(len(by_type["gotcha"]), 1)
        each = total // 4  # three items and the summary
        self.assertEqual(by_type["observation"] + by_type["gotcha"], [each] * 3)
        self.assertEqual(by_type["session"], [total - 3 * each])
        self.assertGreater(by_type["session"][0], each - 1)
        self.assertEqual(sum(r["discovery_tokens"] or 0 for r in rows), total)
        self.assertEqual(len(Path(self.root / "calls.jsonl").read_text().splitlines()), 1)  # still one model call

    def test_no_usage_means_no_value(self):
        t = write_transcript(self.root / "t.jsonl", [])
        session_extract.extract_session(self.eng, "sess-none", str(t), "lakesidecrm")
        n = self.eng.index.conn.execute("SELECT COUNT(discovery_tokens) FROM notes").fetchone()[0]
        self.assertEqual(n, 0)


class EndToEndTests(FakeClaudeBase):
    """Real pipeline output through the readers: extraction, review, brief, load, status, sync, viewer."""

    def test_extract_accept_then_brief_and_load(self):
        from shmem import review, share
        t = write_transcript(self.root / "t.jsonl", [("m1", usage(3, 2_400_000, 77_806), 3), ("m2", usage(0, 0, 1_200_000), 2)])
        total = 3 + 2_400_000 + 77_806 + 1_200_000  # 3,677,809: a real session's size
        session_extract.extract_session(self.eng, "sess-e2e", str(t), "lakesidecrm")
        cand = self.eng.index.conn.execute("SELECT id FROM notes WHERE type='gotcha'").fetchone()[0]
        review.accept(self.eng, cand)
        each = total // 4
        # 7-digit values survive the file, a rebuild, the Hub payload and the viewer payload (no redaction of numbers)
        self.eng.index.rebuild()
        got = dict(self.eng.index.conn.execute("SELECT type, discovery_tokens FROM notes WHERE type IN ('gotcha','session')"))
        self.assertEqual(got, {"gotcha": each, "session": total - 3 * each})
        self.assertIn(f"discovery_tokens: {each}", self.eng.vault.get(cand).path.read_text(encoding="utf-8"))
        share.set_project(self.eng.vault.root, "lakesidecrm", True)
        notes = {n["vaultId"]: n for n in sync.build_payload(self.eng)["notes"]}
        self.assertEqual(notes[cand]["discoveryTokens"], each)
        out = view.build(self.eng.vault)
        data = json.loads(out.with_name("data.js").read_text(encoding="utf-8")[len("window.VAULT_DATA = "):-2])
        self.assertEqual(next(n for n in data["notes"] if n["id"] == cand)["discovery_tokens"], each)
        # the brief lists the last session (generated) and accepted notes that are not generated
        text = brief.session_brief(self.eng.index, "lakesidecrm")
        line = next(x for x in text.splitlines() if x.startswith("Loaded "))
        self.assertTrue(line.startswith("Loaded 1 note: "), line)  # the session summary only
        self.assertIn(f"~{tokenomics.short(total - 3 * each)} it took to discover", line)
        # load prints accepted notes that are not generated: an accepted candidate keeps generated: true
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main(["--vault", str(self.eng.vault.root), "load", "--project", "lakesidecrm"])
        self.assertNotIn("Loaded ", buf.getvalue())
        rep = tokenomics.report(self.eng.index, "lakesidecrm")["overall"]
        self.assertEqual((rep["measured"], rep["discovery_tokens"]), (4, total))


class ImporterTests(Base):
    def test_claude_mem_figures_are_kept(self):
        db = self.root / "cm.db"
        c = sqlite3.connect(db)
        c.executescript("""
CREATE TABLE observations(id INTEGER PRIMARY KEY, memory_session_id TEXT, project TEXT, text TEXT, type TEXT, title TEXT,
  narrative TEXT, prompt_number INTEGER, discovery_tokens INTEGER, created_at TEXT, created_at_epoch INTEGER);
CREATE TABLE session_summaries(id INTEGER PRIMARY KEY, memory_session_id TEXT, project TEXT, request TEXT,
  prompt_number INTEGER, discovery_tokens INTEGER, created_at TEXT, created_at_epoch INTEGER);""")
        c.execute("INSERT INTO observations VALUES(1,'m1','alpha',NULL,'discovery','Found it','n',1,4321,'2026-10-01T08:00:00Z',0)")
        c.execute("INSERT INTO observations VALUES(2,'m1','alpha',NULL,'change','Unmeasured','n',1,0,'2026-10-01T08:01:00Z',0)")
        c.execute("INSERT INTO session_summaries VALUES(1,'m1','alpha','Ask',2,9876,'2026-10-01T08:10:00Z',0)")
        c.commit()
        c.close()
        rep = cm.run(self.eng.vault.root, db)
        self.assertEqual(rep["notes"], {"session": 1, "observation": 2})
        self.eng.index.rebuild()
        got = dict(self.eng.index.conn.execute("SELECT id, discovery_tokens FROM notes").fetchall())
        self.assertEqual(got, {cm.obs_id(1): 4321, cm.obs_id(2): None, cm.sum_id(1): 9876})
        again = cm.run(self.eng.vault.root, db)
        self.assertEqual(again["files_written"], 0)  # a second run still writes nothing


class ReportTests(Base):
    def setUp(self):
        super().setUp()
        self.a = self.note("Rule A", body="a" * 396, tokens=10000)       # read 100
        self.b = self.note("Rule B", body="b" * 196, type="gotcha")       # read 50, unmeasured
        self.c = self.note("Other project", body="c" * 96, tokens=3000, project="beta")
        self.note("Catalogue", type="config-item", body="z" * 4000, project="alpha")

    def test_report_per_project_and_overall(self):
        rep = tokenomics.report(self.eng.index)
        alpha = next(p for p in rep["projects"] if p["project"] == "alpha")
        self.assertEqual((alpha["notes"], alpha["measured"], alpha["discovery_tokens"]), (2, 1, 10000))
        self.assertEqual(alpha["savings"], 10000 - tokenomics.read_tokens("Rule A", self.a.body))
        o = rep["overall"]
        self.assertEqual((o["notes"], o["measured"], o["discovery_tokens"]), (3, 2, 13000))
        only = tokenomics.report(self.eng.index, "beta")
        self.assertEqual([p["project"] for p in only["projects"]], ["beta"])

    def test_cli_tokens_text_and_json(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["--vault", str(self.eng.vault.root), "tokens", "--json"]), 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["overall"]["measured"], 2)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(["tokens", "--project", "alpha", "--vault", str(self.eng.vault.root)])
        self.assertIn("alpha", out.getvalue())
        self.assertIn("overall", out.getvalue())

    def test_brief_carries_one_line(self):
        text = brief.session_brief(self.eng.index, "alpha")
        lines = [x for x in text.splitlines() if x.startswith("Loaded ")]
        self.assertEqual(len(lines), 1)
        self.assertIn("2 notes", lines[0])
        self.assertIn("1 of them took ~10k to discover", lines[0])
        self.assertLessEqual(len(text), brief.SESSION_BUDGET)

    def test_load_puts_the_line_on_top(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(["--vault", str(self.eng.vault.root), "load", "--project", "alpha"])
        first = out.getvalue().splitlines()[0]
        self.assertTrue(first.startswith("Loaded 3 notes: "), first)  # load's own selection: every accepted note
        self.assertIn("1 of them took ~10k to discover", first)

    def test_status_has_a_tokens_row(self):
        info = status.collect(str(self.eng.vault.root))
        self.assertIn("2 measured notes took ~13k to discover", info["tokens"])

    def test_findings_and_viewer_payload(self):
        self.note("Sess", type="session", source="session:abc", tokens=None, status="accepted")
        f = findings.collect(self.eng)
        self.assertEqual(f["tokens"]["measured"], 2)
        self.assertEqual(f["tokens"]["unmeasured_sessions"], 1)
        self.assertIn("Tokens: ", findings.text(f))
        out = view.build(self.eng.vault)
        data = json.loads(out.with_name("data.js").read_text(encoding="utf-8")[len("window.VAULT_DATA = "):-2])
        self.assertEqual(data["tokenomics"]["overall"]["measured"], 2)
        a = next(n for n in data["notes"] if n["id"] == self.a.id)
        self.assertEqual(a["discovery_tokens"], 10000)
        self.assertEqual(a["read_tokens"], tokenomics.read_tokens(self.a.title, self.a.body))

    def test_sync_payload_and_hash(self):
        from shmem import share
        share.set_project(self.eng.vault.root, "alpha", True)  # sharing is off until the owner opts in
        payload = sync.build_payload(self.eng)
        by_id = {n["vaultId"]: n for n in payload["notes"]}
        self.assertEqual(by_id[self.a.id]["discoveryTokens"], 10000)
        self.assertIsNone(by_id[self.b.id]["discoveryTokens"])
        self.assertEqual(by_id[self.a.id]["readTokens"], tokenomics.read_tokens(self.a.title, self.a.body))
        self.assertEqual(sync.build_payload(self.eng), payload)  # stable: a repeat push sends the same hashes

    def test_hash_unchanged_for_unmeasured_and_changes_once_measured(self):
        b = self.eng.vault.get(self.b.id)
        legacy = __import__("hashlib").sha256(json.dumps(
            [b.type, b.title, b.body.rstrip("\n"), b.status, b.scope, b.project, sorted(b.modules), b.shesha_version,
             b.source, b.supersedes], ensure_ascii=False).encode("utf-8")).hexdigest()
        self.assertEqual(sync.content_hash(b), legacy)
        b.extra[tokenomics.KEY] = 500
        self.assertNotEqual(sync.content_hash(b), legacy)
        self.assertEqual(sync.content_hash(b), sync.content_hash(b))


class BackfillTests(Base):
    def setUp(self):
        super().setUp()
        self.projects = self.root / "claude" / "projects"
        state = self.eng.vault.shmem_dir / "state" / "extracted"
        state.mkdir(parents=True, exist_ok=True)
        for sid in ("sess-a", "sess-gone"):
            (state / sid).write_text("2026-12-01T00:00:00", encoding="utf-8")
        (state / "sess-a.lock").write_text("", encoding="utf-8")
        sum_id = observations.session_note_id("sess-a")
        self.summary = self.note("Session a", type="session", source="session:sess-a", id=sum_id)
        self.obs = [self.note(f"Obs {i}", type="observation", source="session:sess-a") for i in range(2)]
        self.gone = self.note("Session gone", type="session", source="session:sess-gone",
                              id=observations.session_note_id("sess-gone"))
        self.cm = self.note("From claude-mem", type="observation", source="session:sess-cm", tokens=42)
        write_transcript(self.projects / "C--repo-alpha" / "sess-a.jsonl", [("m", usage(1, 100, 0), 2)])
        write_transcript(self.projects / "C--repo-alpha" / "sess-cm.jsonl", [("m", usage(1, 100, 0), 1)])

    def run_backfill(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--vault", str(self.eng.vault.root), "tokens", "backfill", "--transcripts", str(self.projects), *extra])
        self.assertEqual(code, 0)
        return json.loads(out.getvalue())

    def test_dry_run_writes_nothing(self):
        res = self.run_backfill("--dry-run")
        self.assertEqual((res["filled_sessions"], res["filled_notes"]), (1, 3))
        self.eng.index.rebuild()
        self.assertEqual(self.eng.index.conn.execute("SELECT COUNT(discovery_tokens) FROM notes").fetchone()[0], 1)

    def test_fills_missing_reports_and_never_overwrites(self):
        stamp = self.eng.vault.get(self.summary.id).updated
        res = self.run_backfill()
        self.assertEqual(res["sessions"], 3)
        self.assertEqual((res["filled_sessions"], res["filled_notes"], res["discovery_tokens"]), (1, 3, 101))  # 33+33+35
        self.assertEqual((res["transcripts_missing"], res["missing"]), (1, ["sess-gone"]))
        self.assertEqual(res["already_measured"], 1)
        self.eng.index.rebuild()
        got = dict(self.eng.index.conn.execute("SELECT id, discovery_tokens FROM notes").fetchall())
        self.assertEqual([got[o.id] for o in self.obs], [33, 33])
        self.assertEqual(got[self.summary.id], 35)
        self.assertEqual(got[self.cm.id], 42)
        self.assertIsNone(got[self.gone.id])
        self.assertEqual(self.eng.vault.get(self.summary.id).updated, stamp)
        again = self.run_backfill()
        self.assertEqual((again["filled_sessions"], again["already_measured"]), (0, 2))


class StrayValueTests(Base):
    """A malformed or oversized discovery_tokens can never stop a rebuild or reach the Hub's 32-bit field."""

    def test_parse_takes_ascii_digits_up_to_the_hub_int(self):
        top = 2**31 - 1
        self.assertEqual(tokenomics.MAX, top)
        for good, want in ((top, top), (str(top), top), (" 42 ", 42)):
            self.assertEqual(tokenomics.parse(good), want)
        for bad in ("\u00b2", "\u2460", "\u0663", "99999999999999999999", 2**31, str(2**31), 10**20, "1_000", "+5"):
            self.assertIsNone(tokenomics.parse(bad), repr(bad))

    def test_note_pair_never_raises(self):
        odd = Note(type="rule", title="t", body="b", extra={tokenomics.KEY: "\u00b2"})
        self.assertEqual(tokenomics.note_pair(odd), (tokenomics.read_tokens("t", "b"), None))
        odd.extra = None
        self.assertEqual(tokenomics.note_pair(odd)[1], None)

    def _hand_edit(self, value):
        notes = [self.note(f"Rule {i} subform", tokens=500 + i) for i in range(4)]
        f = notes[1].path
        text = f.read_text(encoding="utf-8")
        self.assertIn("\ndiscovery_tokens: 501\n", text)
        f.write_text(text.replace("discovery_tokens: 501", f"discovery_tokens: {value}"), encoding="utf-8")
        self.eng.index.rebuild()
        c = self.eng.index.conn
        self.assertTrue(self.eng.index.ready())
        self.assertEqual(c.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 4)
        self.assertIsNone(c.execute("SELECT discovery_tokens FROM notes WHERE id=?", (notes[1].id,)).fetchone()[0])
        self.assertEqual(tokenomics.report(self.eng.index)["overall"]["discovery_tokens"], 500 + 502 + 503)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["--vault", str(self.eng.vault.root), "search", "subform"]), 0)
        self.assertIn("Rule 1 subform", out.getvalue())

    def test_hand_edited_superscript_digit_cannot_empty_the_index(self):
        self._hand_edit("\u00b2")

    def test_hand_edited_circled_digit_cannot_empty_the_index(self):
        self._hand_edit("\u2460")

    def test_hand_edited_huge_figure_cannot_empty_the_index(self):
        self._hand_edit("99999999999999999999")

    def test_write_path_drops_a_figure_too_large_for_the_hub(self):
        for value in ("99999999999999999999", 2**31, str(2**31)):
            n = self.note(f"Huge {value}", tokens=value)
            self.assertNotIn("discovery_tokens", n.path.read_text(encoding="utf-8"))
            self.assertIsNone(self.eng.index.conn.execute(
                "SELECT discovery_tokens FROM notes WHERE id=?", (n.id,)).fetchone()[0])
        kept = self.note("Largest kept", tokens=2**31 - 1)
        self.assertIn(f"\ndiscovery_tokens: {2**31 - 1}\n", kept.path.read_text(encoding="utf-8"))
        self.eng.index.rebuild()
        self.assertEqual(self.eng.index.conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 4)


class ShortBoundaryTests(unittest.TestCase):
    def test_unit_is_picked_after_rounding(self):
        cases = {999: "999", 1000: "1.0k", 9949: "9.9k", 9960: "10k", 9999: "10k", 10_000: "10k", 999_499: "999k",
                 999_500: "1.0M", 999_999: "1.0M", 1_000_000: "1.0M", -999_600: "-1.0M", -9960: "-10k", -850: "-850"}
        self.assertEqual({n: tokenomics.short(n) for n in cases}, cases)


A, B = "11111111-aaaa-4aaa-8aaa-000000000001", "22222222-bbbb-4bbb-8bbb-000000000002"


class OverlapTests(unittest.TestCase):
    """A resumed session's file repeats its predecessor's messages (same message ids): each id is counted once."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.vault = self.root / "v"
        self.vault.mkdir()
        self.a = write_transcript(self.root / "p" / f"{A}.jsonl", [("m1", usage(0, 0, 1_000_000), 2), ("m2", usage(0, 0, 1_000_000), 1)])
        self.b = write_transcript(self.root / "p" / f"{B}.jsonl", [("m1", usage(0, 0, 1_000_000), 2), ("m2", usage(0, 0, 1_000_000), 1),
                                                                    ("m3", usage(0, 0, 100_000), 1)])

    def measure(self, sid, path, **kw):
        return tokenomics.measure(self.vault, sid, path, lambda total: True, **kw)

    def test_predecessor_first(self):
        self.assertEqual(self.measure(A, self.a), 2_000_000)
        self.assertEqual(self.measure(B, self.b), 100_000)
        self.assertEqual(self.measure(B, self.b), 100_000)  # measuring again excludes its own ledger: idempotent
        self.assertEqual(self.measure(A, self.a), 2_000_000)

    def test_resumed_first(self):
        self.assertEqual(self.measure(B, self.b), 2_100_000)
        self.assertEqual(self.measure(A, self.a), 0)  # every message already counted

    def test_unused_total_claims_nothing(self):
        self.assertEqual(tokenomics.measure(self.vault, A, self.a, lambda total: False), 2_000_000)
        self.assertEqual(self.measure(B, self.b), 2_100_000)

    def test_dry_run_dedups_in_memory_and_writes_no_ledger(self):
        seen: set = set()
        self.assertEqual(self.measure(A, self.a, seen=seen, record=False), 2_000_000)
        self.assertEqual(self.measure(B, self.b, seen=seen, record=False), 100_000)
        self.assertEqual(tokenomics.claimed_ids(self.vault), set())
        self.assertFalse((self.vault / ".shmem").exists())  # not even the ledger folder or its lock

    def test_lines_without_any_id_never_enter_the_ledger(self):
        t = self.root / "p" / "noid.jsonl"
        line = json.dumps({"type": "assistant", "message": {"role": "assistant", "usage": usage(0, 0, 7)}})
        t.write_text(line + "\n" + line + "\n", encoding="utf-8")
        self.assertEqual(self.measure("noid", t), 14)  # two lines, no id: each its own message, file-local
        self.assertEqual(tokenomics.claimed_ids(self.vault), set())

    def test_lock_held_means_no_figure(self):
        lock = self.vault / ".shmem" / "state" / "tokens" / "ledger.lock"
        lock.parent.mkdir(parents=True)
        lock.write_text("", encoding="utf-8")
        with mock.patch.object(tokenomics, "LEDGER_WAIT_S", 0.05):
            self.assertIsNone(self.measure(A, self.a))
        self.assertTrue(lock.exists())  # someone else's lock is left alone


class SubagentTests(unittest.TestCase):
    def test_subagent_and_workflow_transcripts_are_counted_once_each(self):
        with tempfile.TemporaryDirectory() as d:
            main = write_transcript(Path(d) / f"{A}.jsonl", [("m1", usage(0, 100, 10), 2)])
            side = Path(d) / A
            write_transcript(side / "subagents" / "agent-x.jsonl", [("s1", usage(1, 1000, 0), 3), ("m1", usage(0, 100, 10), 1)])
            write_transcript(side / "subagents" / "workflows" / "wf_1" / "agent-y.jsonl", [("w1", usage(0, 0, 5000), 1)])
            (side / "tool-results").mkdir(parents=True)
            (side / "tool-results" / "x.txt").write_text(json.dumps({"type": "assistant", "message": {"id": "t", "usage": usage(9, 9, 9)}}))
            (side / "subagents" / "agent-x.meta.json").write_text("{}", encoding="utf-8")
            self.assertEqual(tokenomics.session_usage(main), 110 + 1001 + 5000)
            self.assertEqual(len(tokenomics.transcript_files(main)), 3)

    def test_main_transcript_missing_is_none_even_with_subagents(self):
        with tempfile.TemporaryDirectory() as d:
            write_transcript(Path(d) / A / "subagents" / "agent-x.jsonl", [("s1", usage(1, 1000, 0), 1)])
            self.assertIsNone(tokenomics.session_usage(Path(d) / f"{A}.jsonl"))


class OverlapExtractionTests(FakeClaudeBase):
    def _extract(self, order):
        a = write_transcript(self.root / "p" / f"{A}.jsonl", [("m1", usage(0, 0, 1_000_000), 2), ("m2", usage(0, 0, 1_000_000), 1)])
        b = write_transcript(self.root / "p" / f"{B}.jsonl", [("m1", usage(0, 0, 1_000_000), 2), ("m2", usage(0, 0, 1_000_000), 1),
                                                               ("m3", usage(0, 0, 100_000), 1)])
        got = {}
        for sid, path in [(A, a), (B, b)][::order]:
            got[sid] = session_extract.extract_session(self.eng, sid, str(path), "lakesidecrm")["discovery_tokens"]
        self.assertEqual(tokenomics.report(self.eng.index)["overall"]["discovery_tokens"], 2_100_000)  # the unique spend
        self.eng.index.rebuild()  # the figures are in the note files, not only the index
        self.assertEqual(tokenomics.report(self.eng.index)["overall"]["discovery_tokens"], 2_100_000)
        return got

    def test_predecessor_extracted_first(self):
        self.assertEqual(self._extract(1), {A: 2_000_000, B: 100_000})

    def test_resumed_session_extracted_first(self):
        got = self._extract(-1)
        self.assertEqual(got, {B: 2_100_000, A: 0})
        rows = self.eng.index.conn.execute("SELECT COUNT(discovery_tokens) FROM notes WHERE source=?", (f"session:{A}",)).fetchone()
        self.assertEqual(rows[0], 0)  # nothing left to credit: no value, never a made-up one


class MeasureFailsOpenTests(FakeClaudeBase):
    def test_a_measuring_error_costs_the_figure_never_the_notes(self):
        t = write_transcript(self.root / "t.jsonl", [("m1", usage(5, 30000, 2000), 1)])
        with mock.patch.object(tokenomics, "measure", side_effect=OSError("disk gone")):
            res = session_extract.extract_session(self.eng, "sess-oops", str(t), "lakesidecrm")
        self.assertIsNone(res["discovery_tokens"])
        rows = self.eng.index.conn.execute("SELECT type, discovery_tokens FROM notes WHERE source='session:sess-oops'").fetchall()
        self.assertEqual(sorted(r["type"] for r in rows), ["gotcha", "observation", "observation", "session"])
        self.assertEqual([r["discovery_tokens"] for r in rows], [None] * 4)
        self.assertEqual(len(Path(self.root / "calls.jsonl").read_text().splitlines()), 1)  # still one model call
        self.assertTrue((self.eng.vault.shmem_dir / "state" / "extracted" / "sess-oops").exists())  # not queued again


class OverlapBackfillTests(Base):
    def setUp(self):
        super().setUp()
        self.projects = self.root / "claude" / "projects"
        state = self.eng.vault.shmem_dir / "state" / "extracted"
        state.mkdir(parents=True, exist_ok=True)
        self.summaries = {}
        for sid in (A, B, "sess-copy"):
            (state / sid).write_text("2026-12-01T00:00:00", encoding="utf-8")
            self.summaries[sid] = self.note(f"Session {sid[:8]}", type="session", source=f"session:{sid}",
                                            id=observations.session_note_id(sid))
        a = write_transcript(self.projects / "C--repo" / f"{A}.jsonl", [("m1", usage(0, 0, 1_000_000), 2), ("m2", usage(0, 0, 1_000_000), 1)])
        b = write_transcript(self.projects / "C--repo" / f"{B}.jsonl", [("m1", usage(0, 0, 1_000_000), 2), ("m2", usage(0, 0, 1_000_000), 1),
                                                                         ("m3", usage(0, 0, 100_000), 1)])
        c = write_transcript(self.projects / "C--repo" / "sess-copy.jsonl", [("m3", usage(0, 0, 100_000), 1)])
        for i, f in enumerate((a, b, c)):  # oldest transcript first: A, then B, then the pure copy
            os.utime(f, (1_700_000_000 + i * 100, 1_700_000_000 + i * 100))

    def run_backfill(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--vault", str(self.eng.vault.root), "tokens", "backfill", "--transcripts", str(self.projects), *extra])
        self.assertEqual(code, 0)
        return json.loads(out.getvalue())

    def test_dry_run_counts_each_message_once(self):
        res = self.run_backfill("--dry-run")
        self.assertEqual((res["filled_sessions"], res["counted_elsewhere"], res["discovery_tokens"]), (2, 1, 2_100_000))
        self.assertEqual(tokenomics.claimed_ids(self.eng.vault.root), set())

    def test_fill_counts_each_message_once(self):
        res = self.run_backfill()
        self.assertEqual((res["filled_sessions"], res["counted_elsewhere"], res["discovery_tokens"]), (2, 1, 2_100_000))
        self.eng.index.rebuild()
        got = dict(self.eng.index.conn.execute("SELECT source, discovery_tokens FROM notes"))
        self.assertEqual(got, {f"session:{A}": 2_000_000, f"session:{B}": 100_000, "session:sess-copy": None})
        self.assertEqual(tokenomics.claimed_ids(self.eng.vault.root), {"m1", "m2", "m3"})
        again = self.run_backfill()
        self.assertEqual((again["filled_sessions"], again["already_measured"], again["counted_elsewhere"]), (0, 2, 1))


if __name__ == "__main__":
    unittest.main()


class ReleaseFollowUpTests(Base):
    """1.22.0 follow-ups: load always carries a totals line; an unreadable model reply never marks a session done."""

    def test_load_prints_totals_when_it_lists_no_notes(self):
        self.note("Generated rule", tokens=50_000, generated=True)  # accepted but generated: load does not list it
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(["--vault", str(self.eng.vault.root), "load", "--project", "alpha"])
        text = out.getvalue()
        self.assertIn("no accepted notes for this scope", text)
        self.assertIn("Token savings for alpha: 1 measured note took ~50k to discover", text)

    def test_unreadable_reply_leaves_the_session_queued(self):
        t = write_transcript(self.root / "t.jsonl", [("m1", usage(1, 5000, 500), 1)])
        with mock.patch.object(session_extract, "call_model", return_value="Sorry, I cannot help with that."):
            res = session_extract.extract_session(self.eng, "sess-bad", str(t), "alpha")
        self.assertEqual(res, {"skipped": "unreadable model reply"})
        self.assertFalse((self.eng.vault.root / ".shmem" / "state" / "extracted" / "sess-bad").exists())
        log = (self.eng.vault.root / ".shmem" / "logs" / "extract.log").read_text(encoding="utf-8")
        self.assertIn("unreadable model reply", log)


class ImportOverlapTests(Base):
    """A session is counted once, whether shmem measured it first or a claude-mem import brought its figure first."""

    def cm_db(self):
        db = self.root / "cm2.db"
        c = sqlite3.connect(db)
        c.executescript("""
CREATE TABLE observations(id INTEGER PRIMARY KEY, memory_session_id TEXT, project TEXT, text TEXT, type TEXT, title TEXT,
  narrative TEXT, prompt_number INTEGER, discovery_tokens INTEGER, created_at TEXT, created_at_epoch INTEGER);
CREATE TABLE session_summaries(id INTEGER PRIMARY KEY, memory_session_id TEXT, project TEXT, request TEXT,
  prompt_number INTEGER, discovery_tokens INTEGER, created_at TEXT, created_at_epoch INTEGER);""")
        c.execute("INSERT INTO observations VALUES(1,'sess-x','alpha',NULL,'discovery','Found it','n',1,4321,'2026-10-01T08:00:00Z',0)")
        c.execute("INSERT INTO session_summaries VALUES(1,'sess-x','alpha','Ask',2,9876,'2026-10-01T08:10:00Z',0)")
        c.commit()
        c.close()
        return db

    def test_import_drops_the_figure_of_a_session_shmem_measured(self):
        t = write_transcript(self.root / "t.jsonl", [("m1", usage(1, 5000, 500), 1)])
        got = tokenomics.measure(self.eng.vault.root, "sess-x", str(t), lambda total: True)
        self.assertEqual(got, 5501)
        rep = cm.run(self.eng.vault.root, self.cm_db())
        self.assertEqual(rep["tokens_already_measured"], 2)
        self.eng.index.rebuild()
        n = self.eng.index.conn.execute("SELECT COUNT(discovery_tokens) FROM notes").fetchone()[0]
        self.assertEqual(n, 0)

    def test_measure_stands_down_after_an_import_counted_the_session(self):
        rep = cm.run(self.eng.vault.root, self.cm_db())
        self.assertEqual(rep["tokens_already_measured"], 0)
        self.assertTrue(tokenomics.imported(self.eng.vault.root, "sess-x"))
        t = write_transcript(self.root / "t.jsonl", [("m1", usage(1, 5000, 500), 1)])
        self.assertIsNone(tokenomics.measure(self.eng.vault.root, "sess-x", str(t), lambda total: True))
        self.assertFalse(tokenomics.measured(self.eng.vault.root, "sess-x"))

    def test_dry_run_import_marks_nothing(self):
        cm.run(self.eng.vault.root, self.cm_db(), dry_run=True)
        self.assertFalse(tokenomics.imported(self.eng.vault.root, "sess-x"))
