import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem import config, settings, share, view
from shmem.api import Engine
from shmem.vault import Note


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.eng = Engine(Path(self.tmp.name) / "v")
        self.eng.vault.init()
        self.root = self.eng.vault.root
        self.n = self.eng.write_note(Note(type="gotcha", title="G", body="see host.example.com", project="alpha", source="s", status="accepted"))
        self.eng.index.rebuild()

    def tearDown(self):
        self.eng.close()
        self.tmp.cleanup()

    def test_vault_settings_are_validated_in_one_place(self):
        with self.assertRaises(settings.SettingsError):
            settings.apply(self.root, {"action": "set", "key": "retrieval_mode", "value": "magic"})
        with self.assertRaises(settings.SettingsError):
            settings.apply(self.root, {"action": "set", "key": "embed_model", "value": "bad model; rm"})
        with self.assertRaises(settings.SettingsError):
            settings.apply(self.root, {"action": "set", "key": "hub_token", "value": "x"})
        settings.apply(self.root, {"action": "set", "key": "retrieval_mode", "value": "hybrid"})
        self.assertEqual(config.vault_settings(self.root)["retrieval_mode"], "hybrid")
        self.assertIn("Search mode set to hybrid", (self.root / ".shmem" / "logs" / "settings.log").read_text(encoding="utf-8"))

    def test_turning_sharing_on_needs_the_name_typed_back_and_off_needs_nothing(self):
        for confirm in (None, "", "Alpha", "ALPHA", "alph", "alpha2"):
            change = {"action": "share_project", "project": "alpha", "on": True}
            if confirm is not None:
                change["confirm"] = confirm
            with self.assertRaises(settings.SettingsError, msg=repr(confirm)):
                settings.apply(self.root, change)
            self.assertFalse(share.enabled(share.load(self.root), "alpha"))
        settings.apply(self.root, {"action": "share_project", "project": "alpha", "on": "true", "confirm": "alpha"})  # not a boolean: off
        self.assertFalse(share.enabled(share.load(self.root), "alpha"))
        settings.apply(self.root, {"action": "share_project", "project": "alpha", "on": True, "confirm": " alpha "})  # spaces trimmed
        settings.apply(self.root, {"action": "share_project", "project": "alpha", "on": False})
        with self.assertRaises(settings.SettingsError):
            settings.apply(self.root, {"action": "share_default", "on": True, "confirm": "yes"})
        settings.apply(self.root, {"action": "share_default", "on": True, "confirm": "All Projects"})
        self.assertTrue(share.load(self.root)["default"])

    def test_terms_retract_and_requests(self):
        settings.apply(self.root, {"action": "terms", "list": "redact", "op": "add", "terms": ["Acme", " "]})
        self.assertEqual(share.load(self.root)["redact_terms"], ["Acme"])
        with self.assertRaises(settings.SettingsError):
            settings.apply(self.root, {"action": "terms", "list": "redact", "op": "add", "terms": ["a\nb"]})
        settings.apply(self.root, {"action": "terms", "list": "redact", "op": "remove", "terms": ["acme"]})  # releases nothing: no confirm
        self.assertEqual(share.load(self.root)["redact_terms"], [])
        settings.apply(self.root, {"action": "retract", "id": self.n.id})
        with self.assertRaises(settings.SettingsError):
            settings.apply(self.root, {"action": "unretract", "id": self.n.id, "confirm": "nope"})
        settings.apply(self.root, {"action": "unretract", "id": self.n.id, "confirm": self.n.id})
        self.assertEqual(share.load(self.root)["retracted"], [])
        share.apply_request(self.root, "beta", True)
        settings.apply(self.root, {"action": "dismiss_request", "project": "beta"})
        self.assertEqual(share.load(self.root)["requests"], [])
        with self.assertRaises(settings.SettingsError):
            settings.apply(self.root, {"action": "drop_tables"})

    def test_snapshot_shows_plugin_options_without_the_token(self):
        snap = settings.snapshot(self.root, settings.notes_from_index(self.root), env={"SHMEM_HUB_TOKEN": "secret-token-value"})
        self.assertNotIn("secret-token-value", json.dumps(snap))
        self.assertEqual({r["key"]: r["value"] for r in snap["plugin"]}["hub_token"], "set")
        self.assertEqual(snap["sharing"]["projects"][0]["preview"]["double_check"][0]["id"], self.n.id)


class HardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.eng = Engine(Path(self.tmp.name) / "v")
        self.eng.vault.init()
        self.root = self.eng.vault.root
        self.n = self.eng.write_note(Note(type="decision", title="Acme setup", body="for Acme", project="Alpha", source="s", status="accepted"))
        self.eng.index.rebuild()

    def tearDown(self):
        self.eng.close()
        self.tmp.cleanup()

    def test_an_unreadable_settings_file_is_never_overwritten(self):
        f = self.root / "shmem.json"
        f.write_text('{"share": {"retracted": ["x-1"], "redact_terms": ["Acme"]},}', encoding="utf-8")
        before = f.read_text(encoding="utf-8")
        for change in ({"action": "set", "key": "retrieval_mode", "value": "fts"}, {"action": "retract", "id": "x-2"},
                       {"action": "terms", "list": "redact", "op": "add", "terms": ["B"]}):
            with self.assertRaises(settings.SettingsError):
                settings.apply(self.root, change)
        self.assertEqual(f.read_text(encoding="utf-8"), before)
        f.write_text("[]", encoding="utf-8")
        with self.assertRaises(settings.SettingsError):
            settings.apply(self.root, {"action": "set", "key": "retrieval_mode", "value": "fts"})
        self.assertIn("must hold a JSON object", settings.snapshot(self.root, [])["file_error"])

    def test_concurrent_saves_lose_nothing(self):
        import threading
        config.set_vault_setting(self.root, "hub_routes", {"import": "/x"})
        ts = [threading.Thread(target=settings.apply, args=(self.root, {"action": "retract", "id": f"n-{i}"})) for i in range(30)]
        ts += [threading.Thread(target=settings.apply, args=(self.root, {"action": "terms", "list": "domain", "op": "add", "terms": [f"T{i}"]})) for i in range(30)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        cfg = share.load(self.root)
        self.assertEqual(len(cfg["retracted"]), 30)
        self.assertEqual(len(cfg["domain_block_terms"]), 30)
        self.assertEqual(config.vault_settings(self.root)["hub_routes"], {"import": "/x"})
        self.assertFalse((self.root / ".shmem" / "settings.lock").exists())

    def test_removing_a_term_that_releases_notes_needs_the_term_typed_back(self):
        settings.apply(self.root, {"action": "share_project", "project": "Alpha", "on": True, "confirm": "Alpha"})
        settings.apply(self.root, {"action": "terms", "list": "redact", "op": "add", "terms": ["Acme"]})
        with self.assertRaises(settings.ConfirmNeeded) as ctx:
            settings.apply(self.root, {"action": "terms", "list": "redact", "op": "remove", "terms": ["Acme"]})
        self.assertEqual(ctx.exception.details[0]["id"], self.n.id)
        self.assertEqual(share.load(self.root)["redact_terms"], ["Acme"])
        settings.apply(self.root, {"action": "terms", "list": "redact", "op": "remove", "terms": ["Acme"], "confirm": "acme"})
        self.assertEqual(share.load(self.root)["redact_terms"], [])

    def test_preview_matches_what_turning_on_does_whatever_the_spelling(self):
        share.set_project(self.root, "alpha", False)
        plan = share.plan(self.root, settings.notes_from_index(self.root), ["Alpha"], assume_on=True)
        self.assertEqual(plan["would_share"], {"decision": 1})
        snap = settings.snapshot(self.root, settings.notes_from_index(self.root))
        self.assertEqual([p["project"] for p in snap["sharing"]["projects"]], ["Alpha"])

    def test_values_are_type_checked(self):
        with self.assertRaises(settings.SettingsError):
            settings.apply(self.root, {"action": "set", "key": "embed_model", "value": None})
        config.set_vault_setting(self.root, "share", {"projects": {"alpha": "false"}, "retracted": [1, "x-1"], "requests": ["bad", {"project": "b"}]})
        cfg = share.load(self.root)
        self.assertFalse(share.enabled(cfg, "alpha"))
        self.assertEqual((cfg["retracted"], cfg["requests"]), (["x-1"], [{"project": "b"}]))

    def test_names_and_ids_cannot_carry_control_characters(self):
        for change in ({"action": "share_project", "project": "a\nINFO fake", "on": False}, {"action": "retract", "id": "x\r\ny"},
                       {"action": "dismiss_request", "project": "a;rm -rf"}):
            with self.assertRaises(settings.SettingsError):
                settings.apply(self.root, change)
        with self.assertRaises(ValueError):
            share.apply_request(self.root, "evil'; Remove-Item", True)
        log = (self.root / ".shmem" / "logs" / "settings.log")
        self.assertTrue(not log.exists() or "INFO fake" not in log.read_text(encoding="utf-8"))

    def test_config_set_refuses_share_and_unknown_keys(self):
        from shmem import cli
        import contextlib, io
        share.retract(self.root, self.n.id)
        for argv in (["config", "set", "share", "off"], ["config", "set", "nonsense", "1"], ["config", "set", "embed_model"],
                     ["config", "set", "hub_routes", "[1]"]):
            with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["--vault", str(self.root), *argv]), 2, argv)
        self.assertEqual(share.load(self.root)["retracted"], [self.n.id])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--vault", str(self.root), "config", "set", "hub_routes", '{"import": "/api/x"}']), 0)


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        eng = Engine(Path(self.tmp.name) / "v")
        eng.vault.init()
        eng.write_note(Note(type="gotcha", title="G", body="b", project="alpha", source="s", status="accepted"))
        eng.index.rebuild()
        self.root = eng.vault.root
        self.page = view.build(eng.vault)
        eng.close()
        self.token = "t0ken-for-tests"
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), view._handler(self.page.parent, self.root, self.token))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def call(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": f"127.0.0.1:{self.port}", **(headers or {})}
        data = json.dumps(body).encode() if body is not None else None
        if data is not None:
            h.setdefault("Content-Type", "application/json")
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = r.status, r.read().decode("utf-8")
        c.close()
        return out

    def test_page_carries_the_run_secret_and_the_api_needs_it(self):
        code, html = self.call("GET", "/index.html")
        self.assertEqual(code, 200)
        self.assertIn(f'<meta name="shmem-token" content="{self.token}">', html)
        self.assertEqual(self.call("GET", "/api/settings")[0], 403)
        code, body = self.call("GET", "/api/settings", headers={"X-Shmem-Token": self.token})
        self.assertEqual(code, 200)
        self.assertIn("sharing", json.loads(body))

    def test_vault_data_is_only_inside_the_page(self):
        code, html = self.call("GET", "/index.html")
        self.assertIn("window.VAULT_DATA", html)
        self.assertNotIn('<script src="data.js">', html)
        self.assertEqual(self.call("GET", "/data.js")[0], 404)
        cross = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "script"}
        self.assertEqual(self.call("GET", "/index.html", headers=cross)[0], 403)
        framed = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"}
        self.assertEqual(self.call("GET", "/index.html", headers=framed)[0], 403)
        link = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
        self.assertEqual(self.call("GET", "/index.html", headers=link)[0], 200)  # following a link from another app still works

    def test_every_response_refuses_framing(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/index.html", headers={"Host": f"127.0.0.1:{self.port}"})
        r = c.getresponse()
        r.read()
        self.assertEqual(r.getheader("X-Frame-Options"), "DENY")
        self.assertIn("frame-ancestors 'none'", r.getheader("Content-Security-Policy"))
        self.assertEqual(r.getheader("Cross-Origin-Resource-Policy"), "same-origin")
        c.close()

    def test_odd_tokens_get_a_clean_refusal(self):
        self.assertEqual(self.call("GET", "/api/settings", headers={"X-Shmem-Token": "\u00e9"})[0], 403)

    def test_a_widening_change_comes_back_as_a_question(self):
        h = {"X-Shmem-Token": self.token}
        self.call("POST", "/api/settings", {"action": "share_project", "project": "alpha", "on": True, "confirm": "alpha"}, h)
        self.call("POST", "/api/settings", {"action": "terms", "list": "redact", "op": "add", "terms": ["G"]}, h)
        code, body = self.call("POST", "/api/settings", {"action": "terms", "list": "redact", "op": "remove", "terms": ["G"]}, h)
        self.assertEqual(code, 409)
        self.assertEqual(json.loads(body)["confirm"]["expected"], "G")

    def test_other_hosts_and_origins_are_refused(self):
        self.assertEqual(self.call("GET", "/index.html", headers={"Host": "evil.example:80"})[0], 403)
        bad_origin = {"X-Shmem-Token": self.token, "Origin": "http://evil.example"}
        self.assertEqual(self.call("POST", "/api/settings", {"action": "set", "key": "retrieval_mode", "value": "hybrid"}, bad_origin)[0], 403)
        self.assertNotIn("retrieval_mode", config.vault_settings(self.root))

    def test_saves_go_through_the_rules(self):
        h = {"X-Shmem-Token": self.token, "Origin": f"http://127.0.0.1:{self.port}"}
        self.assertEqual(self.call("POST", "/api/settings", {"action": "set", "key": "mcp_backend", "value": "hub"}, h)[0], 200)
        self.assertEqual(config.vault_settings(self.root)["mcp_backend"], "hub")
        code, body = self.call("POST", "/api/settings", {"action": "share_project", "project": "alpha", "on": True}, h)
        self.assertEqual(code, 400)
        self.assertIn("type the project name", json.loads(body)["error"])
        self.assertEqual(self.call("POST", "/api/settings", {"x": 1}, {**h, "Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.call("POST", "/elsewhere", {"x": 1}, h)[0], 404)
        self.assertEqual(self.call("PUT", "/api/settings", {"x": 1}, h)[0], 405)

    def test_refusals_with_a_body_never_drop_the_connection(self):
        # The refusals answer before the body would be needed; an unread body made Windows reset the connection
        # (ConnectionAbortedError in the client) instead of returning the status. Repeated, because it was intermittent.
        h = {"X-Shmem-Token": self.token, "Origin": f"http://127.0.0.1:{self.port}"}
        big = {"x": "y" * 4000}
        for _ in range(40):
            self.assertEqual(self.call("POST", "/elsewhere", big, h)[0], 404)
            self.assertEqual(self.call("POST", "/api/settings", big, {"Origin": "http://evil.example"})[0], 403)
            self.assertEqual(self.call("POST", "/api/settings", big, {**h, "Content-Type": "text/plain"})[0], 415)
            self.assertEqual(self.call("PUT", "/api/settings", big, h)[0], 405)
        too_big = {"x": "y" * (view.MAX_BODY + 10)}
        self.assertEqual(self.call("POST", "/api/settings", too_big, h)[0], 413)


if __name__ == "__main__":
    unittest.main()
