import io
import os
import json
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem.api import Engine
from shmem.extractors import modules, packages

# Optional real-data check: point these at a Shesha repo checkout and its module inventory JSON to run it.
LAKESIDE = Path(os.environ.get("SHMEM_TEST_REPO", "/nonexistent/shesha-repo"))
SEED = Path(os.environ.get("SHMEM_TEST_INVENTORY", "/nonexistent/module-config-items.json"))


def shaconfig(items):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for path, body in items:
            z.writestr(path, json.dumps(body))
    return buf.getvalue()


def fake_dll(path: Path, archives):
    blob = b"MZ" + b"\x00" * 40
    for a in archives:
        blob += struct.pack("<I", len(a)) + a + b"\x00\x00"
    path.write_bytes(blob)


class ModuleNamingTests(unittest.TestCase):
    def test_module_of_package(self):
        f = modules.module_of_package
        self.assertEqual(f("Boxfusion.ServiceManagement.Application"), "Boxfusion.ServiceManagement")
        self.assertEqual(f("Shesha.Application"), "Shesha")
        self.assertEqual(f("Shesha.Enterprise.Domain.Service"), "Shesha.Enterprise")
        self.assertEqual(f("Shesha.Workflow"), "Shesha.Workflow")

    def test_props_resolution_and_brackets(self):
        props = {"A": "[0.46.4]", "B": "$(A)"}
        self.assertEqual(modules.resolve("$(B)", props), "0.46.4")
        self.assertEqual(modules.resolve("8.0.1", props), "8.0.1")


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_scan_reads_items_normalises_separators_and_skips_office_files(self):
        a1 = shaconfig([("Mod\\form\\a.json", {"ItemType": "form", "ModuleName": "Mod", "Name": "a", "Label": "A", "ModelType": "M.A"}),
                        ("Mod/reference-list/r.json", {"itemType": "reference-list", "moduleName": "Mod", "name": "r"})])
        a2 = shaconfig([("Mod/form/a.json", {"ItemType": "form", "ModuleName": "Mod", "Name": "a"})])
        office = shaconfig([("xl/workbook.xml", {}), ("[Content_Types].xml", {})])
        dll = self.dir / "Pkg.dll"
        fake_dll(dll, [a1, office, a2])
        scan = packages.scan_dll(dll)
        self.assertEqual((scan["archives"], scan["ignored_office_documents"]), (2, 1))
        items = packages.aggregate({"package_id": "Boxfusion.Thing.Application", "version": "1.0.0", "kind": "package"}, scan)
        forms = [i for i in items if i["item_type"] == "form"]
        self.assertEqual((len(forms), forms[0]["entries"]), (1, 2))  # unique vs total entries
        self.assertEqual(forms[0]["label"], "A")

    def test_overwrite_risks(self):
        s1 = {"entries": [{"path": "p", "item_type": "form", "module": "Other", "name": "x", "label": "", "model_type": ""},
                          {"path": "p", "item_type": "form", "module": "Boxfusion.Thing", "name": "shared", "label": "", "model_type": ""}]}
        s2 = {"entries": [{"path": "p", "item_type": "form", "module": "Boxfusion.Thing", "name": "shared", "label": "", "model_type": ""}]}
        items = packages.aggregate({"package_id": "Boxfusion.Thing.Application", "version": "1", "kind": "package"}, s1)
        items += packages.aggregate({"package_id": "Boxfusion.Other.Application", "version": "1", "kind": "package"}, s2)
        packages.mark_shared(items)
        risk = {(i["package_id"], i["name"]): i["risk"] for i in items}
        self.assertTrue(any("writes into Other" in r for r in risk[("Boxfusion.Thing.Application", "x")]))
        self.assertTrue(any("also shipped by Boxfusion.Other.Application" in r for r in risk[("Boxfusion.Thing.Application", "shared")]))

    def test_refresh_writes_inventory_notes_and_links(self):
        repo = self.dir / "demo"
        (repo / "backend").mkdir(parents=True)
        (repo / "backend" / "Directory.Build.props").write_text("<Project><PropertyGroup><V>2.5.0-beta1</V></PropertyGroup></Project>")
        (repo / "backend" / "A.csproj").write_text('<Project><ItemGroup><PackageReference Include="Boxfusion.Thing.Application" Version="$(V)" /></ItemGroup></Project>')
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        fake_dll(bin_dir / "Boxfusion.Thing.Application.dll", [shaconfig([
            ("Boxfusion.Thing/form/a.json", {"ItemType": "form", "ModuleName": "Boxfusion.Thing", "Name": "a"})])])
        (bin_dir / "Host.deps.json").write_text(json.dumps({
            "targets": {"x": {"Boxfusion.Thing.Application/2.5.0-beta1": {"runtime": {"lib/net10.0/Boxfusion.Thing.Application.dll": {}}}}},
            "libraries": {"Boxfusion.Thing.Application/2.5.0-beta1": {"type": "package"}}}))
        with Engine(self.dir / "v") as eng:
            eng.vault.init()
            res = packages.refresh(eng, "demo", repo, bin_dir)
            self.assertEqual(res["totals"]["Boxfusion.Thing.Application"]["form"], {"entries": 1, "unique": 1})
            body = next(n for n in eng.vault.iter_notes() if n.type == "config-item").body
            self.assertIn("[[demo]]", body)  # linked to the project that pins that version
            eng.index.rebuild()
            from shmem import graph
            ctx = graph.module_context(eng.index, "Thing")
            self.assertEqual(ctx["used_by"][0]["version"], "2.5.0-beta1")
            again = packages.refresh(eng, "demo", repo, bin_dir)
            self.assertEqual(again["totals"], res["totals"])
            # the bin folder here is outside the repo: no absolute local path reaches the vault
            mods = (eng.vault.root / "projects" / "demo" / "_modules.json").read_text(encoding="utf-8")
            self.assertNotIn(self.dir.as_posix(), mods)
            self.assertIn('"bin:(outside the repo)"', mods)

    def test_bin_label_is_relative_to_the_repo(self):
        repo = self.dir / "r"
        (repo / "backend" / "bin").mkdir(parents=True)
        self.assertEqual(packages._bin_label(repo / "backend" / "bin", repo), "bin:backend/bin")


class InventoryMergeTests(unittest.TestCase):
    def test_a_second_project_with_another_version_keeps_the_first_versions_items(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            eng = Engine(d / "v")
            eng.vault.init()
            for project, version in (("p1", "8.0.1"), ("p2", "7.0.0")):
                repo = d / project
                (repo / "backend").mkdir(parents=True)
                (repo / "backend" / "A.csproj").write_text(
                    f'<Project><ItemGroup><PackageReference Include="Boxfusion.Thing.Application" Version="{version}" /></ItemGroup></Project>')
                b = d / f"bin-{project}"
                b.mkdir()
                fake_dll(b / "Boxfusion.Thing.Application.dll", [shaconfig([
                    ("Boxfusion.Thing/form/f.json", {"ItemType": "form", "ModuleName": "Boxfusion.Thing", "Name": f"form-{project}"})])])
                (b / "Host.deps.json").write_text(json.dumps({
                    "targets": {"x": {f"Boxfusion.Thing.Application/{version}": {"runtime": {"lib/net10.0/Boxfusion.Thing.Application.dll": {}}}}},
                    "libraries": {f"Boxfusion.Thing.Application/{version}": {"type": "package"}}}))
                packages.refresh(eng, project, repo, b)
            inv = json.loads((d / "v/modules/Boxfusion.Thing/_inventory.json").read_text(encoding="utf-8"))
            self.assertEqual({(i["package_version"], i["name"]) for i in inv["items"]}, {("8.0.1", "form-p1"), ("7.0.0", "form-p2")})
            eng.close()


@unittest.skipUnless(LAKESIDE.exists() and SEED.exists(), "set SHMEM_TEST_REPO and SHMEM_TEST_INVENTORY to run")
class SeedCountTests(unittest.TestCase):
    def test_seed_counts_are_pinned_from_the_seed_file(self):
        seed = json.loads(SEED.read_text(encoding="utf-8"))
        pkgs = seed["Boxfusion.ServiceManagement.Application.dll"]
        form = sum(1 for p in pkgs for i in p["items"] if i.get("itemType") == "form")
        ref = sum(1 for p in pkgs for i in p["items"] if i.get("itemType") == "reference-list")
        self.assertEqual((form, ref), (222, 37))

    def test_scan_of_the_real_dll_reproduces_the_seed(self):
        bin_dir = packages.find_bin(LAKESIDE)
        self.assertIsNotNone(bin_dir)
        self.assertNotIn("worktrees", bin_dir.as_posix())
        dll = bin_dir / "Boxfusion.ServiceManagement.Application.dll"
        scan = packages.scan_dll(dll)
        form = sum(1 for e in scan["entries"] if e["item_type"] == "form")
        ref = sum(1 for e in scan["entries"] if e["item_type"] == "reference-list")
        self.assertEqual((form, ref), (222, 37))


if __name__ == "__main__":
    unittest.main()
