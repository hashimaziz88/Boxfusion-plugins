import json
import tempfile
import unittest
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem.api import Engine
from shmem.vault import Note
from shmem_vector import chunk, hybrid
from shmem_vector.embed import FakeEmbedder, Unavailable


class DownEmbedder(FakeEmbedder):
    model = "fake-hash-64"

    def available(self):
        return False


class HybridTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.eng = Engine(Path(self.tmp.name) / "v")
        self.eng.vault.init()
        w = self.eng.write_note
        w(Note(type="rule", title="Loans need two approvers", body="Every loan above the limit requires two approvers.",
               project="lakesidecrm", source="WI 1", status="accepted"))
        w(Note(type="entity", title="LoanApplication", body="Loan application submitted by an individual or organisation.",
               project="lakesidecrm", source="dictionary:lakesidecrm", status="accepted", generated=True))
        w(Note(type="rule", title="Other project rule about approvers", body="approvers loan limit", project="other",
               source="WI 2", status="accepted"))
        w(Note(type="gotcha", title="Imports overwrite forms", body="Re-importing wipes edits to forms.",
               modules=["Boxfusion.ServiceManagement"], source="WI 3", status="accepted"))
        self.eng.index.rebuild()
        self.emb = FakeEmbedder()

    def tearDown(self):
        self.eng.close()
        self.tmp.cleanup()

    def test_chunking_prefixes_context_and_splits_long_notes(self):
        n = Note(type="how-to", title="T", body="x " * 50, project="p", modules=["M"], shesha_version="0.46.4")
        (cid, text), = chunk.chunks(n)
        self.assertIn("project: p | modules: M | type: how-to | shesha_version: 0.46.4", text)
        long = Note(type="how-to", title="T", id="n1", body="# A\n" + "word " * 300 + "\n# B\n" + "word " * 300)
        parts = chunk.chunks(long)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(t.split()) < 460 for _, t in parts))

    def test_build_then_search_and_cache(self):
        meta = hybrid.build(self.eng, self.emb)
        self.assertEqual(meta["model"], "fake-hash-64")
        self.assertEqual(meta["notes"], 4)
        again = hybrid.build(self.eng, self.emb)
        self.assertEqual(again["embedded_now"], 0)  # all from the embedding cache
        hits = hybrid.search(self.eng, "two approvers for a loan", embedder=self.emb, project="lakesidecrm")
        self.assertEqual(hits[0].title, "Loans need two approvers")
        self.assertNotIn("Other project rule about approvers", [h.title for h in hits])  # scope is the same as full-text

    def test_exact_names_come_first_without_vectors(self):
        hybrid.build(self.eng, self.emb)
        hits = hybrid.search(self.eng, "tell me about LoanApplication", embedder=self.emb, project="lakesidecrm")
        self.assertEqual(hits[0].title, "LoanApplication")

    def test_module_notes_reach_a_project_that_links_the_module(self):
        self.eng.vault.write_json("projects/lakesidecrm/_modules.json", {"project": "lakesidecrm", "modules": [
            {"module": "Boxfusion.ServiceManagement", "package_id": "Boxfusion.ServiceManagement.Application", "version": "2"}]})
        self.eng.index.rebuild()
        hybrid.build(self.eng, self.emb)
        hits = hybrid.search(self.eng, "re-importing wipes forms", embedder=self.emb, project="lakesidecrm")
        self.assertIn("Imports overwrite forms", [h.title for h in hits])

    def test_unavailable_model_falls_back_by_raising(self):
        with self.assertRaises(Unavailable):
            hybrid.search(self.eng, "approvers", embedder=DownEmbedder())

    def test_vectors_refresh_themselves_after_an_index_rebuild_a_new_note_or_a_model_change(self):
        hybrid.build(self.eng, self.emb)
        self.eng.index.rebuild()  # drops the vectors table
        self.assertEqual(hybrid.needs_refresh(self.eng, self.emb), "the index was rebuilt")
        hits = hybrid.search(self.eng, "two approvers for a loan", embedder=self.emb, project="lakesidecrm")
        self.assertEqual(hits[0].title, "Loans need two approvers")  # rebuilt on demand, from the cache
        self.assertIsNone(hybrid.needs_refresh(self.eng, self.emb))
        self.eng.write_note(Note(type="rule", title="Brand new rule about silos", body="grain silos", project="lakesidecrm",
                                 source="WI 9", status="accepted"))
        self.assertEqual(hybrid.needs_refresh(self.eng, self.emb), "notes were added or removed")
        self.assertEqual(hybrid.search(self.eng, "grain silos", embedder=self.emb, project="lakesidecrm")[0].title,
                         "Brand new rule about silos")

        class Other(FakeEmbedder):
            model = "another-model"
        self.assertEqual(hybrid.needs_refresh(self.eng, Other()), "the embedding model changed")


if __name__ == "__main__":
    unittest.main()
