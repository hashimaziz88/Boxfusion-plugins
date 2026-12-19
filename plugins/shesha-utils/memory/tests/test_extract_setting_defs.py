import json
import unittest

from . import ENGINE  # noqa: F401
from shmem.extractors import setting_defs
from tests.csharp_repo import context

FILES = {
    "Shop/Shop.csproj": "",
    "Shop/Settings.cs": """
        namespace Shop.Configuration
        {
            public static class ShopSettingNames { public const string Gateway = "Shop.Gateway"; }

            [Category("Shop")]
            public interface IShopSettings : ISettingAccessors
            {
                [Display(Name = "Gateway", Description = "The card gateway.")]
                [Setting(ShopSettingNames.Gateway, EditorFormName = "gateway-settings", IsClientSpecific = true)]
                ISettingAccessor<GatewaySettings> Gateway { get; }
            }

            public class GatewaySettings
            {
                public string AccountNumber { get; set; } = "abc123";
                public bool UseFake { get; set; }
                private string Hidden { get; set; }
            }

            public class ShopSettingsModule
            {
                public void Init(IShopSettings s) { s.Gateway.WithDefaultValue(new GatewaySettings { AccountNumber = "abc123" }); }
            }
        }
        """,
}


class SettingDefTests(unittest.TestCase):
    def setUp(self):
        self.rows = setting_defs.extract(context(FILES))["setting_defs"]

    def test_setting_attribute_and_display(self):
        self.assertEqual(len(self.rows), 1)
        r = self.rows[0]
        self.assertEqual((r["name"], r["accessor"], r["interface"], r["category"]), ("Shop.Gateway", "Gateway", "IShopSettings", "Shop"))
        self.assertEqual((r["display_name"], r["description"], r["editor_form"], r["client_specific"], r["value_type"]),
                         ("Gateway", "The card gateway.", "gateway-settings", True, "GatewaySettings"))

    def test_default_value_never_stored(self):
        self.assertNotIn("abc123", json.dumps(self.rows))

    def test_value_fields_names_only(self):
        self.assertEqual(self.rows[0]["value_fields"], ["AccountNumber", "UseFake"])


if __name__ == "__main__":
    unittest.main()
