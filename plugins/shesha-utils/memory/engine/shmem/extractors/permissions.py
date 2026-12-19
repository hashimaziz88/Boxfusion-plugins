"""Permissions and roles declared in code: AuthorizationProvider.CreatePermission calls and constant classes
(*Permissions, *PermissionNames, *RoleConstants, *RoleNames).

Source facts only. Which endpoints require a permission, and the permission/role configuration items shipped in
packages, are joined by the index loader, so this file can never go stale against another one. Grants are not read:
they also come from seeders and the admin UI, so any list here would be incomplete.
"""
from __future__ import annotations

import re

from . import csharp

_CREATE = re.compile(r"(?:\b(\w+)\s*\.\s*)?\bCreate(Child)?Permission\s*\(")
_ASSIGN = re.compile(r"\b(?:var|Permission)\s+(\w+)\s*=\s*(?:\w+\s*\.\s*)?Create(?:Child)?Permission\s*\(")
PERMISSION_CLASS = re.compile(r"(Permissions|PermissionNames)$")
ROLE_CLASS = re.compile(r"(RoleConstants|RoleNames)$")


def _localizable(arg: dict) -> str:
    """new FixedLocalizableString("x") / L("x") / "x" -> x; anything else -> ''."""
    if "literal" in arg:
        return arg["literal"]
    m = re.search(r'\(\s*@?"((?:[^"\\]|\\.|"")*)"', arg.get("expr", ""))
    return m.group(1).replace('\\"', '"').replace('""', '"') if m else ""


def _add(rows: dict, key: str, item: dict, source: dict) -> None:
    row = rows.setdefault(key, {**item, "sources": []})
    for k, v in item.items():
        if v and not row.get(k):
            row[k] = v
    if source not in row["sources"]:
        row["sources"].append(source)


def extract(ctx) -> dict:
    perms: dict = {}
    roles: dict = {}
    for f in ctx.files:
        for t in f.types:
            # constants in an AuthorizationProvider are read through its CreatePermission calls below
            is_perm = PERMISSION_CLASS.search(t.name) and "AuthorizationProvider" not in t.bases
            is_role = ROLE_CLASS.search(t.name)
            if not (is_perm or is_role) or t.kind not in ("class", "interface", "struct"):
                continue
            for m in f.members(t):
                if m.kind != "field" or "const" not in m.modifiers or not m.return_type.endswith("string"):
                    continue
                value = ctx.consts.resolve(m.name, t.name)
                if not value:
                    continue
                src = {"kind": "constant", "file": f.rel, "constant": f"{t.name}.{m.name}"}
                if is_perm or m.name.endswith("Permission"):
                    _add(perms, value, {"name": value, "label": "", "description": m.doc, "parent": ""}, src)
                else:
                    _add(roles, value, {"name": value, "summary": m.doc}, src)
        variables: dict = {}
        for m in _ASSIGN.finditer(f.masked):
            p_open = f.masked.find("(", m.end() - 1)
            args = csharp.split_top(f.masked, p_open + 1, csharp.match_close(f.masked, p_open, "(", ")"))
            if args:
                scope = f.type_at(m.start())
                variables[m.group(1)] = ctx.consts.resolve(f.text[args[0][0]:args[0][1]], scope.name if scope else "")
        for m in _CREATE.finditer(f.masked):
            scope = f.type_at(m.start())
            p_open = m.end() - 1
            spans = csharp.split_top(f.masked, p_open + 1, csharp.match_close(f.masked, p_open, "(", ")"))
            args = [csharp.parse_arg(f.text, f.masked, a, b) for a, b in spans]
            positional = [a for a in args if "name" not in a]
            named = {a["name"]: a["value"] for a in args if "name" in a}
            name_arg = named.get("name") or (positional[0] if positional else None)
            if not name_arg:
                continue
            name = name_arg.get("literal") or ctx.consts.resolve(name_arg.get("expr", ""), scope.name if scope else "")
            if not name:
                continue
            label = named.get("displayName") or (positional[1] if len(positional) > 1 else {})
            desc = named.get("description") or (positional[2] if len(positional) > 2 else {})
            parent = variables.get(m.group(1) or "", "") if m.group(2) else ""
            _add(perms, name, {"name": name, "label": _localizable(label), "description": _localizable(desc),
                               "parent": parent or ""},
                 {"kind": "authorization-provider", "file": f.rel,
                  "constant": name_arg.get("expr", "") if "expr" in name_arg else ""})
    return {"permissions": sorted(perms.values(), key=lambda r: r["name"].lower()),
            "roles": sorted(roles.values(), key=lambda r: r["name"].lower())}
