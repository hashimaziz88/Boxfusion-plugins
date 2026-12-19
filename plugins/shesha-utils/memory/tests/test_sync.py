import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem import config, share, sync
from shmem.api import Engine
from shmem.vault import Note
from types import SimpleNamespace


class MockHub(BaseHTTPRequestHandler):
    state = {"notes": {}, "pending": [], "acked": []}

    def log_message(self, *a):
        pass

    def _send(self, obj):
        body = json.dumps({"result": obj, "success": True}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or "{}")
        assert self.headers.get("Authorization") == "Bearer tok"
        if self.path.endswith("/Import"):
            created = updated = unchanged = 0
            for note in body.get("notes", []):
                old = self.state["notes"].get(note["vaultId"])
                if old is None:
                    created += 1
                elif old != note["contentHash"]:
                    updated += 1
                else:
                    unchanged += 1
                self.state["notes"][note["vaultId"]] = note["contentHash"]
            other = sum(len(v) for k, v in body.items() if k != "notes")
            self._send({"created": created, "updated": updated, "unchanged": unchanged + other, "errors": 0})
        else:
            self.state["acked"].extend(body["ids"])
            self._send({})

    def do_GET(self):
        self._send(self.state["pending"])


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.eng = Engine(Path(self.tmp.name) / "v")
        self.eng.vault.init()
        self.cand = self.eng.write_note(Note(type="rule", title="Cand", body="b", project="lakesidecrm", source="s:1", status="inbox"))
        self.eng.write_note(Note(type="decision", title="Dec", body="d", project="lakesidecrm", source="WI 1", status="accepted"))
        self.eng.vault.write_json("projects/lakesidecrm/_modules.json", {"project": "lakesidecrm", "props": {"SheshaVersion": "[0.46.4]"},
                                                                          "modules": [{"module": "Boxfusion.ServiceManagement", "package_id": "Boxfusion.ServiceManagement.Application", "version": "2.5.0-beta1"}]})
        self.eng.vault.write_json("modules/Boxfusion.ServiceManagement/_inventory.json", {"module": "Boxfusion.ServiceManagement", "items": [
            {"package_id": "Boxfusion.ServiceManagement.Application", "package_version": "2.5.0-beta1", "item_type": "form", "name": "f1", "written_into": "StarterTemplate", "overwrite_risk": True}]})
        self.eng.index.rebuild()
        share.set_project(self.eng.vault.root, "lakesidecrm", True)  # sharing is off until the owner opts in
        MockHub.state = {"notes": {}, "pending": [], "acked": []}
        self.srv = HTTPServer(("127.0.0.1", 0), MockHub)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.eng.close()
        self.tmp.cleanup()

    def args(self, **kw):
        base = dict(vault=str(self.eng.vault.root), hub_url=self.url, dry_run=False, project=None, user=None)
        base.update(kw)
        return SimpleNamespace(**base)

    def run_with_token(self, fn, args):
        import os
        os.environ["SHMEM_HUB_TOKEN"] = "tok"
        try:
            return fn(args)
        finally:
            os.environ.pop("SHMEM_HUB_TOKEN", None)

    def test_payload_shape_and_never_carries_passwords(self):
        p = sync.build_payload(self.eng)
        self.assertEqual(p["projects"][0]["sheshaVersion"], "0.46.4")
        self.assertEqual(p["configItems"][0]["itemType"], "Form")
        self.assertTrue(p["configItems"][0]["isOverwriteRisk"])
        self.assertEqual({n["status"] for n in p["notes"]}, {"Inbox", "Accepted"})
        self.assertNotIn("password", json.dumps(p).lower())

    def test_reference_lists_and_jobs_travel_with_a_stable_hash(self):
        self.eng.vault.write_json("projects/lakesidecrm/_reflists.json", {"project": "lakesidecrm", "reflists": [
            {"name": "RefListStatus", "listName": "Status", "file": "RefListStatus.cs", "items": [{"value": 1, "name": "Active", "label": "Active", "doc": ""}]}]})
        self.eng.vault.write_json("projects/lakesidecrm/_jobs.json", {"project": "lakesidecrm", "jobs": [
            {"name": "Nightly", "kind": "scheduled", "schedule": "daily", "cron": "0 0 * * *", "summary": "s", "file": "J.cs", "entities": ["LBAccount"], "runs": []}]})
        p1, p2 = sync.build_payload(self.eng), sync.build_payload(self.eng)
        r, j = p1["referenceLists"][0], p1["jobs"][0]
        self.assertEqual((r["project"], r["listName"], r["items"][0]["value"]), ("lakesidecrm", "Status", 1))
        self.assertEqual((j["name"], j["entities"]), ("Nightly", ["LBAccount"]))
        self.assertEqual(r["contentHash"], p2["referenceLists"][0]["contentHash"])
        self.assertNotIn("runs", j)
        chunks = [c for c in sync.split(p1) if "referenceLists" in c]
        self.assertEqual(len(chunks), 1)

    def test_entity_payload_has_crud_false_only_for_disabled(self):
        from shmem import migrate
        rows = [migrate.entity_row({"name": "Locked", "flags": ["no generic CRUD endpoints"], "kind": "entity",
                                    "summary": "s", "file": "Locked.cs"}),
                migrate.entity_row({"name": "Open", "flags": ["no [Entity] attribute"]}),
                migrate.entity_row({"name": "Plain"})]
        self.eng.vault.write_json("projects/lakesidecrm/_entities.json", {"project": "lakesidecrm", "entities": rows})
        ents = {e["className"]: e for e in sync.build_payload(self.eng)["entities"]}
        self.assertEqual({k: v["hasCrudApi"] for k, v in ents.items()}, {"Locked": False, "Open": True, "Plain": True})
        self.assertEqual((ents["Locked"]["kind"], ents["Locked"]["summary"], ents["Locked"]["file"]), ("entity", "s", "Locked.cs"))

    def test_second_push_changes_nothing(self):
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(self.run_with_token(sync.push, self.args()), 0)
            first = json.loads(buf.getvalue().splitlines()[-1])
            self.assertEqual(first["created"], 2)
            buf.truncate(0); buf.seek(0)
            self.assertEqual(self.run_with_token(sync.push, self.args()), 0)
        second = json.loads(buf.getvalue().splitlines()[-1])
        self.assertEqual((second["created"], second["updated"], second["changed"]), (0, 0, 0))

    def test_pull_applies_accept_and_acknowledges(self):
        MockHub.state["pending"] = [{"id": "c1", "noteVaultId": self.cand.id, "action": "Accept", "payloadJson": "{}"}]
        self.assertEqual(self.run_with_token(sync.pull, self.args()), 0)
        n = self.eng.vault.get(self.cand.id)
        self.assertEqual(n.status, "accepted")
        self.assertIn("projects/lakesidecrm/rules/", n.path.as_posix())
        self.assertEqual(MockHub.state["acked"], ["c1"])

    def test_pull_failure_is_reported_and_not_acknowledged(self):
        MockHub.state["pending"] = [{"id": "c9", "noteVaultId": "does-not-exist", "action": "Accept", "payloadJson": "{}"}]
        self.assertEqual(self.run_with_token(sync.pull, self.args()), 1)
        self.assertEqual(MockHub.state["acked"], [])

    def test_dry_run_sends_nothing(self):
        out = Path(self.tmp.name) / "payload.json"
        self.assertEqual(sync.push(self.args(dry_run=True, out=str(out))), 0)
        self.assertEqual(MockHub.state["notes"], {})
        self.assertTrue(out.exists())


if __name__ == "__main__":
    unittest.main()
