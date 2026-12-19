import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem import session_extract
from shmem.api import Engine
from shmem.vault import Note

MEMORY = Path(__file__).resolve().parents[1]
HOOK = MEMORY / "adapters" / "hook.py"
MCP = MEMORY / "adapters" / "mcp_server.py"
FAKE = Path(__file__).with_name("fake_claude.py")


def run_hook(event, payload, env_extra=None, timeout=20):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SHMEM", "CLAUDE_PLUGIN_OPTION"))}
    env.update(env_extra or {})
    return subprocess.run([sys.executable, str(HOOK), event], input=json.dumps(payload), capture_output=True,
                          text=True, env=env, timeout=timeout)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.vault = base / "vault"
        self.repo = base / "lakesidecrm"
        (self.repo / ".git").mkdir(parents=True)
        self.eng = Engine(self.vault)
        self.eng.vault.init()
        self.eng.write_note(Note(type="gotcha", title="Imports overwrite forms", body="Re-importing wipes edits to forms.",
                                 project="lakesidecrm", source="WI 9", status="accepted"))
        self.eng.index.rebuild()
        self.on = {"SHMEM_ENABLED": "true", "SHMEM_VAULT": str(self.vault)}

    def tearDown(self):
        self.eng.close()
        # A detached extraction worker runs with the vault as its working folder and can outlive the test by a moment;
        # on Windows that folder cannot be removed until it exits.
        for _ in range(40):
            try:
                self.tmp.cleanup()
                return
            except (PermissionError, OSError):
                time.sleep(0.25)
        self.tmp.cleanup()


class HookTests(Base):
    def test_child_flag_exits_zero_and_does_nothing(self):
        for event in ("session_start", "prompt", "post_tool", "observe", "stop", "precompact", "session_end"):
            r = run_hook(event, {"cwd": str(self.repo), "prompt": "re-importing the forms again please",
                                 "session_id": "s1", "transcript_path": str(self.repo / "t.jsonl")},
                         {**self.on, "SHMEM_CHILD": "1"})
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), event)
        self.assertFalse((self.vault / ".shmem" / "state").exists())

    def test_off_by_default_prints_nothing(self):
        r = run_hook("session_start", {"cwd": str(self.repo)}, {"SHMEM_VAULT": str(self.vault)})
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_session_start_prints_brief_json(self):
        r = run_hook("session_start", {"cwd": str(self.repo)}, self.on)
        self.assertEqual(r.returncode, 0)
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "SessionStart")
        self.assertIn("Imports overwrite forms", out["additionalContext"])
        self.assertLessEqual(len(out["additionalContext"]), 6000)

    def test_session_start_waits_briefly_for_another_build_then_stays_silent(self):
        """No index, and another process holds the build lock: the hook waits a few seconds, never its whole timeout,
        then prints nothing (fails open) and builds nothing of its own."""
        import time
        from shmem import index as index_mod
        self.eng.close()
        (self.vault / ".shmem" / "index.db").unlink()
        with index_mod.rebuild_lock(self.vault / ".shmem" / "index.lock", wait=0) as got:
            self.assertTrue(got)
            started = time.monotonic()
            r = run_hook("session_start", {"cwd": str(self.repo)}, self.on)
            took = time.monotonic() - started
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertLess(took, 9)  # the SessionStart hook timeout is 10 s
        self.assertFalse((self.vault / ".shmem" / "index.db").exists())
        r = run_hook("session_start", {"cwd": str(self.repo)}, self.on)  # lock free: builds and briefs again
        self.assertIn("Imports overwrite forms", json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"])

    def test_prompt_recall_and_silence(self):
        r = run_hook("prompt", {"cwd": str(self.repo), "prompt": "why does re-importing wipe my forms again?"}, self.on)
        self.assertIn("Imports overwrite forms", json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"])
        self.assertLessEqual(len(json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]), 1200)
        r = run_hook("prompt", {"cwd": str(self.repo), "prompt": "completely unrelated zebra quantum question"}, self.on)
        self.assertEqual(r.stdout, "")

    def test_prompt_hook_silent_on_version_mismatch(self):
        self.eng.index.conn.execute("PRAGMA user_version = 4")  # an index built by an older engine
        self.eng.index.conn.commit()
        self.eng.close()
        db = self.vault / ".shmem" / "index.db"
        before = db.stat().st_mtime_ns
        r = run_hook("prompt", {"cwd": str(self.repo), "prompt": "why does re-importing wipe my forms again?"}, self.on)
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertEqual(db.stat().st_mtime_ns, before)  # never rebuilt inside the per-prompt hook

    def test_recall_can_be_switched_off(self):
        r = run_hook("prompt", {"cwd": str(self.repo), "prompt": "why does re-importing wipe my forms again?"},
                     {**self.on, "CLAUDE_PLUGIN_OPTION_PROMPT_RECALL": "false"})
        self.assertEqual(r.stdout, "")

    def test_fails_open_on_garbage(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("SHMEM")}
        env.update(self.on)
        (self.vault / ".shmem" / "index.db").write_bytes(b"not a database")
        r = subprocess.run([sys.executable, str(HOOK), "prompt"], input='{"cwd": "%s", "prompt": "re-importing the forms please"}'
                           % str(self.repo).replace("\\", "/"), capture_output=True, text=True, env=env)
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertTrue((self.vault / ".shmem" / "logs" / "hooks.log").exists())

    def test_post_tool_marks_project_stale_only_for_code_files(self):
        run_hook("post_tool", {"cwd": str(self.repo), "tool_name": "Edit", "tool_input": {"file_path": "a/b/Thing.cs"}}, self.on)
        run_hook("post_tool", {"cwd": str(self.repo), "tool_name": "Edit", "tool_input": {"file_path": "README.md"}}, self.on)
        stale = self.vault / ".shmem" / "state" / "stale"
        self.assertEqual([p.name for p in stale.glob("*.json")], ["lakesidecrm.json"])

    def test_stop_records_cursor_without_model(self):
        t = self.repo / "t.jsonl"
        t.write_text('{"type":"user"}\n', encoding="utf-8")
        run_hook("stop", {"cwd": str(self.repo), "session_id": "s9", "transcript_path": str(t)}, self.on)
        cur = json.loads((self.vault / ".shmem" / "state" / "cursors" / "s9.json").read_text())
        self.assertEqual(cur["offset"], t.stat().st_size)

    def test_hook_start_time(self):
        t0 = time.perf_counter()
        run_hook("prompt", {"cwd": str(self.repo), "prompt": "why does re-importing wipe my forms again?"}, self.on)
        self.assertLess(time.perf_counter() - t0, 2.0)  # generous ceiling; the real figure is reported by the build


class ExtractionTests(Base):
    def make_transcript(self):
        t = self.repo / "t.jsonl"
        lines = []
        for i in range(30):
            lines.append(json.dumps({"type": "user", "message": {"role": "user", "content": f"Question {i} about forms and validation on the loan screen " * 3}}))
            lines.append(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": f"Answer {i}: the subform skips validation " * 3}]}}))
        t.write_text("\n".join(lines), encoding="utf-8")
        return t

    def with_fake(self):
        self.record = self.vault.parent / "calls.jsonl"
        os.environ["SHMEM_CLAUDE_CMD"] = json.dumps([sys.executable, str(FAKE)])
        os.environ["FAKE_CLAUDE_RECORD"] = str(self.record)
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("SHMEM_CLAUDE_CMD", "FAKE_CLAUDE_RECORD")])

    def test_extraction_runs_child_with_flag_once_and_writes_inbox(self):
        self.with_fake()
        t = self.make_transcript()
        res = session_extract.extract_session(self.eng, "sess-1", str(t), "lakesidecrm")
        self.assertEqual(res["notes"], 1)
        calls = [json.loads(l) for l in self.record.read_text().splitlines()]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["shmem_child"], "1")
        self.assertIn("--no-session-persistence", calls[0]["args"])
        notes = {n.title: n for n in self.eng.vault.iter_notes()}
        cand = notes["Validation hides on subforms"]
        self.assertEqual((cand.status, cand.scope, cand.generated), ("inbox", "personal", True))
        self.assertNotIn("Sup3rS3cret", cand.body)
        self.assertEqual(notes[next(k for k in notes if k.startswith("Session "))].status, "accepted")
        # second request for the same session never calls the model again
        again = session_extract.extract_session(self.eng, "sess-1", str(t), "lakesidecrm")
        self.assertIn("skipped", again)
        self.assertEqual(len(self.record.read_text().splitlines()), 1)

    def test_precompact_queues_session_end_runs_worker_once(self):
        self.with_fake()
        t = self.make_transcript()
        payload = {"cwd": str(self.repo), "session_id": "sess-2", "transcript_path": str(t)}
        run_hook("precompact", payload, {**self.on, "SHMEM_CLAUDE_CMD": os.environ["SHMEM_CLAUDE_CMD"],
                                          "FAKE_CLAUDE_RECORD": str(self.record)})
        self.assertTrue((self.vault / ".shmem" / "state" / "queue" / "sess-2.json").exists())
        self.assertFalse(self.record.exists())  # PreCompact only queues
        run_hook("session_end", payload, {**self.on, "SHMEM_CLAUDE_CMD": os.environ["SHMEM_CLAUDE_CMD"],
                                           "FAKE_CLAUDE_RECORD": str(self.record)})
        for _ in range(60):  # the worker is detached; wait for it
            if (self.vault / ".shmem" / "state" / "extracted" / "sess-2").exists():
                break
            time.sleep(0.25)
        self.assertTrue((self.vault / ".shmem" / "state" / "extracted" / "sess-2").exists())
        self.assertEqual(len(self.record.read_text().splitlines()), 1)

    def test_auto_extract_off_queues_nothing(self):
        t = self.make_transcript()
        run_hook("session_end", {"cwd": str(self.repo), "session_id": "sess-3", "transcript_path": str(t)},
                 {**self.on, "CLAUDE_PLUGIN_OPTION_AUTO_EXTRACT": "false"})
        self.assertFalse((self.vault / ".shmem" / "state" / "queue").exists())


class McpTests(Base):
    def talk(self, messages, env_extra=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SHMEM", "CLAUDE_PLUGIN_OPTION"))}
        env.update(env_extra if env_extra is not None else self.on)
        r = subprocess.run([sys.executable, str(MCP)], input="\n".join(json.dumps(m) for m in messages) + "\n",
                           capture_output=True, text=True, env=env, timeout=30)
        return [json.loads(l) for l in r.stdout.splitlines()]

    def test_lists_ten_tools_and_searches(self):
        out = self.talk([{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                         {"jsonrpc": "2.0", "method": "notifications/initialized"},
                         {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                         {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "memory_search", "arguments": {"query": "re-importing forms"}}}])
        self.assertEqual(len(out), 3)  # the notification gets no reply
        names = {t["name"] for t in out[1]["result"]["tools"]}
        self.assertEqual(names, {"memory_search", "memory_get", "memory_write", "project_context", "module_context",
                                 "module_inventory", "entity_lookup", "code_search", "form_lookup", "graph_neighbors",
                                 "list_projects"})
        hits = json.loads(out[2]["result"]["content"][0]["text"])
        self.assertEqual(hits[0]["title"], "Imports overwrite forms")
        self.assertNotIn("body", hits[0])  # search never returns full text

    def test_memory_write_lands_in_inbox_and_redacts(self):
        out = self.talk([{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "memory_write", "arguments": {
            "type": "rule", "title": "Candidate", "body": "token: ghp_abcdefghijklmnopqrstuvwxyz0123456789", "project": "lakesidecrm"}}}])
        res = json.loads(out[0]["result"]["content"][0]["text"])
        self.assertEqual(res["status"], "inbox")
        self.assertTrue(res["location"].startswith("inbox/"))
        text = (self.vault / res["location"]).read_text(encoding="utf-8")
        self.assertNotIn("ghp_abcdefgh", text)

    def test_memory_off_lists_no_tools_and_unresolved_placeholders_count_as_unset(self):
        off = self.talk([{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}], {"SHMEM_VAULT": str(self.vault)})
        self.assertEqual(off[0]["result"]["tools"], [])
        ph = self.talk([{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}],
                       {"SHMEM_ENABLED": "${user_config.memory_enabled}", "SHMEM_VAULT": "${user_config.vault_path}"})
        self.assertEqual(ph[0]["result"]["tools"], [])


if __name__ == "__main__":
    unittest.main()
