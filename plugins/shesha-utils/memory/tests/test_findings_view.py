import json
import tempfile
import unittest
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem import findings, share, view
from shmem.api import Engine
from shmem.vault import Note


class FindingsAndViewerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.eng = Engine(Path(self.tmp.name) / "v")
        self.eng.vault.init()
        self.cand = self.eng.write_note(Note(type="gotcha", title="Cand", body="b", project="alpha", source="s:1", status="inbox"))
        self.eng.write_note(Note(type="session", title="Session one", body="s", project="alpha", source="s:1", status="accepted"))
        for proj, ver in (("alpha", "1.0"), ("beta", "2.0")):
            self.eng.vault.write_json(f"projects/{proj}/_modules.json", {"project": proj, "props": {}, "modules": [{"module": "Shesha", "package_id": "Shesha.Application", "version": ver}]})
        self.eng.vault.write_json("projects/alpha/_entities.json", {"project": "alpha", "entities": [{"class_name": "Account", "namespace": "A.Domain", "properties": [{"name": "Owner", "type": "Person", "kind": "entity"}]}]})
        self.eng.vault.write_json("projects/alpha/_reflists.json", {"project": "alpha", "reflists": [{"name": "RefListStatus", "listName": "Status", "items": [{"value": 1, "name": "On", "label": "On"}]}]})
        self.eng.vault.write_json("modules/Shesha/_inventory.json", {"module": "Shesha", "items": [
            {"package_id": "Shesha.Application", "package_version": "1.0", "item_type": "form", "name": "f1", "written_into": "Other", "overwrite_risk": True, "risk_note": "writes into Other"}]})
        self.eng.index.rebuild()

    def tearDown(self):
        self.eng.close()
        self.tmp.cleanup()

    def test_collect_finds_what_needs_a_person(self):
        f = findings.collect(self.eng)
        self.assertEqual([n["id"] for n in f["inbox"]], [self.cand.id])
        self.assertEqual(f["inbox"][0]["accept"], f"shmem review accept {self.cand.id}")
        self.assertEqual(f["overwrite_risks"]["total"], 1)
        self.assertEqual(f["version_drift"][0]["module"], "Shesha")
        self.assertEqual({p["project"]: p["on"] for p in f["sharing"]["projects"]}, {"alpha": False})
        self.assertEqual(f["extraction"]["last_session"]["title"], "Session one")
        self.assertIn("Inbox: 1 note(s)", findings.text(f))

    def _with_endpoints(self):
        auth = lambda state: {"state": state, "permissions": [], "unresolved": []}
        self.eng.vault.write_json("projects/alpha/_services.json", {"project": "alpha", "services": [
            {"name": "OrderAppService", "authorize": auth("none"), "endpoints": [
                {"name": "GetAsync", "authorize": auth("none")}, {"name": "RegisterAsync", "authorize": auth("anonymous")},
                {"name": "SaveAsync", "authorize": auth("authenticated")}]}]})
        self.eng.index.rebuild()

    def test_code_authorize_gaps_listed(self):
        self._with_endpoints()
        gaps = findings.collect(self.eng)["code_authorize_gaps"]
        self.assertEqual((gaps["total"], gaps["anonymous"]), (1, 1))
        self.assertEqual(gaps["rows"], [{"project": "alpha", "service": "OrderAppService", "endpoint": "GetAsync"}])
        self.assertIn("PermissionedObject", gaps["label"])
        self.assertIn("OrderAppService.GetAsync", findings.text(findings.collect(self.eng)))

    def test_pointer_unchanged(self):
        before = findings.pointer(self.eng, "alpha")
        self._with_endpoints()
        self.assertEqual(findings.pointer(self.eng, "alpha"), before)

    def test_pointer_is_empty_when_nothing_waits(self):
        self.assertIn("1 note(s) await review", findings.pointer(self.eng, "alpha"))
        self.assertEqual(findings.pointer(self.eng, "beta"), "")

    def test_viewer_carries_findings_dictionary_and_versions(self):
        share.set_project(self.eng.vault.root, "alpha", True)
        out = view.build(self.eng.vault)
        raw = out.with_name("data.js").read_text(encoding="utf-8")
        data = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
        self.assertEqual(data["dictionary"]["alpha"]["entities"][0]["class_name"], "Account")
        self.assertEqual(data["dictionary"]["alpha"]["reflists"][0]["listName"], "Status")
        self.assertIn({"project": "beta", "module": "Shesha", "version": "2.0", "package_id": "Shesha.Application"}, data["pins"])
        self.assertTrue(data["findings"]["sharing"]["projects"][0]["on"])
        self.assertIn("Findings", out.read_text(encoding="utf-8"))
        self.assertNotIn("</script", raw.replace("<\\/", ""))

    # ---------- the extraction queue: one reader ----------
    def _queue(self, sid, extracted=None, **item):
        state = self.eng.vault.shmem_dir / "state"
        (state / "queue").mkdir(parents=True, exist_ok=True)
        (state / "queue" / f"{sid}.json").write_text(json.dumps({"session_id": sid, **item}), encoding="utf-8")
        if extracted:
            (state / "extracted").mkdir(parents=True, exist_ok=True)
            (state / "extracted" / sid).write_text(extracted, encoding="utf-8")

    def test_extracted_session_is_not_counted_as_queued(self):
        self._queue("aaaaaaaa-1", extracted="too short", project="alpha", queued=1)
        self._queue("bbbbbbbb-2", project="alpha", queued=1765000000)
        ex = findings.collect(self.eng)["extraction"]
        self.assertEqual(ex["queued"], 1)
        self.assertEqual([(s["sid"], s["project"]) for s in ex["sessions"]], [("bbbbbbbb", "alpha")])
        self.assertTrue(ex["sessions"][0]["queued_at"])
        self.assertIn("1 session(s) queued", findings.pointer(self.eng, "alpha"))

    def test_queued_sessions_never_leaks_paths(self):
        from shmem import session_extract
        self._queue("cccc", transcript_path="C:/secret/transcript.jsonl", cwd="C:/secret/repo", project="alpha", queued=1)
        got = session_extract.queued_sessions(self.eng.vault.root)
        self.assertEqual(set(got[0]), {"sid", "project", "queued_at"})
        out = view.build(self.eng.vault)
        raw = out.with_name("data.js").read_text(encoding="utf-8")
        self.assertNotIn("transcript_path", raw)
        self.assertNotIn("C:/secret", raw)

    def test_queue_reader_fails_open(self):
        from shmem import session_extract
        q = self.eng.vault.shmem_dir / "state" / "queue"
        q.mkdir(parents=True, exist_ok=True)
        (q / "broken.json").write_text("{not json", encoding="utf-8")
        (q / "list.json").write_text("[1]", encoding="utf-8")
        self.assertEqual(sorted(x["sid"] for x in session_extract.queued_sessions(self.eng.vault.root)), ["broken", "list"])

    def test_already_extracted_clears_stale_queue(self):
        from shmem import session_extract
        self._queue("dddd", extracted="too short", project="alpha", transcript_path="x", queued=1)
        res = session_extract.extract_session(self.eng, "dddd", "x", "alpha")
        self.assertEqual(res, {"skipped": "already extracted"})
        self.assertFalse((self.eng.vault.shmem_dir / "state" / "queue" / "dddd.json").exists())

    # ---------- code facts in the viewer ----------
    def _payload(self):
        out = view.build(self.eng.vault)
        raw = out.with_name("data.js").read_text(encoding="utf-8")
        return raw, json.loads(raw[len("window.VAULT_DATA = "):-2])

    def test_view_embeds_services_and_migrations(self):
        auth = {"state": "permission", "permissions": ["app:Orders"], "unresolved": []}
        self.eng.vault.write_json("projects/alpha/_services.json", {"project": "alpha", "services": [
            {"name": "AccountAppService", "summary": "Accounts.", "entities": ["Account"], "authorize": auth, "endpoints": [
                {"name": "GetAsync", "http": "GET", "route": "/api/services/app/Account/Get", "route_source": "convention",
                 "params": ["Guid id"], "authorize": auth, "summary": "Gets one."}]}]})
        self.eng.vault.write_json("projects/alpha/_migrations.json", {"project": "alpha", "migrations": [
            {"class": "M1", "number": "20250101000000", "summary": "first", "work_items": ["123"], "ops": {"create_table": ["Accounts"]}},
            {"class": "M2", "number": "20260101000000", "summary": "second", "work_items": [], "ops": {"alter_table": ["Accounts"]}}],
            "tables": [{"table": "Accounts", "entity": "Account", "entity_match": "name"}]})
        self.eng.vault.write_json("projects/alpha/_permissions.json", {"project": "alpha", "permissions": [
            {"name": "app:Orders", "description": "Orders.", "sources": [{"kind": "constant"}]}], "roles": []})
        self.eng.index.rebuild()
        _, d = self._payload()
        c = d["code"]["alpha"]
        self.assertEqual(c["services"][0]["endpoints"][0]["route"], "/api/services/app/Account/Get")
        self.assertEqual(c["services"][0]["endpoints"][0]["perms"], ["app:Orders"])
        self.assertEqual([m["name"] for m in c["migrations"]], ["M2", "M1"])  # newest first
        self.assertEqual(c["permissions"][0]["required_by"], ["AccountAppService.GetAsync"])
        e = c["entities"]["Account"]
        self.assertEqual((e["services"], e["endpoint_count"], e["migrations"]["count"]), (["AccountAppService"], 1, 2))
        self.assertEqual((e["migrations"]["first"], e["migrations"]["last"]), ("M1", "M2"))

    def test_tabs_hidden_when_empty(self):
        _, d = self._payload()
        self.assertNotIn("alpha", d["code"])  # no source facts: the page shows no API, Permissions or Migrations tab
        self.assertNotIn("beta", d["code"])

    def test_code_text_escaped(self):
        self.eng.vault.write_json("projects/alpha/_services.json", {"project": "alpha", "services": [
            {"name": "XAppService", "summary": "/// <script>alert(1)</script>", "endpoints": []}]})
        self.eng.index.rebuild()
        raw, d = self._payload()
        self.assertNotIn("</script", raw)
        self.assertIn("<script>", d["code"]["alpha"]["services"][0]["summary"])  # data stays data; the page escapes it

    def test_data_js_size_bound(self):
        long = "x" * 2000
        eps = [{"name": f"Op{i}", "http": "POST", "route": f"/api/services/app/S/Op{i}", "params": ["Guid id", "string name"],
                "summary": long, "authorize": {"state": "authenticated"}} for i in range(300)]
        self.eng.vault.write_json("projects/alpha/_services.json", {"project": "alpha", "services": [
            {"name": f"S{i}AppService", "summary": long, "endpoints": eps[i * 30:(i + 1) * 30]} for i in range(10)]})
        self.eng.vault.write_json("projects/alpha/_migrations.json", {"project": "alpha", "migrations": [
            {"class": f"M{i}", "number": str(20250101000000 + i), "summary": long, "work_items": ["1"], "ops": {"sql": 1}}
            for i in range(500)], "tables": []})
        self.eng.index.rebuild()
        raw, d = self._payload()
        self.assertEqual(len(d["code"]["alpha"]["migrations"]), 500)
        self.assertLess(len(raw.encode("utf-8")), 3 * 1024 * 1024)
        self.assertLessEqual(max(len(m["summary"]) for m in d["code"]["alpha"]["migrations"]), view.SUMMARY_CHARS)

    # ---------- `findings --check` (item 13) ----------
    def _check(self, as_json=False):
        import contextlib
        import io
        from types import SimpleNamespace
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = findings.run(SimpleNamespace(vault=str(self.eng.vault.root), json=as_json, check=True, limit=8))
        return code, out.getvalue()

    def test_check_exits_1_while_something_needs_you(self):
        code, out = self._check()
        self.assertEqual(code, 1)
        self.assertEqual(out.strip(), "Needs you: 1 inbox")
        code, out = self._check(as_json=True)
        self.assertEqual((code, json.loads(out)), (1, {"needs_attention": ["1 inbox"]}))

    def test_check_counts_queued_sessions_and_hub_requests_not_risks(self):
        queue = self.eng.vault.shmem_dir / "state" / "queue"
        queue.mkdir(parents=True, exist_ok=True)
        (queue / "s1.json").write_text("{}", encoding="utf-8")
        share.apply_request(self.eng.vault.root, "alpha", True)
        data = findings.collect(self.eng)
        self.assertEqual(data["overwrite_risks"]["total"], 1)  # present, but information only
        self.assertEqual(findings.needs_attention(data), ["1 inbox", "1 queued", "1 Hub opt-in request(s)"])

    def test_check_exits_0_when_nothing_needs_you(self):
        from shmem import review
        before = findings.pointer(self.eng, "alpha")
        review.accept(self.eng, self.cand.id)
        code, out = self._check()
        self.assertEqual((code, out.strip()), (0, "Nothing needs you."))
        self.assertEqual(findings.pointer(self.eng, "alpha"), "")
        self.assertEqual(before, "Findings: 1 note(s) await review. `shmem findings`, or the viewer's Findings page.")


if __name__ == "__main__":
    unittest.main()


class StatusTests(unittest.TestCase):
    def test_status_reports_the_vault_without_writing(self):
        import io, contextlib, re
        from types import SimpleNamespace
        from shmem import status
        with tempfile.TemporaryDirectory() as tmp:
            eng = Engine(Path(tmp) / "v")
            eng.vault.init()
            eng.write_note(Note(type="gotcha", title="G", body="b", project="alpha", source="s", status="inbox"))
            eng.vault.write_json("projects/alpha/_reflists.json", {"project": "alpha", "reflists": [{"name": "R", "items": []}]})
            eng.index.rebuild()
            eng.close()
            before = sorted(p.as_posix() for p in Path(tmp).rglob("*"))
            info = status.collect(str(Path(tmp) / "v"))
            self.assertEqual(info["projects"], "1")
            self.assertEqual(info["ref lists"], "1")
            self.assertIn("1 inbox", info["notes"])
            self.assertIn("off by default", info["sharing"])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                status.run(SimpleNamespace(vault=str(Path(tmp) / "v"), json=False, no_color=True))
            self.assertNotIn("\033[", out.getvalue())
            self.assertIn("shmem vault", out.getvalue())
            self.assertEqual(before, sorted(p.as_posix() for p in Path(tmp).rglob("*")))
