import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from . import ENGINE  # noqa: F401
from shmem import brief, capture, config, observations, session_extract, share, sync, tools, vault
from shmem.api import Engine
from shmem.vault import Note

MEMORY = Path(__file__).resolve().parents[1]
HOOK = MEMORY / "adapters" / "hook.py"
FAKE = Path(__file__).with_name("fake_claude.py")


def run_hook(payload, env_extra, raw=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SHMEM", "CLAUDE_PLUGIN_OPTION"))}
    env.update(env_extra)
    return subprocess.run([sys.executable, str(HOOK), "observe"], input=raw if raw is not None else json.dumps(payload),
                          capture_output=True, text=True, env=env, timeout=20)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.vault = base / "vault"
        self.repo = base / "lakesidecrm"
        (self.repo / ".git").mkdir(parents=True)
        self.eng = Engine(self.vault)
        self.eng.vault.init()
        self.eng.index.rebuild()
        self.on = {"SHMEM_ENABLED": "true", "SHMEM_VAULT": str(self.vault)}

    def tearDown(self):
        self.eng.close()
        self.tmp.cleanup()

    def obs_file(self, sid):
        return Path(capture.log_path(self.vault, sid))


class CaptureUnitTests(unittest.TestCase):
    def test_settings_agree_with_config_load(self):
        for env in ({}, {"SHMEM_ENABLED": "true", "SHMEM_VAULT": "/v"},
                    {"CLAUDE_PLUGIN_OPTION_MEMORY_ENABLED": "true", "CLAUDE_PLUGIN_OPTION_VAULT_PATH": "~/kv"},
                    {"SHMEM_ENABLED": "false", "CLAUDE_PLUGIN_OPTION_MEMORY_ENABLED": "true", "SHMEM_VAULT": "/v"},
                    {"SHMEM_ENABLED": "", "CLAUDE_PLUGIN_OPTION_MEMORY_ENABLED": "1", "SHMEM_VAULT": "/v",
                     "CLAUDE_PLUGIN_OPTION_AUTO_EXTRACT": "false"},
                    {"CLAUDE_PLUGIN_OPTION_MEMORY_ENABLED": "yes", "CLAUDE_PLUGIN_OPTION_AUTO_EXTRACT": "  "}):
            s = config.load(env=env)
            enabled, vault_path, auto = capture.settings_from_env(env)
            self.assertEqual((enabled, auto), (s.memory_enabled, s.auto_extract), env)
            self.assertEqual(Path(vault_path) if vault_path else None, s.vault_path, env)

    def test_safe_name_matches_vault(self):
        for name in ("abc-123", "../../evil", "a/b\\c", "", "x y", "..", "sess:1?*", "C:\\Users\\x\\s.json"):
            self.assertEqual(capture.safe_name(name), vault.safe_name(name), name)

    def test_record_redacts_then_truncates_and_keeps_no_output(self):
        secret = "ghp_" + "a" * 36
        rec = capture.record({"hook_event_name": "PostToolUse", "tool_name": "Bash", "cwd": "C:\\repo",
                              "tool_input": {"command": "x" * 150 + " token=" + secret, "file_path": "C:\\repo\\src\\A.cs"},
                              "tool_response": {"stdout": "OUTPUT-SHOULD-NOT-APPEAR"}})
        line = json.dumps(rec)
        self.assertNotIn("ghp_", line)
        self.assertNotIn("aaaaaaaa", line)
        self.assertNotIn("OUTPUT-SHOULD-NOT-APPEAR", line)
        self.assertLessEqual(len(rec["cmd"]), capture.MAX_TEXT)
        self.assertEqual(rec["files"], ["src/A.cs"])
        self.assertTrue(rec["ok"])
        rec = capture.record({"tool_name": "Bash", "tool_input": {"command": "psql password=hunter2 -c 'select 1'"}})
        self.assertIn("[REDACTED]", rec["cmd"])
        self.assertNotIn("hunter2", rec["cmd"])

    def test_leading_cd_is_dropped_from_commands(self):
        rec = capture.record({"tool_name": "Bash", "tool_input": {"command": 'cd "C:/a b/repo" && dotnet build'}})
        self.assertEqual(rec["cmd"], "dotnet build")
        rec = capture.record({"tool_name": "Bash", "tool_input": {"command": "cd backend; dotnet test"}})
        self.assertEqual(rec["cmd"], "dotnet test")

    def test_failure_event_records_error(self):
        rec = capture.record({"hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
                              "tool_input": {"command": "dotnet build"}, "error": "Exit code 1\nerror CS0103 " + "y" * 400})
        self.assertFalse(rec["ok"])
        self.assertTrue(rec["err"].startswith("Exit code 1 error CS0103"))
        self.assertLessEqual(len(rec["err"]), capture.MAX_TEXT)
        rec = capture.record({"hook_event_name": "PostToolUseFailure", "tool_name": "Read", "is_interrupt": True,
                              "error": "x", "tool_input": {}})
        self.assertEqual(rec["err"], "interrupted")

    def test_multi_edit_and_grep_fields(self):
        rec = capture.record({"tool_name": "Grep", "tool_input": {"pattern": "LoanAppService", "path": "backend"}})
        self.assertEqual((rec["cmd"], rec["files"]), ("LoanAppService", ["backend"]))
        rec = capture.record({"tool_name": "MultiEdit", "tool_input": {"file_path": "a.cs", "edits": [{"old_string": "SECRETX"}]}})
        self.assertEqual(rec["files"], ["a.cs"])
        self.assertNotIn("SECRETX", json.dumps(rec))

    def test_size_cap_writes_one_marker_then_stops(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(capture, "MAX_FILE_BYTES", 400):
            rec = {"t": "2026-12-17T10:00:00", "tool": "Bash", "ok": True, "cmd": "x" * 100}
            results = [capture.append(d, "s1", rec) for _ in range(10)]
            lines = Path(capture.log_path(d, "s1")).read_text(encoding="utf-8").splitlines()
            self.assertEqual(sum(1 for line in lines if '"capped"' in line), 1)
            self.assertLessEqual(Path(capture.log_path(d, "s1")).stat().st_size, 400 + 60)
            self.assertFalse(results[-1])
            self.assertIn("capture limit reached", capture.digest(capture.read(d, "s1")))

    def test_digest_and_day(self):
        recs = [{"t": "2026-12-15T09:05:00", "tool": "Edit", "ok": True, "files": ["a.cs"]},
                {"t": "2026-12-15T09:06:00", "tool": "Bash", "ok": False, "cmd": "dotnet test", "err": "Exit code 1"}]
        text = capture.digest(recs)
        self.assertEqual(text.splitlines(), ["09:05 Edit ok a.cs", "09:06 Bash ERROR `dotnet test` error: Exit code 1"])
        self.assertEqual(capture.session_day(recs + [{"t": "2026-12-16T08:00:00", "tool": "Read"}]), "2026-12-16")
        self.assertEqual(capture.session_day([]), "")
        spread = [{"t": "2026-12-15T09:00:00", "files": ["plugins/x/sync.py"]},
                  {"t": "2026-12-17T09:00:00", "files": ["plugins/x/sync.py", "b.cs"]},
                  {"t": "2026-12-16T09:00:00", "files": ["docs/a.md"]}]
        self.assertEqual(capture.day_for(spread, ["sync.py"]), "2026-12-17")
        self.assertEqual(capture.day_for(spread, ["x/docs/a.md"]), "2026-12-16")
        self.assertEqual(capture.day_for(spread, ["other/a.md"]), "")
        self.assertEqual(capture.day_for(spread, ["docs\\a.md"]), "2026-12-16")
        self.assertEqual(capture.day_for(spread, []), "")
        self.assertLessEqual(len(capture.digest(recs * 500, max_chars=1000)), 1100)


class CaptureHookTests(Base):
    payload = {"hook_event_name": "PostToolUse", "session_id": "sess-a", "tool_name": "Bash",
               "tool_input": {"command": "dotnet build api_key=abcdef123456"}, "tool_response": {"stdout": "built"}}

    def test_hook_appends_one_redacted_line(self):
        r = run_hook({**self.payload, "cwd": str(self.repo)}, self.on)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        lines = self.obs_file("sess-a").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        rec = json.loads(lines[0])
        self.assertEqual((rec["tool"], rec["ok"]), ("Bash", True))
        self.assertNotIn("abcdef123456", lines[0])

    def test_child_flag_and_off_switches_do_nothing(self):
        for extra in ({**self.on, "SHMEM_CHILD": "1"}, {"SHMEM_VAULT": str(self.vault)},
                      {**self.on, "CLAUDE_PLUGIN_OPTION_AUTO_EXTRACT": "false"}):
            r = run_hook(self.payload, extra)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), extra)
        self.assertFalse((self.vault / ".shmem" / "state" / "obs").exists())

    def test_traversal_session_id_stays_in_obs_folder(self):
        run_hook({**self.payload, "session_id": "../../../escape"}, self.on)
        files = list((self.vault / ".shmem" / "state" / "obs").iterdir())
        self.assertEqual([f.name for f in files], ["escape.jsonl"])
        self.assertFalse((self.vault.parent / "escape.jsonl").exists())

    def test_garbage_fails_open(self):
        for raw in ("not json", "[1, 2]", ""):
            r = run_hook(None, self.on, raw=raw)
            self.assertEqual((r.returncode, r.stdout), (0, ""), raw)
        self.assertFalse(any((self.vault / ".shmem" / "state" / "obs").glob("*.jsonl"))
                         if (self.vault / ".shmem" / "state" / "obs").exists() else False)


class ParserTests(unittest.TestCase):
    def test_parse_keeps_valid_typed_items_only(self):
        items = observations.parse({"observations": [
            {"type": "BugFix", "title": "  Fix   it ", "narrative": "n", "files": ["a", "a", 3, None], "facts": "nope"},
            {"type": "opinion", "title": "x"}, {"type": "change", "title": ""}, "string", {"title": "no type"}]})
        self.assertEqual(items, [{"type": "bugfix", "title": "Fix it", "narrative": "n", "files": ["a", "3"], "facts": []}])
        self.assertEqual(observations.parse({"notes": []}), [])
        self.assertEqual(observations.parse({"observations": "x"}), [])
        many = observations.parse({"observations": [{"type": "change", "title": f"t{i}"} for i in range(40)]})
        self.assertEqual(len(many), observations.MAX_PER_SESSION)

    def test_one_reply_gives_candidates_and_observations(self):
        data = session_extract.parse_output("Here you go:\n" + json.dumps({
            "summary": "s", "notes": [{"type": "rule", "title": "r", "body": "b"}],
            "observations": [{"type": "feature", "title": "Added X", "narrative": "n", "files": ["f"], "facts": ["k"]}]}))
        self.assertEqual(len(data["notes"]), 1)
        self.assertEqual(observations.parse(data)[0]["type"], "feature")


class ExtractionTests(Base):
    def setUp(self):
        super().setUp()
        self.record = self.vault.parent / "calls.jsonl"
        self.stdin_copy = self.vault.parent / "stdin.txt"
        env = {"SHMEM_CLAUDE_CMD": json.dumps([sys.executable, str(FAKE)]), "FAKE_CLAUDE_RECORD": str(self.record),
               "FAKE_CLAUDE_STDIN": str(self.stdin_copy)}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def transcript(self):
        t = self.repo / "t.jsonl"
        lines = []
        for i in range(30):
            lines.append(json.dumps({"type": "user", "timestamp": "2026-12-14T08:00:00Z",
                                     "message": {"role": "user", "content": f"Question {i} about subform validation " * 3}}))
            lines.append(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": f"Answer {i} " * 10}]}}))
        t.write_text("\n".join(lines), encoding="utf-8")
        return t

    def capture_some(self, sid):
        capture.append(self.vault, sid, {"t": "2026-12-15T09:05:00", "tool": "Edit", "ok": True,
                                         "files": ["backend/src/Loan/LoanAppService.cs"]})
        capture.append(self.vault, sid, {"t": "2026-12-15T09:07:00", "tool": "Bash", "ok": False,
                                         "cmd": "dotnet test", "err": "Exit code 1"})

    def test_one_call_writes_observations_per_project(self):
        self.capture_some("sess-o")
        res = session_extract.extract_session(self.eng, "sess-o", str(self.transcript()), "lakesidecrm")
        self.assertEqual((res["notes"], res["observations"], res["summary"]), (1, 2, True))
        self.assertEqual(len(self.record.read_text().splitlines()), 1)  # still exactly one model call
        stdin = self.stdin_copy.read_text(encoding="utf-8")
        self.assertIn("=== TOOL LOG", stdin)
        self.assertIn("09:07 Bash ERROR `dotnet test` error: Exit code 1", stdin)
        self.assertFalse(self.obs_file("sess-o").exists())  # the capture is consumed

        obs = [n for n in self.eng.vault.iter_notes() if n.type == "observation"]
        self.assertEqual(len(obs), 2)
        for n in obs:
            rel = n.path.relative_to(self.vault).as_posix()
            self.assertTrue(rel.startswith("projects/lakesidecrm/observations/"), rel)
            self.assertEqual((n.status, n.generated, n.source), ("accepted", True, "session:sess-o"))
            self.assertEqual(n.extra["day"], "2026-12-15")  # the day of the work, not of the extraction
            self.assertEqual(n.extra["session_note"], vault.stable_id("session", "sess-o"))
        fix = next(n for n in obs if n.extra["kind"] == "bugfix")
        self.assertNotIn("ghp_", fix.path.read_text(encoding="utf-8"))
        self.assertEqual(fix.extra["files"], ["backend/src/Loan/LoanAppService.cs", "C:\\repo\\a: b.cs"])  # frontmatter round-trip
        self.assertEqual(fix.extra["facts"], ["fix lives in LoanAppService", "quote \" and colon: kept"])
        self.assertIn("## Files", fix.body)

    def test_reply_without_observations_still_works(self):
        reply = self.vault.parent / "reply.json"
        reply.write_text(json.dumps({"summary": "s" * 20, "notes": [{"type": "rule", "title": "Old shape", "body": "b"}]}),
                         encoding="utf-8")
        with mock.patch.dict(os.environ, {"FAKE_CLAUDE_REPLY": str(reply)}):
            res = session_extract.extract_session(self.eng, "sess-old", str(self.transcript()), "lakesidecrm")
        self.assertEqual((res["notes"], res["observations"]), (1, 0))
        self.assertNotIn("=== TOOL LOG", self.stdin_copy.read_text(encoding="utf-8"))  # nothing captured, no section

    def test_no_project_writes_no_observations(self):
        res = session_extract.extract_session(self.eng, "sess-np", str(self.transcript()), "")
        self.assertEqual(res["observations"], 0)
        self.assertFalse([n for n in self.eng.vault.iter_notes() if n.type == "observation"])

    def test_day_falls_back_to_transcript(self):
        session_extract.extract_session(self.eng, "sess-t", str(self.transcript()), "lakesidecrm")
        days = {n.extra["day"] for n in self.eng.vault.iter_notes() if n.type == "observation"}
        self.assertEqual(len(days), 1)
        self.assertTrue(days.pop().startswith("2026-12-1"))  # 2026-12-14 UTC, shown in local time

    def test_observations_stay_out_of_brief_recall_and_hub_but_are_searchable(self):
        self.capture_some("sess-x")
        session_extract.extract_session(self.eng, "sess-x", str(self.transcript()), "lakesidecrm")
        self.assertNotIn("observation", share.NOTE_TYPES)
        text = brief.session_brief(self.eng.index, "lakesidecrm")
        self.assertNotIn("Subform skips validation on save", text)
        self.assertNotIn("Validate subforms before save", text)
        self.assertEqual(brief.prompt_recall(self.eng.index, "subform skips validation on save", "lakesidecrm"), "")
        with mock.patch.object(share, "decide", return_value=(True, "")):
            payload = sync.build_payload(self.eng)
        self.assertFalse([n for n in payload["notes"] if "observation" in n["vaultId"] or n["title"].startswith("Validate subforms")])
        hits = tools.call(self.eng, "memory_search", {"query": "subform validation save", "project": "lakesidecrm"})
        self.assertIn("Subform skips validation on save", [h["title"] for h in hits])
        self.assertNotIn("observation", tools.WRITE_TYPES)

    def test_prune_drops_old_capture_logs_only(self):
        self.capture_some("old")
        self.capture_some("new")
        old = self.obs_file("old")
        os.utime(old, (old.stat().st_atime - 30 * 86400, old.stat().st_mtime - 30 * 86400))
        self.assertEqual(session_extract.prune_captures(self.vault), 1)
        self.assertEqual([p.name for p in old.parent.iterdir()], ["new.jsonl"])


class TimelineTests(Base):
    def add(self, sid, day, seq, kind, title, created, project="lakesidecrm"):
        item = {"type": kind, "title": title, "narrative": f"{title} narrative", "files": ["a.cs"], "facts": ["f"]}
        n = observations.to_note(item, sid, project, day, seq)
        n.created = created
        self.eng.write_note(n)

    def test_rows_group_by_project_day_session_in_order(self):
        self.add("s1", "2026-12-15", 0, "discovery", "First of s1", "2026-12-15T10:00:00")
        self.add("s1", "2026-12-15", 1, "bugfix", "Second of s1", "2026-12-15T10:00:01")
        self.add("s2", "2026-12-16", 0, "feature", "Only of s2", "2026-12-16T09:00:00")
        self.add("s3", "2026-12-16", 0, "change", "Other project", "2026-12-16T09:00:00", project="obsbank")
        rows = observations.rows(self.eng.index)
        self.assertEqual([r["title"] for r in rows if r["project"] == "lakesidecrm"],
                         ["Only of s2", "First of s1", "Second of s1"])
        self.assertEqual(rows[0]["narrative"], rows[0]["title"] + " narrative")
        tl = observations.timeline(observations.rows(self.eng.index, project="lakesidecrm"))
        self.assertEqual(len(tl), 1)
        self.assertEqual([d["day"] for d in tl[0]["days"]], ["2026-12-16", "2026-12-15"])
        self.assertEqual([o["seq"] for o in tl[0]["days"][1]["sessions"][0]["items"]], [0, 1])
        self.assertEqual([r["title"] for r in observations.rows(self.eng.index, kind="bugfix")], ["Second of s1"])
        payload = observations.view_payload(self.eng.index)
        self.assertEqual(set(payload[0]), {"id", "project", "kind", "title", "narrative", "files", "facts", "session",
                                           "session_note", "day", "seq", "path"})

    def test_view_embeds_observations_and_template_has_the_page(self):
        from shmem import view
        self.add("s1", "2026-12-15", 0, "bugfix", "Fixed </script> in titles", "2026-12-15T10:00:00")
        out = view.build(self.eng.vault, Path(self.tmp.name) / "out" / "index.html")
        js = out.with_name("data.js").read_text(encoding="utf-8")
        self.assertNotIn("</script>", js)  # the payload stays inert inside a script tag
        data = json.loads(js[len("window.VAULT_DATA = "):].rstrip().rstrip(";"))
        self.assertEqual([(o["kind"], o["title"]) for o in data["observations"]], [("bugfix", "Fixed </script> in titles")])
        self.assertTrue(any(n["id"] == data["observations"][0]["id"] for n in data["notes"]))  # each item links to its note
        page = out.read_text(encoding="utf-8")
        for needle in ("#/observations", "function vObservations", "'observations', 'Observations'", "data-kind", "filters belong to one page"):
            self.assertIn(needle, page)

    def test_cli_runner_text_and_json(self):
        self.add("s1", "2026-12-15", 0, "bugfix", "Fixed the loan save", "2026-12-15T10:00:00")
        args = argparse.Namespace(vault=str(self.vault), project="lakesidecrm", type=None, json=True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(observations.run(args), 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data[0]["days"][0]["sessions"][0]["items"][0]["title"], "Fixed the loan save")
        args.json = False
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            observations.run(args)
        self.assertIn("bugfix    Fixed the loan save  [a.cs]", out.getvalue())
        from shmem import cli
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["observations", "--vault", str(self.vault), "--type", "bugfix", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())[0]["project"], "lakesidecrm")
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            cli.main(["write", "--vault", str(self.vault), "--type", "observation", "--title", "x"])
        args.project = "nothing-here"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            observations.run(args)
        self.assertIn("No observations yet", out.getvalue())


if __name__ == "__main__":
    unittest.main()
