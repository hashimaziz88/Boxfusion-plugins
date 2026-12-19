import tempfile
import unittest
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem import review
from shmem.api import Engine
from shmem.vault import Note


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.eng = Engine(Path(self.tmp.name) / "v")
        self.eng.vault.init()

    def tearDown(self):
        self.eng.close()
        self.tmp.cleanup()

    def cand(self, title="Cand", source="session:1", **kw):
        return self.eng.write_note(Note(type="rule", title=title, body="b", project="lakesidecrm", source=source,
                                        status="inbox", generated=True, **kw))

    def test_accept_moves_note_out_of_inbox(self):
        n = self.cand()
        out = review.apply_change(self.eng, "Accept", n.id)
        self.assertEqual(out.status, "accepted")
        self.assertTrue(out.path.as_posix().endswith("projects/lakesidecrm/rules/cand.md"))
        self.assertEqual(review.list_inbox(self.eng), [])

    def test_accept_without_source_is_refused_until_given(self):
        n = self.eng.write_note(Note(type="rule", title="No source", body="b", project="p", status="inbox"))
        with self.assertRaises(review.ReviewError):
            review.accept(self.eng, n.id)
        self.assertEqual(review.accept(self.eng, n.id, source="WI 5").status, "accepted")

    def test_reject_is_recoverable_and_unindexed(self):
        n = self.cand()
        dest = review.reject(self.eng, n.id)
        self.assertTrue(dest.exists())
        self.assertEqual([x for x in self.eng.vault.iter_notes()], [])

    def test_supersede_links_both_ways(self):
        a = review.accept(self.eng, self.cand("Old").id)
        b = review.accept(self.eng, self.cand("New").id)
        review.supersede(self.eng, a.id, b.id)
        self.assertEqual(self.eng.vault.get(a.id).status, "superseded")
        self.assertEqual(self.eng.vault.get(b.id).supersedes, a.id)

    def test_move_to_module_and_promote(self):
        n = review.accept(self.eng, self.cand().id)
        m = review.apply_change(self.eng, "MoveToModule", n.id, {"module": "Boxfusion.ServiceManagement"})
        self.assertTrue(m.path.as_posix().endswith("modules/Boxfusion.ServiceManagement/rules/cand.md"))
        self.assertEqual(review.apply_change(self.eng, "Promote", n.id).scope, "shared")

    def test_create_from_the_hub_lands_in_inbox_with_the_hub_id_and_is_idempotent(self):
        payload = {"type": "gotcha", "title": "From an agent", "body": "b", "project": "lakesidecrm", "modules": ["M"]}
        n = review.apply_change(self.eng, "Create", "hub-1234", payload)
        self.assertEqual((n.id, n.status, n.scope), ("hub-1234", "inbox", "personal"))
        self.assertTrue(n.path.as_posix().endswith("inbox/from-an-agent.md"))
        again = review.apply_change(self.eng, "Create", "hub-1234", payload)
        self.assertEqual(again.id, "hub-1234")
        self.assertEqual(len([x for x in self.eng.vault.iter_notes() if x.id == "hub-1234"]), 1)
        with self.assertRaises(review.ReviewError):
            review.apply_change(self.eng, "Create", "hub-9", {"type": "module", "title": "x"})

    def test_hub_payload_shapes_are_understood(self):
        a = review.accept(self.eng, self.cand("Old").id)
        b = review.accept(self.eng, self.cand("New").id)
        review.apply_change(self.eng, "Supersede", a.id, {"supersededBy": b.id})
        self.assertEqual(self.eng.vault.get(a.id).status, "superseded")
        m = review.apply_change(self.eng, "MoveToModule", b.id, {"module": "Boxfusion.ServiceManagement.Application"})
        self.assertIn("modules/Boxfusion.ServiceManagement/", m.path.as_posix())

    def test_unknown_action(self):
        with self.assertRaises(review.ReviewError):
            review.apply_change(self.eng, "Explode", "x")


if __name__ == "__main__":
    unittest.main()
