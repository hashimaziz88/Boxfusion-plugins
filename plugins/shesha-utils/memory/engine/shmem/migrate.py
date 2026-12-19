"""`shmem migrate`: bring existing material into the vault. Re-runnable; never deletes or edits the originals.

Reads (never writes): an older markdown vault, the project-dictionary data (~/.claude/project-dictionary/<project>/
and each repo's dictionary/ folder), the script catalogue index, and navigation rules through masked_list.py only.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from . import config
from .api import Engine
from .vault import Note, safe_name, stable_id

FOLDER_TYPES = {"decisions": "decision", "rules": "rule", "gotchas": "gotcha", "how-to": "how-to", "howto": "how-to",
                "entities": "entity", "sessions": "session", "environments": "environment"}
NAV_SAFE_FIELDS = ("site", "role", "page", "scope", "accessMode")


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


class _Counter:
    def __init__(self, eng: Engine):
        self.eng, self.notes, self.changed = eng, 0, 0

    def note(self, n: Note) -> Note:
        before = n.id and self.eng.vault.locate(n.id)
        old = self.eng.vault.read(before).updated if before else None
        out = self.eng.write_note(n)
        self.notes += 1
        if old is None or out.updated != old:
            self.changed += 1
        return out


def _entity_note(project: str, e: dict) -> Note:
    props = e.get("properties", [])
    rows = ["| Property | Type | Required | Notes |", "|---|---|---|---|"]
    for p in props:
        t = p.get("type", "") + ("[]" if p.get("collection") else "")
        rows.append(f"| {p.get('name','')} | {t} | {'no' if p.get('nullable') else 'yes'} | "
                    f"{(p.get('doc') or '').replace('|', '/')}{' ' + ', '.join(p.get('limits', [])) if p.get('limits') else ''} |")
    body = (f"{e.get('summary') or ''}\n\nBase: `{e.get('base','')}`  \nFile: `{e.get('file','')}`  \n"
            f"Table: `{e.get('table') or 'default'}`\n\n" + "\n".join(rows)).lstrip("\n")  # a note reads back without
    # leading blank lines, so keeping them would rewrite the note (and its `updated`) on every migrate
    module = e.get("module") or ""
    return Note(type="entity", title=e["name"], body=body, id=stable_id("entity", project, module, e["name"]),
                project=project, modules=[module] if module else [], status="accepted", scope="personal",
                source=f"dictionary:{project}", generated=True,
                extra={"class_name": e["name"], "table_name": e.get("table", ""), "property_count": len(props)})


NO_CRUD_FLAG = "no generic CRUD endpoints"


def entity_row(e: dict, previous: dict | None = None) -> dict:
    """The one mapping from a project-dictionary entity to an _entities.json row.

    has_crud_api is false only when the dictionary says the generic CRUD endpoints are off; Shesha generates them for
    Entity-derived classes by default, with or without an [Entity] attribute. full_namespace is filled by
    `shmem source refresh` and carried forward here, because this rewrites the file wholesale."""
    flags = list(e.get("flags", []))
    module = e.get("module", "")
    row = {"class_name": e["name"], "namespace": module, "module": module, "table_name": e.get("table", ""),
           "file": e.get("file", ""), "summary": e.get("summary", ""), "friendly_name": e.get("friendlyName", ""),
           "kind": e.get("kind", ""), "base": e.get("base", ""), "flags": flags,
           "links_to": [{"entity": l.get("entity", ""), "via": l.get("via", ""), "many": bool(l.get("many"))}
                        for l in e.get("linksTo", [])],
           "has_crud_api": NO_CRUD_FLAG not in flags,
           "full_namespace": (previous or {}).get("full_namespace", ""),
           "properties": [{"name": p.get("name"), "type": p.get("type"), "collection": p.get("collection", False),
                           "nullable": p.get("nullable", False), "kind": p.get("kind", ""), "doc": p.get("doc", "")}
                          for p in e.get("properties", [])]}
    return row


def _import_dictionary(eng: Engine, ctr: _Counter, project: str, folder: Path, shared: bool) -> None:
    entities = _read_json(folder / "entities.json", [])
    for e in entities:
        n = _entity_note(project, e)
        if shared:
            n.scope = "shared"
        ctr.note(n)
    if entities:
        rel = f"projects/{safe_name(project)}/_entities.json"
        previous = {r.get("class_name"): r for r in _read_json(eng.vault.root / rel, {}).get("entities", [])}
        eng.vault.write_json(rel, {"project": project,
                                   "entities": [entity_row(e, previous.get(e["name"])) for e in entities]})
    for r in _read_json(folder / "rules.json", []):
        title = r.get("title") or r.get("text", "")[:60]
        ctr.note(Note(type="rule", title=title, body=r.get("text", ""), id=stable_id("rule", project, title),
                      project=project, status="accepted", scope="shared" if shared else "personal",
                      source=r.get("source") or f"dictionary:{project}",
                      extra={"entities": r.get("entities", [])} if r.get("entities") else {}))
    for l in _read_json(folder / "links.json", []):
        title = l.get("title", "Link")
        ctr.note(Note(type="how-to", title=title, body=f"{l.get('note','')}\n\n{l.get('url','')}".strip(),
                      id=stable_id("link", project, title), project=project, status="accepted",
                      source=f"dictionary:{project}"))
    reflists = _read_json(folder / "reflists.json", [])
    if reflists:
        eng.vault.write_json(f"projects/{safe_name(project)}/_reflists.json", {"project": project, "reflists": reflists})
    jobs = _read_json(folder / "jobs.json", [])
    if jobs:
        eng.vault.write_json(f"projects/{safe_name(project)}/_jobs.json", {"project": project, "jobs": jobs})


def _import_scripts(eng: Engine, ctr: _Counter, home: Path) -> None:
    data = _read_json(home / ".claude" / "script-vault" / "index.json", {})
    for project, envs in (data.get("projects") or {}).items():
        scripts = []
        if not isinstance(envs, dict):
            continue
        for env, e in envs.items():
            if not isinstance(e, dict):
                continue
            ctr.note(Note(type="environment", title=f"{project} {env}", body=f"URL: {e.get('url', '')}\n\n{e.get('notes', '')}".strip(),
                          id=stable_id("env", project, env), project=project, status="accepted",
                          source="script-vault", extra={"environment": env, "url": e.get("url", "")}))
            items = e.get("scripts") or {}
            pairs = items.items() if isinstance(items, dict) else [(s.get("name", ""), s) for s in items if isinstance(s, dict)]
            for name, s in pairs:
                scripts.append({"environment": env, "name": name, "description": s.get("description", ""),
                                "risk": s.get("risk", "read-only")})
        if scripts:
            eng.vault.write_json(f"projects/{safe_name(project)}/_scripts.json", {"project": project, "scripts": scripts})


def parse_navigation(masked_output: str) -> list[dict]:
    """Lines look like `rule <name> {json}`. Keep name, site, role, page, scope, accessMode only: no usernames,
    passwords, login steps or URLs with credentials ever reach the vault."""
    out = []
    for line in masked_output.splitlines():
        if not line.startswith("rule "):
            continue
        try:
            _, name, raw = line.split(" ", 2)
            rule = json.loads(raw)
        except ValueError:
            continue
        item = {"name": name}
        item.update({k: rule[k] for k in NAV_SAFE_FIELDS if k in rule})
        out.append(item)
    return out


def _find_masked_list(home: Path) -> Path | None:
    roots = []
    if os.environ.get("CLAUDE_PLUGIN_ROOT"):
        roots.append(Path(os.environ["CLAUDE_PLUGIN_ROOT"]) / "skills" / "navigation" / "scripts")
    roots.append(Path(__file__).resolve().parents[3] / "skills" / "navigation" / "scripts")
    roots.append(home / ".claude" / "skills" / "navigation" / "scripts")
    return next((r / "masked_list.py" for r in roots if (r / "masked_list.py").exists()), None)


def _import_navigation(eng: Engine, home: Path) -> int:
    script = _find_masked_list(home)
    if script is None:
        return 0
    try:
        res = subprocess.run([sys.executable, str(script)], cwd=str(script.parent), capture_output=True, text=True,
                             timeout=20)
    except (OSError, subprocess.SubprocessError):
        return 0
    rules = parse_navigation(res.stdout)
    by_project: dict[str, list] = {}
    for r in rules:
        by_project.setdefault(safe_name((r.get("scope") or "general").split("/")[0]), []).append(r)
    for project, items in by_project.items():
        eng.vault.write_json(f"projects/{project}/_navigation.json", {"project": project, "rules": items})
    return len(rules)


def _import_markdown_vault(ctr: _Counter, src: Path) -> None:
    for p in sorted(src.rglob("*.md")):
        if ".obsidian" in p.parts or ".trash" in p.parts:
            continue
        rel = p.relative_to(src).as_posix()
        text = p.read_text(encoding="utf-8", errors="replace")
        if text.startswith("---"):
            n = Note.from_text(text)
            if n.type and n.title:
                n.id = n.id or stable_id("mig", rel)
                n.status, n.source = "inbox", n.source or f"migrated:{rel}"
                ctr.note(n)
                continue
        lines = text.splitlines()
        title = p.stem
        if lines and lines[0].startswith("# "):
            title = lines[0][2:].strip()
        ntype = next((FOLDER_TYPES[part.lower()] for part in p.relative_to(src).parts[:-1]
                      if part.lower() in FOLDER_TYPES), "how-to")
        ctr.note(Note(type=ntype, title=title, body=text, id=stable_id("mig", rel), status="inbox",
                      source=f"migrated:{rel}"))


def migrate(eng: Engine, home: Path | None = None, source_vault: Path | None = None,
            repos: list | None = None) -> dict:
    home = home or Path.home()
    ctr = _Counter(eng)
    eng.vault.init()
    dict_root = home / ".claude" / "project-dictionary"
    if dict_root.is_dir():
        for d in sorted(p for p in dict_root.iterdir() if p.is_dir()):
            _import_dictionary(eng, ctr, d.name.lower(), d, shared=False)
    for repo in repos or []:
        folder = Path(repo) / "dictionary"
        if folder.is_dir():
            _import_dictionary(eng, ctr, Path(repo).name.lower(), folder, shared=True)
    _import_scripts(eng, ctr, home)
    nav = _import_navigation(eng, home)
    if source_vault and Path(source_vault).is_dir():
        _import_markdown_vault(ctr, Path(source_vault))
    eng.index.rebuild()
    return {"notes": ctr.notes, "changed": ctr.changed, "navigation_rules": nav}


def run(args) -> int:
    s = config.load(vault_override=args.vault)
    config.require_vault(settings=s)
    src = args.source_vault
    if not src:
        cfg = _read_json(Path.home() / ".claude" / "memory_config.json", {})
        src = cfg.get("vault_path")
    if args.dry_run:
        print("dry run: would import dictionary data, script catalogue, navigation rules and notes from", src or "(no older vault)")
        return 0
    with Engine(s.vault_path) as eng:
        stats = migrate(eng, source_vault=Path(src) if src else None, repos=getattr(args, "repo", None))
    print(json.dumps(stats))
    return 0
