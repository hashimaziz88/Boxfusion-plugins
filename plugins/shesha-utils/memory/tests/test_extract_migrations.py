import json
import unittest

from . import ENGINE  # noqa: F401
from shmem.extractors import migrations
from tests.csharp_repo import TWO_ASSEMBLIES, context


class MigrationTests(unittest.TestCase):
    def setUp(self):
        files = dict(TWO_ASSEMBLIES)
        files["Acme.Domain/Migrations/M20260303120000.cs"] = """
            namespace Acme.Domain.Migrations
            {
                /// <summary>Story #234567 and PBI 345678: build tables in code.</summary>
                [Migration(20260303120000)]
                public class M20260303120000 : Migration
                {
                    private const string Lines = "Acme_OrderLines";
                    public override void Up()
                    {
                        foreach (var t in new[] { "A", "B" }) Alter.Table("Acme_" + t + "s").AddColumn("X");
                        Create.Table(Lines).WithIdAsGuid();
                        Create.ForeignKey("fk").FromTable("Acme_OrderLines").ForeignColumn("OrderId").ToTable("Acme_Orders");
                        Execute.Sql($"UPDATE {table} SET a = '{{'");
                        Delete.Table("Acme_Old");
                    }
                }
                public class NotAMigration { }
            }
            """
        self.ctx = context(files, {"Order": {"table_name": ""}, "Invoice": {}, "OrderLine": {}})
        self.out = migrations.extract(self.ctx)
        self.by_class = {m["class"]: m for m in self.out["migrations"]}

    def test_timestamp_and_work_items(self):
        m = self.by_class["M20260303120000"]
        self.assertEqual((m["number"], m["timestamp"]), ("20260303120000", "20260303120000"))
        self.assertEqual(m["work_items"], ["234567", "345678"])
        self.assertEqual(self.by_class["M20260101120000"]["work_items"], ["123456"])
        self.assertEqual(len(self.out["migrations"]), 3)  # NotAMigration has no [Migration]

    def test_ops_counted(self):
        ops = self.by_class["M20260303120000"]["ops"]
        self.assertEqual(ops["create_table"], ["Acme_OrderLines"])
        self.assertEqual(ops["alter_table"], ["Acme_OrderLines"])
        self.assertEqual(ops["delete_table"], ["Acme_Old"])
        self.assertEqual((ops["add_column"], ops["add_fk"], ops["sql"]), (1, 1, 1))

    def test_prefix_per_assembly(self):
        tables = {t["table"]: t for t in self.out["tables"]}
        self.assertEqual((tables["Acme_Orders"]["entity"], tables["Acme_Orders"]["entity_match"]), ("Order", "prefix-plural"))
        self.assertEqual((tables["Bill_Invoices"]["entity"], tables["Bill_Invoices"]["entity_match"]),
                         ("Invoice", "prefix-plural"))
        self.assertEqual(tables["Acme_Orders"]["created_in"], "20260101120000")
        # altered by the other assembly's migration; ToTable (the FK target) is not an alteration
        self.assertEqual(tables["Acme_Orders"]["last_altered_in"], "20260202120000")
        self.assertEqual(tables["Acme_Orders"]["migrations"], 2)
        self.assertEqual(tables["Acme_Old"]["entity_match"], "none")

    def test_sql_text_never_stored(self):
        self.assertNotIn("secret", json.dumps(self.out))
        self.assertNotIn("UPDATE", json.dumps(self.out))

    def test_verbatim_sql_braces_do_not_split_classes(self):
        self.assertIn("M20260101120000", self.by_class)
        self.assertEqual(self.by_class["M20260101120000"]["ops"]["create_table"], ["Acme_Orders"])

    def test_dynamic_table_counted_not_guessed(self):
        ops = self.by_class["M20260303120000"]["ops"]
        self.assertEqual(ops["dynamic_tables"], 1)
        self.assertNotIn("Acme_As", json.dumps(self.out))

class OneLineMigrationTests(unittest.TestCase):
    def test_migration_attribute_after_namespace_brace_on_one_line(self):
        ctx = context({"Acme.App/Acme.App.csproj": "", "Acme.App/Migrations/M20260101000000.cs":
                       'namespace Acme.App.Migrations { [Migration(20260101000000)] public class M20260101000000 '
                       ': Migration { public override void Up() { Create.Table("Acme_Orders"); } } }'})
        rows = migrations.extract(ctx)["migrations"]
        self.assertEqual([(m["class"], m["number"]) for m in rows], [("M20260101000000", "20260101000000")])


if __name__ == "__main__":
    unittest.main()
