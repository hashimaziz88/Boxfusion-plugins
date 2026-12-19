import tempfile
import unittest
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem import graph, tools
from shmem.api import Engine
from shmem.vault import Note


def form(module_pkg, version, name, model_type):
    return {"package_id": module_pkg, "package_version": version, "item_type": "form", "name": name, "label": name.title(),
            "model_type": model_type}


class EntityFormsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.eng = Engine(Path(self.tmp.name) / "v")
        v = self.eng.vault
        v.init()
        v.write_json("projects/shop/_modules.json", {"project": "shop", "modules": [
            {"module": "Base", "package_id": "Base.Application", "version": "1.0"}],
            "code_modules": [{"class": "ShopModule", "module_name": "Shop", "depends_on": [], "file": "x"}]})
        v.write_json("projects/shop/_entities.json", {"project": "shop", "entities": [
            {"class_name": "Order", "full_namespace": "Shop.Domain.Orders", "properties": []},
            {"class_name": "Invoice", "properties": []}]})
        v.write_json("modules/Base/_inventory.json", {"module": "Base", "items": [
            form("Base.Application", "1.0", "order-base", "Base.Domain.Order"),
            form("Base.Application", "2.0", "order-base-v2", "Base.Domain.Order"),
            form("Base.Application", "1.0", "person-details", "Shesha.Domain.Person")]})
        v.write_json("modules/Shop/_inventory.json", {"module": "Shop", "items": [
            form("Shop.Application", "1.0.0", "order-details", "Shop.Domain.Orders.Order"),
            form("Shop.Application", "1.0.0", "invoice-details", "Shop.Domain.Invoice"),
            form("Shop.Application", "1.0.0", "no-model", "")]})
        self.eng.write_note(Note(type="entity", title="Order", body="An order.", project="shop", source="d",
                                 status="accepted", generated=True))
        self.eng.index.rebuild()

    def tearDown(self):
        self.eng.close()
        self.tmp.cleanup()

    def forms(self, entity):
        return [(r["form"], r["match"]) for r in graph.entity_forms(self.eng.index, "shop", entity)]

    def test_only_pinned_version_linked(self):
        self.assertNotIn(("order-base-v2", "class-name"), self.forms("Order"))
        self.assertIn(("order-base", "class-name"), self.forms("Order"))

    def test_own_code_module_included_without_pin(self):
        self.assertIn(("invoice-details", "class-name"), self.forms("Invoice"))

    def test_namespace_match_preferred(self):
        self.assertEqual(self.forms("Order")[0], ("order-details", "namespace"))

    def test_framework_model_type_kept(self):
        self.assertEqual(self.forms("Person"), [("person-details", "framework")])

    def test_entity_lookup_rows_carry_forms(self):
        rows = tools.call(self.eng, "entity_lookup", {"name": "Order", "project": "shop"})
        self.assertEqual([f["form"] for f in rows[0]["forms"]], ["order-details", "order-base"])
        self.assertNotIn("forms", rows[0]["context"])


if __name__ == "__main__":
    unittest.main()
