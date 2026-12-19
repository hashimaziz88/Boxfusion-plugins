import unittest

from . import ENGINE  # noqa: F401
from shmem.extractors import permissions
from tests.csharp_repo import context

FILES = {
    "Shop/Shop.csproj": "",
    "Shop/Provider.cs": """
        namespace Shop
        {
            public class ShopAuthorizationProvider : AuthorizationProvider
            {
                public const string Admin = "pages:shopAdmin";
                public const string Child = Names.Child;

                public override void SetPermissions(IPermissionDefinitionContext context)
                {
                    var admin = context.CreatePermission(Admin, new FixedLocalizableString("Shop admin"),
                        new FixedLocalizableString("Run the shop."));
                    admin.CreateChildPermission(Child, L("Child perm"));
                }
            }
        }
        """,
    "Shop/Names.cs": """
        namespace Shop
        {
            public static class Names { public const string Child = "pages:shopAdmin:child"; }

            /// <summary>Permission names the code checks.</summary>
            public static class OrderPermissions
            {
                /// <summary>View orders.</summary>
                public const string View = "Orders - View";
            }

            public static class ShopRoleConstants
            {
                /// <summary>Runs the till.</summary>
                public const string Cashier = "Cashier";
                /// <summary>Permission that marks an administrator.</summary>
                public const string AdministratorPermission = "app:Configurator";
            }
        }
        """,
}


class PermissionTests(unittest.TestCase):
    def setUp(self):
        out = permissions.extract(context(FILES))
        self.perms = {p["name"]: p for p in out["permissions"]}
        self.roles = {r["name"]: r for r in out["roles"]}

    def test_authorization_provider_labels(self):
        p = self.perms["pages:shopAdmin"]
        self.assertEqual((p["label"], p["description"]), ("Shop admin", "Run the shop."))
        self.assertEqual(p["sources"][0]["kind"], "authorization-provider")

    def test_const_class_doc_as_description(self):
        p = self.perms["Orders - View"]
        self.assertEqual(p["description"], "View orders.")
        self.assertEqual(p["sources"], [{"kind": "constant", "file": "Shop/Names.cs", "constant": "OrderPermissions.View"}])

    def test_role_constants(self):
        self.assertEqual(list(self.roles), ["Cashier"])
        self.assertEqual(self.roles["Cashier"]["summary"], "Runs the till.")
        self.assertIn("app:Configurator", self.perms)  # a *Permission constant in a role class is a permission

    def test_value_resolved_through_const_alias(self):
        child = self.perms["pages:shopAdmin:child"]
        self.assertEqual((child["label"], child["parent"]), ("Child perm", "pages:shopAdmin"))


if __name__ == "__main__":
    unittest.main()
