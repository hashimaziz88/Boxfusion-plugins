import json
import unittest

from . import ENGINE  # noqa: F401
from shmem.extractors import services
from tests.csharp_repo import context

MODULE = """
namespace Shop.Application
{
    public class ShopApplicationModule : AbpModule
    {
        public override void PreInitialize()
        {
            Configuration.Modules.AbpAspNetCore().CreateControllersForAppServices(
                typeof(ShopApplicationModule).Assembly, moduleName: "Shop", useConventionalHttpVerbs: true);
        }
    }
}
"""
PERMS = """
namespace Shop.Application
{
    public class ShopAuthorizationProvider : AuthorizationProvider
    {
        public const string Admin = "pages:shopAdmin";
    }
}
"""


def extract(files: dict, entities=None, registration=True) -> dict:
    base = {"Shop.Application/Shop.Application.csproj": "", "Shop.Application/Perms.cs": PERMS}
    if registration:
        base["Shop.Application/ShopApplicationModule.cs"] = MODULE
    ctx = context({**base, **{f"Shop.Application/{k}": v for k, v in files.items()}}, entities)
    return {s["name"]: s for s in services.extract(ctx)["services"]}


def ep(svc: dict, name: str) -> dict:
    return next(e for e in svc["endpoints"] if e["name"] == name)


class ServicesTests(unittest.TestCase):
    def test_class_bare_authorize_inherited(self):
        s = extract({"A.cs": """
            namespace Shop.Application {
            [AbpAuthorize]
            public class OrderAppService : SheshaAppServiceBase
            {
                public Task<int> GetCountAsync() { return null; }
            } }"""})["OrderAppService"]
        self.assertEqual(s["authorize"]["state"], "authenticated")
        self.assertEqual(ep(s, "GetCountAsync")["authorize"]["state"], "authenticated")

    def test_authorize_inherited_from_project_base_class(self):
        s = extract({"A.cs": """
            namespace Shop.Application {
            [AbpAuthorize]
            public abstract class ShopAppServiceBase : SheshaAppServiceBase { }
            public class CartAppService : ShopAppServiceBase
            {
                public void Clear() { }
            } }"""})
        self.assertNotIn("ShopAppServiceBase", s)  # abstract: not a controller
        self.assertEqual(ep(s["CartAppService"], "Clear")["authorize"]["state"], "authenticated")

    def test_method_const_permission_resolved_cross_file(self):
        s = extract({"A.cs": """
            namespace Shop.Application {
            public class AdminAppService : ApplicationService
            {
                [AbpAuthorize(ShopAuthorizationProvider.Admin)]
                public Task GetAsync() { return null; }
            } }"""})["AdminAppService"]
        self.assertEqual(ep(s, "GetAsync")["authorize"], {"state": "permission", "permissions": ["pages:shopAdmin"],
                                                          "unresolved": []})

    def test_local_alias_resolved(self):
        s = extract({"A.cs": """
            namespace Shop.Application {
            public class AdminAppService : ApplicationService
            {
                private const string Admin = ShopAuthorizationProvider.Admin;
                [AbpAuthorize(Admin)]
                public Task DoAsync() { return null; }
            } }"""})["AdminAppService"]
        self.assertEqual(ep(s, "DoAsync")["authorize"]["permissions"], ["pages:shopAdmin"])

    def test_allow_anonymous_overrides_class(self):
        s = extract({"A.cs": """
            namespace Shop.Application {
            [AbpAuthorize]
            public class AccountAppService : SheshaAppServiceBase
            {
                [AbpAllowAnonymous]
                public Task RegisterAsync(RegisterDto input) { return null; }
            } }"""})["AccountAppService"]
        self.assertEqual(ep(s, "RegisterAsync")["authorize"]["state"], "anonymous")

    def test_attribute_verb_beats_convention(self):
        s = extract({"A.cs": """
            namespace Shop.Application {
            public class OrderAppService : SheshaAppServiceBase
            {
                [HttpPost]
                public Task GetReportAsync() { return null; }
                public Task DeleteLineAsync(Guid id) { return null; }
            } }"""})["OrderAppService"]
        self.assertEqual((ep(s, "GetReportAsync")["http"], ep(s, "GetReportAsync")["http_source"]), ("POST", "attribute"))
        d = ep(s, "DeleteLineAsync")
        self.assertEqual((d["http"], d["http_source"], d["route"], d["route_source"]),
                         ("DELETE", "convention", "/api/services/Shop/Order/DeleteLine", "convention"))

    def test_convention_only_with_live_registration(self):
        s = extract({"A.cs": """
            namespace Shop.Application {
            public class OrderAppService : SheshaAppServiceBase
            {
                public Task GetAsync() { return null; }
            } }"""}, registration=False)["OrderAppService"]
        e = ep(s, "GetAsync")
        self.assertEqual((e["http"], e["http_source"], e["route"], e["route_source"]), ("", "unresolved", "", "unresolved"))

    def test_no_registration_gives_unresolved_route(self):
        s = extract({"A.cs": """
            namespace Shop.Application { public class OrderAppService : SheshaAppServiceBase {
                [HttpGet] public Task GetAsync() { return null; } } }"""}, registration=False)["OrderAppService"]
        e = ep(s, "GetAsync")
        self.assertEqual((e["http"], e["http_source"], e["route_source"], s["route_module"]),
                         ("GET", "attribute", "unresolved", ""))

    def test_unnamed_registration_uses_abp_defaults(self):
        # CreateControllersForAppServices(assembly) means moduleName "app" and conventional verbs (ABP's defaults);
        # lakesidecrm's portal calls /api/services/app/<Service>/... for exactly this registration
        files = {"Shop.Application/Shop.Application.csproj": "", "Shop.Application/M.cs": """
            namespace Shop.Application { public class M : AbpModule { public override void PreInitialize() {
                Configuration.Modules.AbpAspNetCore().CreateControllersForAppServices(typeof(M).GetAssembly());
            } } }""", "Shop.Application/A.cs": """
            namespace Shop.Application { public class OrderAppService : SheshaAppServiceBase {
                public Task GetAsync() { return null; } } }"""}
        out = services.extract(context(files))
        e = out["services"][0]["endpoints"][0]
        self.assertEqual((e["http"], e["http_source"], e["route"], e["route_source"]),
                         ("GET", "convention", "/api/services/app/Order/Get", "convention"))
        asm = out["assemblies"][0]
        self.assertEqual((asm["route_module"], asm["route_module_source"], asm["registrations"][0]["module_name"]),
                         ("app", "abp-default", None))

    def test_first_registration_of_an_assembly_wins(self):
        # ABP takes the first registration: a named one above an unnamed one in the same method wins, and a
        # PreInitialize registration beats a PostInitialize one in another module
        files = {"Shop.Application/Shop.Application.csproj": "", "Shop.Domain/Shop.Domain.csproj": "",
                 "Shop.Application/M.cs": """
            namespace Shop.Application { public class M : AbpModule { public override void PreInitialize() {
                Configuration.Modules.AbpAspNetCore().CreateControllersForAppServices(
                    typeof(M).GetAssembly(), moduleName: "Shop", useConventionalHttpVerbs: true);
                Configuration.Modules.AbpAspNetCore().CreateControllersForAppServices(typeof(M).GetAssembly());
                Configuration.Modules.AbpAspNetCore().CreateControllersForAppServices(typeof(D).GetAssembly());
            } } }""", "Shop.Domain/D.cs": """
            namespace Shop.Domain { public class D : AbpModule { public override void PostInitialize() {
                Configuration.Modules.AbpAspNetCore().CreateControllersForAppServices(
                    typeof(D).GetAssembly(), moduleName: "ShopCommon", useConventionalHttpVerbs: true);
            } } }"""}
        asm = {a["assembly"]: a for a in services.extract(context(files))["assemblies"]}
        self.assertEqual((asm["Shop.Application"]["route_module"], asm["Shop.Application"]["route_module_source"]),
                         ("Shop", "registration"))
        self.assertEqual(asm["Shop.Domain"]["route_module"], "app")

    def test_unreadable_module_name_is_not_defaulted(self):
        files = {"Shop.Application/Shop.Application.csproj": "", "Shop.Application/M.cs": """
            namespace Shop.Application { public class M : AbpModule { public override void PreInitialize() {
                Configuration.Modules.AbpAspNetCore().CreateControllersForAppServices(
                    typeof(M).GetAssembly(), moduleName: GetModuleName(), useConventionalHttpVerbs: true);
            } } }""", "Shop.Application/A.cs": """
            namespace Shop.Application { public class OrderAppService : SheshaAppServiceBase {
                public Task GetAsync() { return null; } } }"""}
        out = services.extract(context(files))
        asm = out["assemblies"][0]
        self.assertEqual((asm["route_module"], asm["registrations"][0]["unresolved_args"]), ("", ["moduleName"]))
        self.assertEqual(out["services"][0]["endpoints"][0]["route_source"], "unresolved")

    def test_unreadable_verbs_flag_is_not_defaulted(self):
        files = {"Shop.Application/Shop.Application.csproj": "", "Shop.Application/M.cs": """
            namespace Shop.Application { public class M : AbpModule { public override void PreInitialize() {
                Configuration.Modules.AbpAspNetCore().CreateControllersForAppServices(
                    typeof(M).GetAssembly(), moduleName: "Shop", useConventionalHttpVerbs: _useVerbs);
            } } }"""}
        asm = services.extract(context(files))["assemblies"][0]
        self.assertEqual((asm["route_module"], asm["registrations"][0]["unresolved_args"]),
                         ("", ["useConventionalHttpVerbs"]))

    def test_module_name_constant_resolved(self):
        files = {"Shop.Application/Shop.Application.csproj": "", "Shop.Application/M.cs": """
            namespace Shop.Application {
            public static class ShopConsts { public const string ModuleName = "ShopApi"; }
            public class M : AbpModule { public override void PreInitialize() {
                Configuration.Modules.AbpAspNetCore().CreateControllersForAppServices(
                    typeof(M).GetAssembly(), moduleName: ShopConsts.ModuleName, useConventionalHttpVerbs: true);
            } } }"""}
        asm = services.extract(context(files))["assemblies"][0]
        self.assertEqual((asm["route_module"], asm["route_module_source"]), ("ShopApi", "registration"))

    def test_disagreeing_registrations_in_two_modules_stay_unresolved(self):
        files = {"Shop.Application/Shop.Application.csproj": "", "Shop.Web/Shop.Web.csproj": "",
                 "Shop.Application/M.cs": """
            namespace Shop.Application { public class M : AbpModule { public override void PreInitialize() {
                Configuration.Modules.AbpAspNetCore().CreateControllersForAppServices(
                    typeof(M).GetAssembly(), moduleName: "Shop");
            } } }""", "Shop.Web/W.cs": """
            namespace Shop.Web { public class W : AbpModule { public override void PreInitialize() {
                Configuration.Modules.AbpAspNetCore().CreateControllersForAppServices(
                    typeof(Shop.Application.M).GetAssembly(), moduleName: "Other");
            } } }"""}
        asm = {a["assembly"]: a for a in services.extract(context(files))["assemblies"]}
        self.assertEqual(asm["Shop.Application"]["route_module"], "")

    def test_unknown_external_base_leaves_route_unresolved(self):
        s = extract({"A.cs": """
            namespace Shop.Application {
            public class LBCaseActionsAppService : CaseActionsAppServiceBase<Case>
            {
                [HttpGet("GetRelated")]
                public Task GetRelatedAsync() { return null; }
                public Task CloseAsync() { return null; }
            } }"""})["LBCaseActionsAppService"]
        self.assertEqual(ep(s, "GetRelatedAsync")["route_source"], "unresolved")
        self.assertEqual(ep(s, "CloseAsync")["route_source"], "unresolved")

    def test_partial_class_parts_merged(self):
        s = extract({"A.cs": """
            namespace Shop.Application {
            [AbpAuthorize]
            public partial class ReportAppService : SheshaAppServiceBase
            {
                public Task GetAsync() { return null; }
            } }""", "A.Export.cs": """
            namespace Shop.Application {
            public partial class ReportAppService
            {
                public Task ExportAsync() { return null; }
            } }"""})
        self.assertEqual(list(s), ["ReportAppService"])
        r = s["ReportAppService"]
        self.assertEqual(sorted(e["name"] for e in r["endpoints"]), ["ExportAsync", "GetAsync"])
        self.assertEqual(ep(r, "ExportAsync")["authorize"]["state"], "authenticated")  # the other part's attribute
        self.assertEqual(ep(r, "ExportAsync")["file"], "Shop.Application/A.Export.cs")
        self.assertEqual(r["files"], ["Shop.Application/A.Export.cs", "Shop.Application/A.cs"])

    def test_unknown_external_base_gives_unknown_authorization(self):
        s = extract({"A.cs": """
            namespace Shop.Application {
            public class CaseAppService : CaseActionsAppServiceBase<Case> { public Task CloseAsync() { return null; } }
            } """})["CaseAppService"]
        a = ep(s, "CloseAsync")["authorize"]
        self.assertEqual(a["state"], "unknown")
        self.assertIn("CaseActionsAppServiceBase", a["unresolved"][0])

    def test_not_an_application_service(self):
        s = extract({"A.cs": """
            namespace Shop.Application {
            public class AssessmentAppService : DomainService { public Task RunAsync() { return null; } }
            [RemoteService(false)]
            public class HiddenAppService : SheshaAppServiceBase { public Task RunAsync() { return null; } }
            } """})
        self.assertEqual(list(s), [])

    def test_repository_entities_linked(self):
        s = extract({"A.cs": """
            namespace Shop.Application {
            public class OrderAppService : SheshaCrudServiceBase<Invoice, InvoiceDto, Guid>
            {
                public OrderAppService(IRepository<Order, Guid> orders, IRepository<Domain.Other.Thing, Guid> t) { }
            } }"""}, entities={"Order": {}, "Invoice": {}})["OrderAppService"]
        self.assertEqual(s["entities"], ["Invoice", "Order"])

    def test_no_bodies_stored(self):
        s = extract({"A.cs": """
            namespace Shop.Application {
            public class OrderAppService : SheshaAppServiceBase
            {
                /// <summary>Totals.</summary>
                public int Total() { var marker = "BODY-MARKER-xyz"; return 1; }
                private void Hidden() { }
                public static void Helper() { }
            } }"""})["OrderAppService"]
        self.assertNotIn("BODY-MARKER", json.dumps(s))
        self.assertEqual([e["name"] for e in s["endpoints"]], ["Total"])
        self.assertEqual(ep(s, "Total")["summary"], "Totals.")

    def test_class_authorize_after_brace_on_same_line(self):
        s = extract({"A.cs": "namespace Shop.Application { [AbpAuthorize] public class OrderAppService : "
                             "SheshaAppServiceBase { public Task<int> GetCountAsync() { return null; } } }"})["OrderAppService"]
        self.assertEqual(s["authorize"]["state"], "authenticated")
        self.assertEqual(ep(s, "GetCountAsync")["authorize"]["state"], "authenticated")

    def test_class_allow_anonymous_after_previous_type_on_same_line(self):
        s = extract({"A.cs": "namespace Shop.Application { public class Other { } [AbpAllowAnonymous] public class "
                             "OrderAppService : SheshaAppServiceBase { public int Count() { return 1; } } }"})["OrderAppService"]
        self.assertEqual(ep(s, "Count")["authorize"]["state"], "anonymous")


if __name__ == "__main__":
    unittest.main()
