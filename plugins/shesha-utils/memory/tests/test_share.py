import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from . import ENGINE  # noqa: F401
from shmem import brief, config, share, share_cmd, sync
from shmem.api import Engine
from shmem.vault import Note
from .test_sync import MockHub
import threading
from http.server import HTTPServer


class ShareTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.eng = Engine(Path(self.tmp.name) / "v")
        self.eng.vault.init()
        self.root = self.eng.vault.root
        self.a = self.eng.write_note(Note(type="gotcha", title="Alpha gotcha", body="plain advice", project="alpha", source="s:1", status="accepted"))
        self.b = self.eng.write_note(Note(type="rule", title="Beta rule", body="about Acme Corp billing", project="beta", source="s:2", status="accepted"))
        self.c = self.eng.write_note(Note(type="decision", title="Beta ref", body="see https://intranet.example.com and ticket 123456", project="beta", source="s:3", status="accepted"))
        self.eng.index.rebuild()

    def tearDown(self):
        self.eng.close()
        self.tmp.cleanup()

    def ids(self, payload):
        return {n["vaultId"] for n in payload["notes"]}

    def test_everything_is_off_by_default(self):
        payload, report = sync.plan(self.eng)
        self.assertEqual(payload["notes"], [])
        self.assertEqual(report["held_back"]["not_opted_in"], 3)

    def test_opt_in_is_per_project_and_a_project_choice_beats_the_default(self):
        share.set_project(self.root, "alpha", True)
        self.assertEqual(self.ids(sync.build_payload(self.eng)), {self.a.id})
        share.set_default(self.root, True)
        share.set_project(self.root, "beta", False)
        self.assertEqual(self.ids(sync.build_payload(self.eng)), {self.a.id})
        share.set_project(self.root, "beta", True)
        self.assertEqual(len(sync.build_payload(self.eng)["notes"]), 3)

    def test_project_rows_carry_the_sharing_flag(self):
        self.eng.vault.write_json("projects/alpha/_modules.json", {"project": "alpha", "props": {}, "modules": []})
        share.set_project(self.root, "alpha", True)
        projects = {p["name"]: p["sharing"] for p in sync.build_payload(self.eng)["projects"]}
        self.assertTrue(projects["alpha"])

    def test_deny_list_holds_back_whole_words_only(self):
        share.set_project(self.root, "beta", True)
        share.edit_terms(self.root, ["Acme Corp"])
        payload, report = sync.plan(self.eng)
        self.assertNotIn(self.b.id, self.ids(payload))
        self.assertIn(self.c.id, self.ids(payload))
        self.assertEqual(report["held_back"]["blocked_term"], 1)
        share.edit_terms(self.root, ["Acme Corp"], remove=True)
        share.edit_terms(self.root, ["Acm"])  # a fragment of a word does not match
        self.assertIn(self.b.id, self.ids(sync.build_payload(self.eng)))

    def test_domain_terms_are_a_second_list(self):
        share.set_project(self.root, "beta", True)
        share.edit_terms(self.root, ["billing"], domain=True)
        self.assertNotIn(self.b.id, self.ids(sync.build_payload(self.eng)))

    def test_retract_stops_sharing_and_tells_the_hub(self):
        share.set_project(self.root, "alpha", True)
        self.assertTrue(share.retract(self.root, self.a.id))
        self.assertFalse(share.retract(self.root, self.a.id))
        payload, report = sync.plan(self.eng)
        self.assertEqual(payload["notes"], [])
        self.assertEqual(payload["retractedNotes"], [self.a.id])
        self.assertEqual(report["held_back"]["retracted"], 1)

    def test_check_warns_about_what_a_deny_list_cannot_know(self):
        plan = share.plan(self.root, list(self.eng.vault.iter_notes()), ["beta"], assume_on=True)
        flagged = {w["id"]: w["check"] for w in plan["double_check"]}
        self.assertIn(self.c.id, flagged)
        self.assertIn("web address or host", flagged[self.c.id])
        self.assertIn("number with 4+ digits", flagged[self.c.id])
        self.assertEqual(sum(plan["would_share"].values()), 2)

    def test_hub_request_to_opt_out_is_applied_and_opt_in_is_only_recorded(self):
        share.set_project(self.root, "alpha", True)
        self.assertEqual(share.apply_request(self.root, "alpha", False), "applied")
        self.assertFalse(share.enabled(share.load(self.root), "alpha"))
        self.assertEqual(share.apply_request(self.root, "beta", True), "recorded")
        cfg = share.load(self.root)
        self.assertFalse(share.enabled(cfg, "beta"))
        self.assertEqual(cfg["requests"], [{"project": "beta", "wants": "on"}])
        share.set_project(self.root, "beta", True)  # the owner's own opt-in clears the request
        self.assertEqual(share.load(self.root)["requests"], [])

    def test_pull_applies_sharing_requests_through_the_hub(self):
        MockHub.state = {"notes": {}, "pending": [
            {"id": "s1", "action": "SetSharing", "payloadJson": json.dumps({"project": "alpha", "enabled": False})},
            {"id": "s2", "action": "SetSharing", "payloadJson": json.dumps({"project": "beta", "enabled": True})}], "acked": []}
        srv = HTTPServer(("127.0.0.1", 0), MockHub)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        share.set_project(self.root, "alpha", True)
        args = SimpleNamespace(vault=str(self.root), hub_url=f"http://127.0.0.1:{srv.server_address[1]}", dry_run=False, project=None, user=None)
        buf = io.StringIO()
        with mock.patch.dict("os.environ", {"SHMEM_HUB_TOKEN": "tok"}), contextlib.redirect_stdout(buf):
            self.assertEqual(sync.pull(args), 0)
        srv.shutdown()
        out = json.loads(buf.getvalue())
        self.assertEqual([r["outcome"] for r in out["sharing_requests"]], ["applied", "recorded"])
        self.assertEqual(MockHub.state["acked"], ["s1", "s2"])
        self.assertFalse(share.enabled(share.load(self.root), "alpha"))

    def test_push_reports_what_was_held_back(self):
        MockHub.state = {"notes": {}, "pending": [], "acked": []}
        srv = HTTPServer(("127.0.0.1", 0), MockHub)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        args = SimpleNamespace(vault=str(self.root), hub_url=f"http://127.0.0.1:{srv.server_address[1]}", dry_run=False, project=None, user=None)
        buf = io.StringIO()
        with mock.patch.dict("os.environ", {"SHMEM_HUB_TOKEN": "tok"}), contextlib.redirect_stdout(buf):
            sync.push(args)
        srv.shutdown()
        out = json.loads(buf.getvalue().splitlines()[-1])
        self.assertEqual(out["held_back"], {"not_opted_in": 3})
        self.assertEqual(MockHub.state["notes"], {})

    def test_opting_in_needs_the_owners_yes(self):
        args = SimpleNamespace(vault=str(self.root), action="on", project="alpha", yes=False)
        buf, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin.isatty", return_value=False), contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            self.assertEqual(share_cmd.run(args), 1)
        self.assertFalse(share.enabled(share.load(self.root), "alpha"))
        self.assertIn("explicit yes", err.getvalue())
        with mock.patch("builtins.input", return_value="yes"), mock.patch("sys.stdin.isatty", return_value=True), contextlib.redirect_stdout(buf):
            self.assertEqual(share_cmd.run(args), 0)
        self.assertTrue(share.enabled(share.load(self.root), "alpha"))

    def test_share_on_shows_a_readable_plan(self):
        plan = {"would_share": {"gotcha": 2, "rule": 1}, "held_back": {"blocked_term": 1, "retracted": 0, "not_opted_in": 0},
                "double_check": [{"id": "n-1", "title": "Ticket ref", "check": ["number with 4+ digits"]}]}
        text = share_cmd.plan_text("alpha", plan)
        self.assertIn("Would share 3 note(s) from alpha: 2 gotcha, 1 rule", text)
        self.assertIn("Held back: 1 (blocked term), 0 (retracted)", text)
        self.assertIn("Double-check before saying yes:", text)
        self.assertIn("[n-1] Ticket ref: number with 4+ digits", text)
        many = dict(plan, double_check=[{"id": f"n-{i}", "title": "t", "check": ["x"]} for i in range(13)])
        self.assertIn("... and 3 more: shmem share check --project alpha", share_cmd.plan_text("alpha", many))

    def test_share_on_prints_text_by_default_and_json_on_request(self):
        for extra, expect_json in (({}, False), ({"json": True}, True)):
            args = SimpleNamespace(vault=str(self.root), action="on", project="beta", yes=False, **extra)
            buf = io.StringIO()
            with mock.patch("sys.stdin.isatty", return_value=False), contextlib.redirect_stdout(buf), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(share_cmd.run(args), 1)
            if expect_json:
                self.assertEqual(json.loads(buf.getvalue())["project"], "beta")
            else:
                self.assertIn("Would share", buf.getvalue())
                self.assertIn("Double-check before saying yes:", buf.getvalue())  # beta has a ticket number and a URL

    def test_eof_or_ctrl_c_at_the_prompt_is_a_no(self):
        args = SimpleNamespace(vault=str(self.root), action="on", project="alpha", yes=False)
        for exc in (EOFError, KeyboardInterrupt):
            err = io.StringIO()
            with mock.patch("sys.stdin.isatty", return_value=True), mock.patch("builtins.input", side_effect=exc), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                self.assertEqual(share_cmd.run(args), 1, exc)
            self.assertIn("Not confirmed.", err.getvalue())
            self.assertFalse(share.enabled(share.load(self.root), "alpha"))

    def test_opting_out_needs_no_confirmation(self):
        share.set_project(self.root, "alpha", True)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(share_cmd.run(SimpleNamespace(vault=str(self.root), action="off", project="alpha")), 0)
        self.assertFalse(share.enabled(share.load(self.root), "alpha"))

    def test_session_brief_says_what_sharing_is_doing(self):
        line = share.status_line(self.root, "alpha")
        self.assertIn("off", line)
        text = brief.session_brief(self.eng.index, "alpha", notes=[line])
        self.assertIn("Hub sharing: off", text)
        self.assertLessEqual(len(text), brief.SESSION_BUDGET)
        share.set_project(self.root, "alpha", True)
        self.assertIn("ON", share.status_line(self.root, "alpha"))

    def test_bad_settings_fall_back_to_off(self):
        config.set_vault_setting(self.root, "share", {"default": "yes please", "projects": ["x"]})
        cfg = share.load(self.root)
        self.assertFalse(cfg["default"])
        self.assertEqual(cfg["projects"], {})


if __name__ == "__main__":
    unittest.main()
