import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from . import ENGINE  # noqa: F401
from shmem import cli, tools
from shmem.api import Engine
from shmem.extractors import services, source
from shmem.vault import Note
from tests.csharp_repo import TWO_ASSEMBLIES, write_repo

NAMES = ("services", "permissions", "migrations", "validators", "setting_defs")


def snapshot(root: Path) -> dict:
    out = {}
    for dirpath, _, files in os.walk(root):
        for fn in files:
            p = Path(dirpath) / fn
            st = p.stat()
            out[p.relative_to(root).as_posix()] = (st.st_mtime_ns, st.st_size)
    return out


class SourceRefreshTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.repo = write_repo(base / "repo", TWO_ASSEMBLIES)
        git = self.repo / ".git"
        (git / "refs" / "heads").mkdir(parents=True)
        (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (git / "packed-refs").write_text("# pack-refs\n" + "a" * 40 + " refs/heads/main\n", encoding="utf-8")
        self.eng = Engine(base / "vault")
        self.eng.vault.init()
        self.eng.vault.write_json("projects/acme/_entities.json", {"project": "acme", "entities": [
            {"class_name": "Order", "namespace": "Acme.Domain", "file": "Order.cs", "has_crud_api": True, "properties": []},
            {"class_name": "Invoice", "namespace": "Billing.Domain", "properties": []}]})

    def tearDown(self):
        self.eng.close()
        self.tmp.cleanup()

    def pfile(self, name: str) -> Path:
        return self.eng.vault.root / "projects" / "acme" / f"_{name}.json"

    def test_refresh_writes_all_files(self):
        report = source.refresh(self.eng, "acme", self.repo)
        for name in NAMES:
            data = json.loads(self.pfile(name).read_text(encoding="utf-8"))
            self.assertEqual((data["project"], data["source"], data["repo_commit"]), ("acme", "extractor:source", "a" * 40))
        self.assertEqual(report["services"]["services"], 1)
        self.assertEqual(report["migrations"]["migrations"], 2)
        ents = {e["class_name"]: e for e in json.loads(self.pfile("entities").read_text(encoding="utf-8"))["entities"]}
        self.assertEqual(ents["Order"]["full_namespace"], "Acme.Domain.Orders")
        self.assertTrue(ents["Order"]["has_crud_api"])  # every other key kept
        self.assertTrue(self.eng.index.ready())
        n = self.eng.index.conn.execute("SELECT COUNT(*) FROM code_items WHERE project='acme'").fetchone()[0]
        self.assertGreater(n, 0)

    def test_refresh_idempotent(self):
        source.refresh(self.eng, "acme", self.repo)
        before = snapshot(self.eng.vault.root / "projects")
        report = source.refresh(self.eng, "acme", self.repo)
        self.assertEqual(snapshot(self.eng.vault.root / "projects"), before)
        self.assertNotIn("index", report)  # nothing changed: no rebuild

    def test_repo_untouched(self):
        before = snapshot(self.repo)
        source.refresh(self.eng, "acme", self.repo)
        self.assertEqual(snapshot(self.repo), before)

    def test_failed_extractor_keeps_old_file(self):
        source.refresh(self.eng, "acme", self.repo)
        old = self.pfile("services").read_bytes()
        with mock.patch.object(services, "extract", side_effect=RuntimeError("boom")):
            report = source.refresh(self.eng, "acme", self.repo)
        self.assertIn("skipped", report["services"])
        self.assertEqual(self.pfile("services").read_bytes(), old)

    def test_per_assembly_prefix_and_module(self):
        source.refresh(self.eng, "acme", self.repo)
        asm = {a["assembly"]: a for a in json.loads(self.pfile("services").read_text(encoding="utf-8"))["assemblies"]}
        self.assertEqual((asm["Acme.Domain"]["table_prefix"], asm["Acme.Domain"]["route_module"]), ("Acme_", "AcmeCommon"))
        self.assertEqual(asm["Billing.Domain"]["table_prefix"], "Bill_")
        self.assertEqual(asm["Acme.Application"]["route_module"], "Acme")

    def test_commented_registration_ignored(self):
        source.refresh(self.eng, "acme", self.repo)
        text = self.pfile("services").read_text(encoding="utf-8")
        self.assertNotIn("Commented", text)
        asm = {a["assembly"]: a for a in json.loads(text)["assemblies"]}
        self.assertEqual(len(asm["Acme.Application"]["registrations"]), 1)

    def test_dry_run_writes_nothing(self):
        report = source.refresh(self.eng, "acme", self.repo, dry_run=True)
        self.assertEqual(report["services"]["services"], 1)
        self.assertFalse(self.pfile("services").exists())

    def test_wrong_root_with_no_cs_files_writes_nothing(self):
        source.refresh(self.eng, "acme", self.repo)
        before = {n: self.pfile(n).read_bytes() for n in NAMES + ("entities",)}
        empty = Path(self.tmp.name) / "not-a-repo"
        empty.mkdir()
        report = source.refresh(self.eng, "acme", empty)
        self.assertIn("skipped", report)
        self.assertEqual({n: self.pfile(n).read_bytes() for n in NAMES + ("entities",)}, before)

    def test_cli_wired(self):
        args = cli.build_parser().parse_args(["source", "refresh", "--project-root", "X", "--only", "services"])
        self.assertEqual((args.project_root, args.only, args.dry_run), ("X", "services", False))
        out = Path(self.tmp.name) / "out.txt"
        with mock.patch("sys.stdout", new=open(out, "w", encoding="utf-8")) as fh:
            code = cli.main(["--vault", str(self.eng.vault.root), "source", "refresh", "--project-root", str(self.repo),
                             "--project", "acme", "--only", "services,validators"])
            fh.close()
        self.assertEqual(code, 0)
        self.assertTrue(self.pfile("services").exists())
        self.assertFalse(self.pfile("migrations").exists())

    # ---------- wrong root that still has .cs files ----------
    def facts(self) -> dict:
        return {n: self.pfile(n).read_bytes() for n in NAMES + ("entities",)}

    def test_root_with_only_a_test_project_refused(self):
        source.refresh(self.eng, "acme", self.repo)
        before = self.facts()
        tests_root = write_repo(Path(self.tmp.name) / "tests-only", {
            "Acme.Tests/Acme.Tests.csproj": "",
            "Acme.Tests/OrderTests.cs": "namespace Acme.Tests { public class OrderTests { } }"}) / "backend" / "src" / "Acme.Tests"
        report = source.refresh(self.eng, "acme", tests_root)
        self.assertIn("refused", report)
        self.assertTrue(any("share none" in r for r in report["refused"]))
        self.assertTrue(any(r.startswith("services:") for r in report["refused"]))
        self.assertNotIn("index", report)
        self.assertEqual(self.facts(), before)

    def test_root_without_assemblies_that_drops_rows_refused(self):
        source.refresh(self.eng, "acme", self.repo)
        before = self.facts()
        loose = Path(self.tmp.name) / "loose"
        loose.mkdir()
        (loose / "Scratch.cs").write_text("namespace X { public class Scratch { } }", encoding="utf-8")
        report = source.refresh(self.eng, "acme", loose)
        self.assertTrue(any(r.startswith("migrations:") for r in report["refused"]))
        self.assertEqual(self.facts(), before)
        report = source.refresh(self.eng, "acme", loose, only=["validators", "setting_defs"])
        self.assertNotIn("refused", report)  # nothing those two had is lost

    def test_force_replaces_recorded_facts(self):
        source.refresh(self.eng, "acme", self.repo)
        loose = Path(self.tmp.name) / "loose"
        loose.mkdir()
        (loose / "Scratch.cs").write_text("namespace X { public class Scratch { } }", encoding="utf-8")
        report = source.refresh(self.eng, "acme", loose, force=True)
        self.assertNotIn("refused", report)
        self.assertEqual(json.loads(self.pfile("migrations").read_text(encoding="utf-8"))["migrations"], [])

    def test_dry_run_reports_refusal(self):
        source.refresh(self.eng, "acme", self.repo)
        loose = Path(self.tmp.name) / "loose"
        loose.mkdir()
        (loose / "Scratch.cs").write_text("namespace X { public class Scratch { } }", encoding="utf-8")
        self.assertIn("refused", source.refresh(self.eng, "acme", loose, dry_run=True))

    def run_cli(self, *argv) -> tuple[int, str]:
        err = Path(self.tmp.name) / "err.txt"
        with open(err, "w", encoding="utf-8") as fe, mock.patch("sys.stderr", new=fe), \
                mock.patch("sys.stdout", new=open(os.devnull, "w", encoding="utf-8")):
            code = cli.main(["--vault", str(self.eng.vault.root), "source", "refresh", *argv])
        return code, err.read_text(encoding="utf-8")

    def test_cli_refusal_exits_non_zero(self):
        source.refresh(self.eng, "acme", self.repo)
        loose = Path(self.tmp.name) / "loose"
        loose.mkdir()
        (loose / "Scratch.cs").write_text("namespace X { public class Scratch { } }", encoding="utf-8")
        code, err = self.run_cli("--project-root", str(loose), "--project", "acme")
        self.assertEqual(code, 1)
        self.assertIn("--force", err)
        code, _ = self.run_cli("--project-root", str(loose), "--project", "acme", "--force")
        self.assertEqual(code, 0)

    # ---------- --project resolved against the vault ----------
    def test_project_name_case_resolved_to_vault_name(self):
        self.eng.write_note(Note(type="entity", title="Order", body="An order.", project="acme", source="d",
                                 status="accepted", generated=True))
        report = source.refresh(self.eng, "ACME", self.repo)
        self.assertEqual(report["project"], "acme")
        for name in NAMES:
            self.assertEqual(json.loads(self.pfile(name).read_text(encoding="utf-8"))["project"], "acme")
        self.assertEqual(sorted(p.name for p in (self.eng.vault.root / "projects").iterdir()), ["acme"])
        self.assertTrue(tools.call(self.eng, "code_search", {"query": "order", "project": "acme"}))
        rows = tools.call(self.eng, "entity_lookup", {"name": "Order", "project": "acme"})
        self.assertEqual(rows[0]["context"]["services"], ["OrderAppService"])

    def test_unknown_project_refused_with_suggestion(self):
        report = source.refresh(self.eng, "acmee", self.repo)
        self.assertTrue(report.get("unknown_project"))
        self.assertIn("acme", report["refused"][0])
        self.assertFalse((self.eng.vault.root / "projects" / "acmee").exists())
        code, err = self.run_cli("--project-root", str(self.repo), "--project", "acmee")
        self.assertEqual(code, 2)
        self.assertIn("--new", err)
        self.assertFalse((self.eng.vault.root / "projects" / "acmee").exists())

    def test_new_project_stored_as_safe_name(self):
        report = source.refresh(self.eng, "../../Fresh Co", self.repo, new=True)
        self.assertEqual(report["project"], "Fresh-Co")
        data = json.loads((self.eng.vault.root / "projects" / "Fresh-Co" / "_services.json").read_text(encoding="utf-8"))
        self.assertEqual(data["project"], "Fresh-Co")
        self.assertFalse(any(p.name == "evil" for p in Path(self.tmp.name).rglob("*")))
        self.assertEqual(source.refresh(self.eng, "fresh co", self.repo)["project"], "Fresh-Co")  # now it exists

    def test_ambiguous_project_name_refused(self):
        self.eng.write_note(Note(type="gotcha", title="G", body="b", project="Acme", source="d", status="accepted"))
        self.eng.index.rebuild()
        self.assertIn("several", source.refresh(self.eng, "ACME", self.repo)["refused"][0])
        self.assertEqual(source.refresh(self.eng, "acme", self.repo)["project"], "acme")  # exact wins


if __name__ == "__main__":
    unittest.main()
