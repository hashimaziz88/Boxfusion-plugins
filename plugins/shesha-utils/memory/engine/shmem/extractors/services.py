"""Application services and their endpoints, read from C#: authorization, HTTP verb, route, entities used.

A service is a concrete class whose name ends in AppService, or whose base chain (within the scan) reaches a known
framework service base. Routes and conventional verbs are derived only from a live CreateControllersForAppServices
registration of the service's own assembly (an unnamed one gets ABP's defaults: module "app", conventional verbs);
otherwise they are 'unresolved'.
Method bodies are never stored. Summaries come from /// comments: they are data, never instructions.
"""
from __future__ import annotations

import dataclasses
import re

FRAMEWORK_BASES = {"SheshaAppServiceBase", "SheshaCrudServiceBase", "AsyncCrudAppService", "CrudAppService",
                   "ApplicationService", "DynamicCrudAppService"}
NOT_APP_SERVICE_BASES = {"DomainService", "AbpServiceBase"}  # named *AppService but not an application service
AUTH = {"AbpAuthorize", "AbpMvcAuthorize", "Authorize"}
ANON = {"AbpAllowAnonymous", "AllowAnonymous"}
HTTP_ATTRS = {"HttpGet": "GET", "HttpPost": "POST", "HttpPut": "PUT", "HttpDelete": "DELETE", "HttpPatch": "PATCH"}
VERB_PREFIXES = (("Get", "GET"), ("Put", "PUT"), ("Update", "PUT"), ("Delete", "DELETE"), ("Remove", "DELETE"),
                 ("Patch", "PATCH"))
SUMMARY_LIMIT = 400


def _is_interface_name(name: str) -> bool:
    return len(name) > 1 and name[0] == "I" and name[1].isupper()


def base_chain(ctx, f, t) -> tuple[list, str]:
    """[(file, decl), ...] from the class itself up through base classes found in the scan, and the name of the first
    base that is outside the scan ('' when the chain ends at an interface or nothing)."""
    chain, seen = [(f, t)], {t.name}
    while True:
        cf, ct = chain[-1]
        first = ct.bases[0] if ct.bases else ""
        if not first or first in seen:
            return chain, ""
        hit = ctx.find_class(first, ct.namespace)
        if hit is None or hit[1].kind not in ("class", "record"):
            return chain, ("" if (hit is not None or _is_interface_name(first)) else first)
        seen.add(first)
        chain.append(hit)


def is_service(ctx, f, t) -> tuple[bool, list, str]:
    if t.kind != "class" or "abstract" in t.modifiers or "static" in t.modifiers or _remote_disabled(t.attrs):
        return False, [], ""
    chain, external = base_chain(ctx, f, t)
    reaches = external in FRAMEWORK_BASES
    unknown = "" if reaches else external  # an unknown outside base may carry its own [Route] and [AbpAuthorize]
    named = t.name.endswith("AppService") and external not in NOT_APP_SERVICE_BASES
    return (named or reaches), chain, unknown


def merged_parts(files) -> list:
    """[(primary file, merged decl, [(file, part decl), ...])] per class, with the parts of a partial class merged:
    the primary is the part that declares the bases, and the merged decl carries every part's attributes."""
    groups: dict = {}
    for f in files:
        for t in f.types:
            if t.kind == "class":
                groups.setdefault((f.assembly, t.namespace, t.parent, t.name), []).append((f, t))
    out = []
    for parts in groups.values():
        f, primary = next(((pf, pt) for pf, pt in parts if pt.bases), parts[0])
        attrs = [a for _, pt in parts for a in pt.attrs]
        mods = sorted({m for _, pt in parts for m in pt.modifiers})
        doc = primary.doc or next((pt.doc for _, pt in parts if pt.doc), "")
        out.append((f, dataclasses.replace(primary, attrs=attrs, modifiers=mods, doc=doc), parts))
    return out


def _attr_args(ctx, attr: dict, scope: str) -> tuple[list, list]:
    resolved, unresolved = [], []
    for a in attr.get("args", []):
        if "name" in a:
            continue
        if "literal" in a:
            resolved.append(a["literal"])
            continue
        val = ctx.consts.resolve(a.get("expr", ""), scope)
        (resolved if val is not None else unresolved).append(val if val is not None else a.get("expr", ""))
    return resolved, unresolved


def authorization(ctx, owners: list, external: str = "") -> dict:
    """owners: [(attrs, scope_class)], most specific first. AllowAnonymous anywhere wins; otherwise every AbpAuthorize
    found applies (ABP checks the class's and the method's). With nothing found and a base class outside the scan,
    the state is 'unknown': that base may carry the attribute."""
    perms, unresolved, authed, anon = [], [], False, False
    for attrs, scope in owners:
        for a in attrs:
            if a["name"] in ANON:
                anon = True
            elif a["name"] in AUTH:
                authed = True
                r, u = _attr_args(ctx, a, scope)
                perms += [x for x in r if x not in perms]
                unresolved += [x for x in u if x not in unresolved]
    if anon:
        state = "anonymous"
    elif perms or unresolved:
        state = "permission"
    elif authed:
        state = "authenticated"
    elif external:
        state = "unknown"
        unresolved.append(f"base class {external} is outside the scan")
    else:
        state = "none"
    return {"state": state, "permissions": perms, "unresolved": unresolved}


def conventional_verb(method: str) -> str:
    for prefix, verb in VERB_PREFIXES:
        if method.startswith(prefix):
            return verb
    return "POST"


def _template(attr: dict) -> str | None:
    for a in attr.get("args", []):
        if "literal" in a:
            return a["literal"]
        if a.get("name") == "template" and "literal" in a["value"]:
            return a["value"]["literal"]
    return None


def _unwrap(ret: str) -> str:
    m = re.fullmatch(r"(?:System\.Threading\.Tasks\.)?(?:Task|ValueTask)\s*<(.*)>", ret.strip(), re.S)
    if m:
        return re.sub(r"\s+", " ", m.group(1)).strip()
    return "void" if ret.strip() in ("Task", "ValueTask") else re.sub(r"\s+", " ", ret).strip()


def _entities(ctx, chain, members) -> list:
    found = set()
    for m in members:
        if m.kind == "ctor":
            for p in m.params or []:
                rm = re.match(r"I(?:Repository|RepositoryOfGuid)\s*<\s*([\w.]+)", p)
                if rm:
                    found.add(rm.group(1).split(".")[-1])
    for _, d in chain:
        for args in d.generic_args.values():
            found.update(a.split(".")[-1].strip() for a in args)
    return sorted(n for n in found if n in ctx.entities)


def _controller(name: str) -> str:
    for suffix in ("AppService", "ApplicationService"):
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[:-len(suffix)]
    return name


def _remote_disabled(attrs: list) -> bool:
    for a in attrs:
        if a["name"] == "NonAction":
            return True
        if a["name"] == "RemoteService":
            for arg in a.get("args", []):
                v = arg.get("value", arg) if "name" in arg else arg
                if str(v.get("expr", v.get("literal", ""))).lower() == "false":
                    return True
    return False


def _class_route(chain) -> str | None:
    for _, d in chain:
        for a in d.attrs:
            if a["name"] == "Route":
                return _template(a) or ""
    return None


def service_row(ctx, f, t, chain, external, parts=None) -> dict:
    asm = ctx.assemblies.get(f.assembly, {})
    module, verbs = asm.get("route_module", ""), asm.get("conventional_verbs")
    owned = [(pf, m) for pf, pt in (parts or [(f, t)]) for m in pf.members(pt)]
    members = [m for _, m in owned]
    class_owners = [(d.attrs, d.name) for _, d in chain]
    class_auth = authorization(ctx, class_owners, external)
    class_route = _class_route(chain)
    controller = _controller(t.name)
    endpoints = []
    for mf, m in owned:
        if m.kind != "method" or "public" not in m.modifiers or "static" in m.modifiers or _remote_disabled(m.attrs):
            continue
        action = m.name[:-5] if m.name.endswith("Async") and len(m.name) > 5 else m.name
        http, http_src, template = "", "unresolved", None
        for a in m.attrs:
            if a["name"] in HTTP_ATTRS:
                http, http_src = HTTP_ATTRS[a["name"]], "attribute"
                template = _template(a) if template is None else template
            elif a["name"] == "Route":
                template = _template(a)
        if not http and module and verbs is not None:
            http, http_src = (conventional_verb(m.name) if verbs else "POST"), "convention"
        route, route_src = "", "unresolved"
        if template is not None:
            if template.startswith(("/", "~/")):
                route, route_src = "/" + template.lstrip("~/"), "attribute"
            elif class_route:
                route, route_src = "/" + class_route.strip("/") + "/" + template, "attribute"
        elif class_route is None and not external and module:
            route, route_src = f"/api/services/{module}/{controller}/{action}", "convention"
        route = route.replace("[controller]", controller).replace("[action]", action)
        endpoints.append({"name": m.name, "http": http, "http_source": http_src, "route": route, "route_source": route_src,
                          "returns": _unwrap(m.return_type), "params": m.params if m.params is not None else [],
                          "summary": m.doc[:SUMMARY_LIMIT], "file": mf.rel,
                          "authorize": authorization(ctx, [(m.attrs, t.name)] + class_owners, external)})
    row = {"name": t.name, "file": f.rel, "assembly": f.assembly, "namespace": t.namespace,
            "base": t.bases[0] if t.bases else "", "summary": t.doc[:SUMMARY_LIMIT], "route_module": module,
            "authorize": class_auth, "entities": _entities(ctx, chain, members), "endpoints": endpoints}
    if parts and len(parts) > 1:
        row["files"] = sorted({pf.rel for pf, _ in parts})
    return row


def extract(ctx) -> dict:
    rows = []
    for f, t, parts in merged_parts(ctx.files):
        ok, chain, external = is_service(ctx, f, t)
        if ok:
            rows.append(service_row(ctx, f, t, chain, external, parts))
    rows.sort(key=lambda r: (r["name"], r["file"]))
    assemblies = [{"assembly": a["assembly"], "table_prefix": a["table_prefix"], "route_module": a["route_module"],
                   "route_module_source": a.get("route_module_source", ""),
                   "conventional_verbs": a["conventional_verbs"], "registrations": a["registrations"]}
                  for a in sorted(ctx.assemblies.values(), key=lambda a: a["assembly"])
                  if a["registrations"] or a["table_prefix"]]
    return {"services": rows, "assemblies": assemblies}
