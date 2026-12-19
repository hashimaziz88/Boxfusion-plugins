"""Synthetic C# repos for the source-extractor tests. Every file is made up; no real repo is read."""
from __future__ import annotations

import tempfile
import textwrap
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem.extractors import source


def write_repo(root: Path, files: dict) -> Path:
    """files: relative path under backend/src -> C# text (dedented). A path ending in .csproj gets a stub project."""
    src = root / "backend" / "src"
    for rel, text in files.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text).lstrip("\n") if not rel.endswith(".csproj") else "<Project />", encoding="utf-8")
    return root


def context(files: dict, entities: dict | None = None):
    """Build an extractor Context straight from in-memory files."""
    tmp = tempfile.TemporaryDirectory()
    root = write_repo(Path(tmp.name), files)
    code, migs = source.read_files(source.source_root(root))
    ctx = source.build_context(code, migs, entities or {})
    tmp.cleanup()
    return ctx


TWO_ASSEMBLIES = {
    "Acme.Domain/Acme.Domain.csproj": "",
    "Acme.Domain/Properties/AssemblyInfo.cs": """
        [assembly: TablePrefix("Acme_")]
        """,
    "Acme.Domain/AcmeModule.cs": """
        namespace Acme.Domain
        {
            public class AcmeModule : AbpModule
            {
                public override void PostInitialize()
                {
                    Configuration.Modules.AbpAspNetCore().CreateControllersForAppServices(
                        typeof(AcmeModule).Assembly,
                        moduleName: "AcmeCommon",
                        useConventionalHttpVerbs: true);
                }
            }
        }
        """,
    "Acme.Domain/Orders/Order.cs": """
        namespace Acme.Domain.Orders
        {
            /// <summary>An order.</summary>
            [Entity]
            public class Order : FullAuditedEntity<Guid>
            {
                public virtual string Number { get; set; }
            }
        }
        """,
    "Acme.Domain/Migrations/M20260101120000.cs": """
        namespace Acme.Domain.Migrations
        {
            /// <summary>WI 123456: create the orders table.</summary>
            [Migration(20260101120000)]
            public class M20260101120000 : Migration
            {
                public override void Up()
                {
                    Create.Table("Acme_Orders").WithIdAsGuid();
                    Execute.Sql(@"UPDATE x SET y = 'secret' WHERE z = 1 { }");
                }
            }
        }
        """,
    "Billing.Domain/Billing.Domain.csproj": "",
    "Billing.Domain/Properties/AssemblyInfo.cs": """
        [assembly: TablePrefix("Bill_")]
        """,
    "Billing.Domain/Invoice.cs": """
        namespace Billing.Domain
        {
            public class Invoice : FullAuditedEntity<Guid> { }
        }
        """,
    "Billing.Domain/Migrations/M20260202120000.cs": """
        namespace Billing.Domain.Migrations
        {
            [Migration(20260202120000)]
            public class M20260202120000 : Migration
            {
                public override void Up()
                {
                    Create.Table("Bill_Invoices");
                    Alter.Table("Acme_Orders").AddColumn("Total").AsDecimal();
                }
            }
        }
        """,
    "Acme.Application/Acme.Application.csproj": "",
    "Acme.Application/AcmeApplicationModule.cs": """
        namespace Acme.Application
        {
            public class AcmeApplicationModule : AbpModule
            {
                public override void PreInitialize()
                {
                    // Configuration.Modules.AbpAspNetCore().CreateControllersForAppServices(
                    //    typeof(AcmeApplicationModule).Assembly, moduleName: "Commented", useConventionalHttpVerbs: true);
                    Configuration.Modules.AbpAspNetCore().CreateControllersForAppServices(
                        typeof(AcmeApplicationModule).Assembly,
                        moduleName: "Acme",
                        useConventionalHttpVerbs: true);
                }
            }
        }
        """,
    "Acme.Application/Orders/OrderAppService.cs": """
        namespace Acme.Application.Orders
        {
            /// <summary>Orders API.</summary>
            [AbpAuthorize]
            public class OrderAppService : SheshaAppServiceBase
            {
                private readonly IRepository<Order, Guid> _orders;
                public OrderAppService(IRepository<Order, Guid> orders) { _orders = orders; }

                /// <summary>Get one order.</summary>
                public async Task<OrderDto> GetOrderAsync(Guid id) { var s = "}"; return null; }
            }
        }
        """,
}
