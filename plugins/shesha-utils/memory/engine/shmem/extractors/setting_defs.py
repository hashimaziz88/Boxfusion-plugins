"""Shesha setting definitions: [Setting(...)] members of ISettingAccessors interfaces, with [Display] and [Category].

Names, labels, the value type and the names of its fields only. Default values (WithDefaultValue), appsettings files
and stored setting values are never read.
"""
from __future__ import annotations

import re


def _named(attr: dict, key: str):
    for a in attr.get("args", []):
        if a.get("name") == key:
            v = a["value"]
            return v.get("literal", v.get("expr", ""))
    return None


def _first_literal(attr: dict) -> str:
    for a in attr.get("args", []):
        if "name" not in a and "literal" in a:
            return a["literal"]
    return ""


def _value_fields(ctx, type_name: str, namespace: str) -> list:
    hit = ctx.find_class(type_name, namespace)
    if hit is None:
        return []
    f, t = hit
    return [m.name for m in f.members(t) if m.kind == "property" and "public" in m.modifiers and "static" not in m.modifiers]


def extract(ctx) -> dict:
    rows = []
    for f in ctx.files:
        for t in f.types:
            if t.kind != "interface" or "ISettingAccessors" not in t.bases:
                continue
            category = next((_first_literal(a) for a in t.attrs if a["name"] == "Category"), "")
            for m in f.members(t):
                setting = next((a for a in m.attrs if a["name"] == "Setting"), None)
                if setting is None:
                    continue
                positional = [a for a in setting.get("args", []) if "name" not in a]
                name = ""
                if positional:
                    name = positional[0].get("literal") or ctx.consts.resolve(positional[0].get("expr", ""), t.name) or ""
                display = next((a for a in m.attrs if a["name"] == "Display"), {})
                vm = re.search(r"ISettingAccessor\s*<\s*([\w.]+)", m.return_type)
                value_type = vm.group(1).split(".")[-1] if vm else re.sub(r"\s+", " ", m.return_type)
                client = _named(setting, "IsClientSpecific")
                rows.append({"name": name, "accessor": m.name, "interface": t.name, "category": category,
                             "display_name": _named(display, "Name") or "", "description": _named(display, "Description") or "",
                             "value_type": value_type,
                             "value_fields": _value_fields(ctx, value_type, t.namespace) if vm else [],
                             "editor_form": _named(setting, "EditorFormName") or "",
                             "client_specific": str(client).lower() == "true", "file": f.rel})
    rows.sort(key=lambda r: (r["name"], r["accessor"]))
    return {"setting_defs": rows}
