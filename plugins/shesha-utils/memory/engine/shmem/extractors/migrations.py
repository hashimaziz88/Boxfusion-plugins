"""FluentMigrator migrations as a timeline, plus a per-table rollup mapped to entities through each assembly's TablePrefix.

Only classes with a [Migration(n)] attribute count. Table names come from string literals (or constants that resolve
to one) in Create/Alter/Delete.Table, OnTable and FromTable; a name built in code is counted in dynamic_tables, never
guessed. Execute.Sql text and every other string argument are never stored.
"""
from __future__ import annotations

import re
from datetime import datetime

from . import csharp

WORK_ITEM = re.compile(r"(?:\b(?:WI|PBI|story|bug)\s*#?\s*|#)(\d{5,6})\b", re.I)
_TABLE_CALL = re.compile(r"(?:\b(Create|Alter|Delete)\s*\.\s*Table|\.\s*(OnTable|FromTable))\s*\(")
_COUNTS = {"add_column": re.compile(r"\.\s*Add\w*Column\s*\(|\bCreate\s*\.\s*Column\s*\("),
           "add_fk": re.compile(r"\.\s*ForeignKey\s*\(|\.\s*AddForeignKeyColumn\s*\("),
           "sql": re.compile(r"\bExecute\s*\.\s*(?:Sql|WithConnection|EmbeddedScript|Script)\s*\(")}


def _timestamp(number: str) -> str:
    if re.fullmatch(r"\d{14}", number):
        try:
            datetime.strptime(number, "%Y%m%d%H%M%S")
            return number
        except ValueError:
            return ""
    return ""


def _ops(ctx, f, t) -> dict:
    s, e = t.body_span
    ops = {"create_table": [], "alter_table": [], "delete_table": [], "add_column": 0, "add_fk": 0, "sql": 0,
           "dynamic_tables": 0}
    for m in _TABLE_CALL.finditer(f.masked, s, e):
        kind = {"Create": "create_table", "Delete": "delete_table"}.get(m.group(1) or "", "alter_table")
        p_open = m.end() - 1
        args = csharp.split_top(f.masked, p_open + 1, csharp.match_close(f.masked, p_open, "(", ")"))
        name = None
        if args:
            arg = csharp.parse_arg(f.text, f.masked, *args[0])
            name = arg.get("literal") or (ctx.consts.resolve(arg.get("expr", ""), t.name) if "expr" in arg else None)
        if not name or not re.fullmatch(r"[\w.\-]+", name):
            ops["dynamic_tables"] += 1
            continue
        if name not in ops[kind]:
            ops[kind].append(name)
    for key, rx in _COUNTS.items():
        ops[key] = len(rx.findall(f.masked, s, e))
    return ops


def _plural_forms(cls: str) -> set:
    forms = {cls + "s", cls + "es", cls}
    if cls.endswith("y") and len(cls) > 1 and cls[-2].lower() not in "aeiou":
        forms.add(cls[:-1] + "ies")
    return {x.lower() for x in forms}


def _entity_for(table: str, prefix: str, entities: dict) -> tuple[str, str]:
    low = table.lower().split(".")[-1]
    for name, row in entities.items():
        if (row.get("table_name") or "").lower() == low:
            return name, "table_name"
    if prefix and low.startswith(prefix.lower()):
        rest = low[len(prefix):]
        for name in sorted(entities):
            if rest in _plural_forms(name):
                return name, "prefix-plural"
    return "", "none"


def extract(ctx) -> dict:
    rows = []
    for f in ctx.migration_files:
        for t in f.types:
            attr = next((a for a in t.attrs if a["name"] == "Migration"), None)
            if attr is None or t.kind != "class":
                continue
            first = next((a for a in attr.get("args", []) if "name" not in a), {})
            number = str(first.get("literal") or first.get("expr") or "").rstrip("Ll").strip()
            summary = t.doc[:400]
            rows.append({"number": number, "timestamp": _timestamp(number), "class": t.name, "file": f.rel,
                         "assembly": f.assembly, "summary": summary,
                         "work_items": sorted(set(WORK_ITEM.findall(summary))), "ops": _ops(ctx, f, t)})
    rows.sort(key=lambda r: (int(r["number"]) if r["number"].isdigit() else 0, r["class"]))
    tables: dict = {}
    for r in rows:
        for kind in ("create_table", "alter_table", "delete_table"):
            for name in r["ops"][kind]:
                tb = tables.setdefault(name.lower(), {"table": name, "assembly": r["assembly"], "created_in": "",
                                                      "last_altered_in": "", "migrations": []})
                if kind == "create_table" and not tb["created_in"]:
                    tb["created_in"] = r["number"]
                if kind == "alter_table":
                    tb["last_altered_in"] = r["number"]
                if r["number"] not in tb["migrations"]:
                    tb["migrations"].append(r["number"])
    out = []
    for tb in sorted(tables.values(), key=lambda x: x["table"].lower()):
        prefix = ctx.assemblies.get(tb["assembly"], {}).get("table_prefix", "")
        entity, match = _entity_for(tb["table"], prefix, ctx.entities)
        out.append({"table": tb["table"], "entity": entity, "entity_match": match, "created_in": tb["created_in"],
                    "last_altered_in": tb["last_altered_in"], "migrations": len(tb["migrations"])})
    return {"migrations": rows, "tables": out}
