"""Project <-> module graph and note links, read from the index. Also writes the generated structure notes."""
from __future__ import annotations

import json
import re
from collections import Counter

from .index import Index
from .vault import Note, Vault, stable_id

GENERATED_SOURCE = "extractor:graph"


def norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def known_modules(index: Index) -> list[str]:
    rows = index.conn.execute(
        "SELECT module FROM pins UNION SELECT module FROM inventory UNION SELECT module FROM note_modules "
        "ORDER BY 1").fetchall()
    return [r[0] for r in rows if r[0]]


def resolve_module(index: Index, name: str) -> str | None:
    """'Service Management' -> 'Boxfusion.ServiceManagement'. Exact (normalised), then suffix, then contains."""
    target = norm(name)
    if not target:
        return None
    mods = known_modules(index)
    for test in (lambda m: norm(m) == target, lambda m: norm(m).endswith(target), lambda m: target in norm(m)):
        hits = sorted((m for m in mods if test(m)), key=lambda m: (len(m), m))
        if hits:
            return hits[0]
    return None


def inventory_counts(index: Index, module: str) -> dict:
    """What a module's packages ship: total entries and unique (type, name) per item type."""
    rows = index.conn.execute(
        "SELECT item_type, name, COUNT(*) AS c FROM inventory WHERE module=? GROUP BY item_type, name", (module,)
    ).fetchall()
    total, unique = Counter(), Counter()
    for r in rows:
        total[r["item_type"]] += r["c"]
        unique[r["item_type"]] += 1
    return {"entries": dict(sorted(total.items())), "unique": dict(sorted(unique.items()))}


def module_packages(index: Index, module: str) -> list[dict]:
    rows = index.conn.execute(
        "SELECT DISTINCT package_id, package_version FROM inventory WHERE module=? ORDER BY 1,2", (module,)).fetchall()
    return [dict(r) for r in rows]


def overwrite_risks(index: Index, module: str | None = None) -> list[dict]:
    sql = "SELECT * FROM inventory WHERE overwrite_risk=1"
    args: tuple = ()
    if module:
        sql += " AND module=?"
        args = (module,)
    return [dict(r) for r in index.conn.execute(sql + " ORDER BY module, item_type, name", args).fetchall()]


def module_notes(index: Index, module: str, types=("rule", "gotcha", "how-to", "decision"), limit=20) -> list[dict]:
    marks = ",".join("?" * len(types))
    rows = index.conn.execute(
        "SELECT n.id, n.title, n.type, n.source, n.updated FROM notes n JOIN note_modules m ON m.id=n.id "
        f"WHERE m.module=? AND n.status='accepted' AND n.generated=0 AND n.type IN ({marks}) "
        "ORDER BY n.updated DESC, n.id LIMIT ?", (module, *types, limit)).fetchall()
    return [dict(r) for r in rows]


def module_context(index: Index, name: str) -> dict | None:
    module = resolve_module(index, name)
    if module is None:
        return None
    return {"module": module, "packages": module_packages(index, module),
            "counts": inventory_counts(index, module),
            "used_by": [{"project": p["project"], "version": p["version"], "package_id": p["package_id"]}
                        for p in index.projects_using(module)],
            "overwrite_risks": len(overwrite_risks(index, module)),
            "notes": module_notes(index, module)}


def project_notes(index: Index, project: str, type: str, limit=10, status="accepted") -> list[dict]:
    rows = index.conn.execute(
        "SELECT id, title, type, source, updated, extra FROM notes WHERE project=? AND type=? AND status=? "
        "AND generated=0 ORDER BY updated DESC, id LIMIT ?", (project, type, status, limit)).fetchall()
    return [dict(r) for r in rows]


def project_context(index: Index, project: str) -> dict:
    pins = index.pins_for_project(project)
    for p in pins:
        p["counts"] = inventory_counts(index, p["module"])["unique"]
    rows = index.conn.execute(
        "SELECT id, title, body, updated FROM notes WHERE project=? AND type='session' AND status='accepted' "
        "ORDER BY updated DESC, id LIMIT 1", (project,)).fetchall()
    open_decisions = [d for d in project_notes(index, project, "decision", limit=25)
                      if '"state": "open"' in (d.get("extra") or "")]
    return {"project": project, "modules": pins,
            "last_session": dict(rows[0]) if rows else None,
            "open_decisions": open_decisions,
            "rules": project_notes(index, project, "rule"),
            "gotchas": project_notes(index, project, "gotcha")}


def neighbors(index: Index, note_id: str, limit: int = 20) -> list[dict]:
    """Notes linked by wikilink (either direction) or sharing a module with the given note."""
    c = index.conn
    titles = {r["id"]: r for r in c.execute("SELECT id, title, type FROM notes")}
    by_title = {}
    for i, r in titles.items():
        by_title.setdefault(r["title"].lower(), i)
        by_title.setdefault(i.lower(), i)
    out: dict[str, str] = {}
    for r in c.execute("SELECT target FROM links WHERE src=?", (note_id,)):
        tid = by_title.get(r["target"].lower())
        if tid and tid != note_id:
            out.setdefault(tid, "links to")
    me = titles.get(note_id)
    if me:
        for r in c.execute("SELECT src FROM links WHERE lower(target) IN (?, ?)", (me["title"].lower(), note_id.lower())):
            if r["src"] != note_id:
                out.setdefault(r["src"], "linked from")
    for r in c.execute("SELECT DISTINCT m2.id FROM note_modules m1 JOIN note_modules m2 ON m1.module=m2.module "
                       "JOIN notes n ON n.id=m2.id WHERE m1.id=? AND m2.id!=? AND n.status='accepted' "
                       "AND n.generated=0 ORDER BY m2.id", (note_id, note_id)):
        out.setdefault(r["id"], "shares module")
    return [{"id": i, "title": titles[i]["title"], "type": titles[i]["type"], "relation": rel}
            for i, rel in sorted(out.items())[:limit] if i in titles]


def list_projects(index: Index) -> list[dict]:
    rows = index.conn.execute(
        "SELECT project, COUNT(*) AS notes, SUM(status='inbox') AS inbox FROM notes WHERE project!='' "
        "GROUP BY project UNION SELECT project, 0, 0 FROM pins WHERE project NOT IN "
        "(SELECT project FROM notes WHERE project!='') GROUP BY project ORDER BY 1").fetchall()
    return [{"project": r["project"], "notes": r["notes"], "inbox": r["inbox"] or 0,
             "modules": len(index.pins_for_project(r["project"]))} for r in rows]


FORM_MATCH_RANK = {"namespace": 0, "class-name": 1, "framework": 2}


def entity_forms(index: Index, project: str, entity: str, limit: int = 50) -> list[dict]:
    """Forms bound to an entity through their model type, from the modules the project gets at the version it uses
    and its own code modules. 'namespace' matches are exact; 'class-name' matches the last segment only."""
    rows = [dict(r) for r in index.conn.execute(
        "SELECT module, form, label, package_version, model_type, match FROM entity_forms WHERE project=? AND entity=?",
        (project, entity))]
    rows.sort(key=lambda r: (FORM_MATCH_RANK.get(r["match"], 9), r["module"], r["form"]))
    return rows[:limit]


def entity_context(index: Index, project: str, entity: str) -> dict:
    """What the source facts say about one entity: services that use it, their endpoint count, validators, the
    migrations that create or alter its table, settings linked to it, and its forms."""
    c = index.conn
    links = c.execute("SELECT src_kind, src, rel FROM code_links WHERE project=? AND dst_kind='entity' AND dst=?",
                      (project, entity)).fetchall()
    services = sorted({r["src"] for r in links if r["rel"] == "uses"})
    endpoint_count = 0
    if services:
        marks = ",".join("?" * len(services))
        endpoint_count = c.execute(f"SELECT COUNT(*) FROM code_items WHERE project=? AND kind='endpoint' AND parent IN ({marks})",
                                   (project, *services)).fetchone()[0]
    migs = sorted({r["src"] for r in links if r["rel"] in ("creates", "alters")})
    numbers = []
    if migs:
        marks = ",".join("?" * len(migs))
        for r in c.execute(f"SELECT name, data FROM code_items WHERE project=? AND kind='migration' AND name IN ({marks})",
                           (project, *migs)):
            numbers.append((str(json.loads(r["data"] or "{}").get("number", "")), r["name"]))
    numbers.sort(key=lambda x: (int(x[0]) if x[0].isdigit() else 0, x[1]))
    return {"services": services, "endpoint_count": endpoint_count,
            "validators": sorted({r["src"] for r in links if r["rel"] == "validates"}),
            "migrations": {"count": len(numbers), "first": numbers[0][1] if numbers else "",
                           "last": numbers[-1][1] if numbers else ""},
            "settings": sorted({r["src"] for r in links if r["src_kind"] == "setting"}),
            "forms": entity_forms(index, project, entity)}


# ---------- generated structure notes ----------
def _table(rows, header):
    out = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    out += ["| " + " | ".join(str(x) for x in r) + " |" for r in rows]
    return "\n".join(out)


def refresh_structure(vault: Vault, index: Index) -> dict:
    """Write `_project.md` and `_module.md` for every project and module in the graph, plus 00-index.md.
    Generated, accepted on write, idempotent."""
    written = 0
    projects = sorted({p["project"] for p in list_projects(index)})
    for project in projects:
        pins = index.pins_for_project(project)
        rows = [(f"[[{p['module']}]]", p["version"], p["package_id"], p["source"]) for p in pins]
        body = (f"Generated by `shmem graph refresh`. Modules this project depends on, at the version it uses.\n\n"
                + (_table(rows, ["Module", "Version", "Package", "Found in"]) if rows else "No module links recorded yet."))
        vault.write_note(Note(type="project", title=project, body=body, id=stable_id("project", project),
                              project=project, modules=[p["module"] for p in pins], status="accepted",
                              scope="shared", source=GENERATED_SOURCE, generated=True))
        written += 1
    for module in known_modules(index):
        ctx = module_context(index, module)
        if ctx is None:
            continue
        counts = ctx["counts"]
        count_rows = [(t, counts["entries"].get(t, 0), counts["unique"][t]) for t in sorted(counts["unique"])]
        used = [(f"[[{u['project']}]]", u["version"]) for u in ctx["used_by"]]
        body = (f"Generated by `shmem graph refresh`.\n\nPackages: "
                + (", ".join(f"{p['package_id']} {p['package_version']}" for p in ctx["packages"]) or "none read yet")
                + f"\n\nOverwrite risks: {ctx['overwrite_risks']}\n\n## What it brings\n\n"
                + (_table(count_rows, ["Item type", "Entries", "Unique"]) if count_rows else "No inventory yet.")
                + "\n\n## Used by\n\n" + (_table(used, ["Project", "Version"]) if used else "No project links yet."))
        vault.write_note(Note(type="module", title=module, body=body, id=stable_id("module", module),
                              modules=[module], status="accepted", scope="shared", source=GENERATED_SOURCE,
                              generated=True))
        written += 1
    lines = ["# Knowledge vault index", "", "Generated by `shmem graph refresh`. Open in Obsidian or run `shmem view`.",
             "", "## Projects", ""]
    lines += [f"- [[{p['project']}]]: {p['notes']} notes, {p['modules']} modules, {p['inbox']} in inbox"
              for p in list_projects(index)]
    lines += ["", "## Modules", ""] + [f"- [[{m}]]" for m in known_modules(index)]
    vault.root.joinpath("00-index.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"structure_notes": written}
