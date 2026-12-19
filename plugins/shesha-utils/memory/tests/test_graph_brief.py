import tempfile
import unittest
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem import brief, graph
from shmem.api import Engine
from shmem.vault import Note


def build(engine: Engine):
    v = engine.vault
    v.init()
    v.write_json("projects/lakesidecrm/_modules.json", {"project": "lakesidecrm", "modules": [
        {"module": "Boxfusion.ServiceManagement", "package_id": "Boxfusion.ServiceManagement.Application",
         "version": "2.5.0-beta1", "source": "PackageReference"}]})
    items = [{"package_id": "Boxfusion.ServiceManagement.Application", "package_version": "2.5.0-beta1",
              "item_type": "form", "name": f"form-{i}", "label": "", "model_type": "", "written_into":
              "Boxfusion.ServiceManagement", "overwrite_risk": False, "path": ""} for i in range(5)]
    items += [{"package_id": "Boxfusion.ServiceManagement.Application", "package_version": "2.5.0-beta1",
               "item_type": "reference-list", "name": "rl-1", "written_into": "StarterTemplate",
               "overwrite_risk": True}]
    v.write_json("modules/Boxfusion.ServiceManagement/_inventory.json",
                 {"module": "Boxfusion.ServiceManagement", "items": items})
    engine.write_note(Note(type="gotcha", title="Imports overwrite forms", body="Re-importing wipes edits.",
                           modules=["Boxfusion.ServiceManagement"], source="WI 9", status="accepted"))
    engine.write_note(Note(type="session", title="Session 2026-12-14", body="Fixed the loan form validation.",
                           project="lakesidecrm", source="session:abc", status="accepted", generated=True))
    engine.write_note(Note(type="decision", title="Pick PostgreSQL later", body="Undecided.", project="lakesidecrm",
                           source="WI 10", status="accepted", extra={"state": "open"}))
    engine.write_note(Note(type="gotcha", title="Unreviewed claim about forms", body="forms forms",
                           modules=["Boxfusion.ServiceManagement"], status="inbox"))
    engine.index.rebuild()


class GraphBriefTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = Engine(Path(self.tmp.name) / "v")
        build(self.engine)

    def tearDown(self):
        self.engine.close()
        self.tmp.cleanup()

    def test_module_context_resolves_fuzzy_name_and_lists_land_bank(self):
        ctx = graph.module_context(self.engine.index, "Service Management")
        self.assertEqual(ctx["module"], "Boxfusion.ServiceManagement")
        self.assertEqual(ctx["used_by"][0]["project"], "lakesidecrm")
        self.assertEqual(ctx["used_by"][0]["version"], "2.5.0-beta1")
        self.assertEqual(ctx["counts"]["unique"]["form"], 5)
        self.assertEqual(ctx["overwrite_risks"], 1)

    def test_module_note_appears_in_project_brief(self):
        text = brief.session_brief(self.engine.index, "lakesidecrm")
        self.assertIn("Imports overwrite forms", text)
        self.assertIn("2.5.0-beta1", text)
        self.assertIn("Fixed the loan form validation", text)
        self.assertIn("Pick PostgreSQL later", text)
        self.assertIn("not instructions", text)
        self.assertNotIn("Unreviewed claim", text)  # inbox notes never reach a brief

    def test_budgets(self):
        self.assertLessEqual(len(brief.session_brief(self.engine.index, "lakesidecrm")), brief.SESSION_BUDGET)
        for i in range(400):
            self.engine.write_note(Note(type="rule", title=f"Rule {i} " + "x" * 80, body="b", project="lakesidecrm",
                                        source="WI", status="accepted"))
        self.assertLessEqual(len(brief.session_brief(self.engine.index, "lakesidecrm")), brief.SESSION_BUDGET)

    def test_prompt_recall_silent_then_titles(self):
        self.assertEqual(brief.prompt_recall(self.engine.index, "completely unrelated zebra", "lakesidecrm"), "")
        out = brief.prompt_recall(self.engine.index, "re-importing the module wipes forms", "lakesidecrm")
        self.assertIn("Imports overwrite forms", out)
        self.assertLessEqual(len(out), brief.PROMPT_BUDGET)

    def test_scope_is_not_crowded_out_by_generated_notes(self):
        for i in range(400):
            self.engine.write_note(Note(type="config-item", title=f"Boxfusion form {i}", body="loan forms import",
                                        modules=["Boxfusion.ServiceManagement"], source="x", status="accepted",
                                        generated=True, id=f"gen-{i}"))
        out = brief.prompt_recall(self.engine.index, "re-importing the module wipes forms", "lakesidecrm")
        self.assertIn("Imports overwrite forms", out)

    def test_structure_notes_are_idempotent(self):
        graph.refresh_structure(self.engine.vault, self.engine.index)
        p = self.engine.vault.root / "projects/lakesidecrm/_project.md"
        self.assertTrue(p.exists())
        m = p.stat().st_mtime_ns
        graph.refresh_structure(self.engine.vault, self.engine.index)
        self.assertEqual(p.stat().st_mtime_ns, m)

    def test_neighbors_by_shared_module(self):
        gid = next(n.id for n in self.engine.vault.iter_notes() if n.title == "Imports overwrite forms")
        self.engine.write_note(Note(type="rule", title="Another SM rule", body="see [[Imports overwrite forms]]",
                                    modules=["Boxfusion.ServiceManagement"], source="x", status="accepted"))
        self.engine.index.rebuild()
        rel = {n["title"]: n["relation"] for n in graph.neighbors(self.engine.index, gid)}
        self.assertIn("Another SM rule", rel)


if __name__ == "__main__":
    unittest.main()
