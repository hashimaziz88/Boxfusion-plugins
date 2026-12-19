"""A data file with valid JSON of the wrong shape (hand-edited, a sync conflict) must cost only its own rows: the
rebuild still indexes every note, reaches the current schema version, and keeps every other project's facts."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from . import ENGINE  # noqa: F401
from shmem import cli
from shmem import index as index_mod
from shmem.api import Engine
from shmem.vault import Note
from tests.test_code_links import MIGRATIONS, PERMISSIONS, SERVICES, SETTINGS, VALIDATORS

GOOD = {"services": SERVICES, "permissions": PERMISSIONS, "migrations": MIGRATIONS, "validators": VALIDATORS,
        "setting_defs": SETTINGS}

# (file under the vault, its content): every case is valid JSON of the wrong shape
BAD_FILES = {
    "services row null": ("projects/bad/_services.json", {"project": "bad", "services": [None]}),
    "services top-level array": ("projects/bad/_services.json", [{"name": "S"}]),
    "permissions top-level array": ("projects/bad/_permissions.json", [1, 2]),
    "migrations top-level array": ("projects/bad/_migrations.json", ["x"]),
    "validators top-level array": ("projects/bad/_validators.json", [None]),
    "setting_defs top-level array": ("projects/bad/_setting_defs.json", [{}]),
    "entities row null": ("projects/bad/_entities.json", {"project": "bad", "entities": [None]}),
    "entities top-level array": ("projects/bad/_entities.json", [{"class_name": "X"}]),
    "migrations non-string table": ("projects/bad/_migrations.json",
                                    {"project": "bad", "tables": [{"table": 123}, {"table": {"x": 1}}],
                                     "migrations": [{"class": "M1", "ops": {"create_table": [123, None]}}]}),
    "migrations ops not a dict": ("projects/bad/_migrations.json",
                                  {"project": "bad", "migrations": [{"class": "M1", "ops": ["Shop_Orders"]}]}),
    "endpoint authorize is a string": ("projects/bad/_services.json",
                                       {"project": "bad", "services": [{"name": "S", "endpoints": [
                                           {"name": "E", "authorize": "pages:x"}, None, "E2"]}]}),
    "service fields of the wrong type": ("projects/bad/_services.json",
                                         {"project": "bad", "services": [{"name": {"n": 1}, "entities": "Order",
                                                                          "endpoints": {"name": "E"}}]}),
    "permissions non-string name and sources": ("projects/bad/_permissions.json",
                                                {"project": "bad", "permissions": [{"name": 5}, {"name": "p", "sources": "x"}],
                                                 "roles": [{"name": None}, {"name": "r", "sources": None}]}),
    "setting editor_form not a string": ("projects/bad/_setting_defs.json",
                                         {"project": "bad", "setting_defs": [{"name": "S", "editor_form": 7,
                                                                              "display_name": ["x"]}]}),
    "project field not a string": ("projects/bad/_services.json", {"project": ["bad"], "services": [{"name": "S"}]}),
    "modules top-level array": ("projects/bad/_modules.json", [{"module": "M"}]),
    "modules rows of the wrong shape": ("projects/bad/_modules.json",
                                        {"project": "bad", "modules": [None, {"module": {"a": 1}, "version": 2}],
                                         "code_modules": [None, {"module_name": 3}]}),
    "inventory top-level array": ("modules/Bad/_inventory.json", [{"name": "f"}]),
    "inventory fields of the wrong type": ("modules/Bad/_inventory.json",
                                           {"module": "Bad", "items": [None, {"name": 5, "item_type": "form",
                                                                              "risk": [1, None, "r"], "label": {}}]}),
}


class IndexShapeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.eng = Engine(Path(self.tmp.name) / "v")
        self.eng.vault.init()
        for i in range(3):
            self.eng.write_note(Note(type="gotcha", title=f"Note {i}", body=f"alpha {i}", project="shop",
                                     source="t", status="accepted"))
        for name, data in GOOD.items():
            self.eng.vault.write_json(f"projects/shop/_{name}.json", data)
        self.healthy = self.rebuild()

    def tearDown(self):
        self.eng.close()
        self.tmp.cleanup()

    def rebuild(self) -> dict:
        stats = self.eng.index.rebuild()
        c = self.eng.index.conn
        return {"notes": stats["notes"], "indexed": c.execute("SELECT COUNT(*) FROM notes").fetchone()[0],
                "version": c.execute("PRAGMA user_version").fetchone()[0],
                "shop": c.execute("SELECT COUNT(*) FROM code_items WHERE project='shop'").fetchone()[0]}

    def write_raw(self, rel: str, data) -> None:
        p = self.eng.vault.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data), encoding="utf-8")

    def test_healthy_baseline(self):
        self.assertEqual((self.healthy["indexed"], self.healthy["version"]), (3, index_mod.SCHEMA_VERSION))
        self.assertGreater(self.healthy["shop"], 0)

    def test_each_wrong_shape_keeps_notes_and_other_projects(self):
        for case, (rel, data) in BAD_FILES.items():
            with self.subTest(case):
                self.write_raw(rel, data)
                try:
                    got = self.rebuild()
                    self.assertEqual(got, self.healthy)
                    self.assertTrue(self.eng.index.ready())
                finally:
                    (self.eng.vault.root / rel).unlink()

    def test_cli_index_and_search_survive_a_bad_file(self):
        self.write_raw("projects/x/_services.json", {"project": "x", "services": [None]})
        self.eng.close()
        out = Path(self.tmp.name) / "out.txt"
        with open(out, "w", encoding="utf-8") as fh, mock.patch("sys.stdout", new=fh):
            code = cli.main(["--vault", str(self.eng.vault.root), "index"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["notes"], 3)
        (self.eng.vault.root / ".shmem" / "index.db").unlink()  # the lazy rebuild a search or a hook triggers
        with Engine(self.eng.vault.root) as eng:
            eng.ensure_index()
            from shmem.search import search
            self.assertEqual(len(search(eng.index, "alpha", project="shop")), 3)

    def test_failure_mid_project_rolls_back_only_that_project(self):
        self.write_raw("projects/other/_services.json", SERVICES | {"project": "other"})
        real = index_mod.Index._load_permissions

        def boom(self, project, *a):
            if project == "other":
                raise RuntimeError("bad permissions file")
            return real(self, project, *a)

        with mock.patch.object(index_mod.Index, "_load_permissions", boom):
            got = self.rebuild()
        self.assertEqual(got, self.healthy)
        c = self.eng.index.conn
        self.assertEqual(c.execute("SELECT COUNT(*) FROM code_items WHERE project='other'").fetchone()[0], 0)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM code_links WHERE project='other'").fetchone()[0], 0)
        logged = (self.eng.vault.root / ".shmem" / "logs" / "index.log").read_text(encoding="utf-8")
        self.assertIn("projects/other", logged)
        self.assertIn("bad permissions file", logged)

    def test_string_entities_do_not_become_one_link_per_character(self):
        self.write_raw("projects/x/_services.json", {"project": "x", "services": [{"name": "S", "entities": "Order"}]})
        self.rebuild()
        links = self.eng.index.conn.execute("SELECT COUNT(*) FROM code_links WHERE project='x'").fetchone()[0]
        self.assertEqual(links, 0)


if __name__ == "__main__":
    unittest.main()
