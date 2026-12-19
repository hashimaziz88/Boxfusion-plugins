"""Observations: typed records of what happened in a session (discovery, decision, bugfix, feature, refactor, change,
gotcha), produced by the same single extraction call as the candidate notes.

They are accepted, generated vault notes of type `observation` under projects/<project>/observations/, with source
`session:<id>`. Generated notes never enter the per-prompt recall, the session brief lists only session, decision,
rule, gotcha and module how-to notes, and `observation` is not in `share.NOTE_TYPES`, so they never leave the machine. They are
searchable like any accepted note. Used by session_extract (parse + build), `shmem observations` and the viewer.
"""
from __future__ import annotations

import json

from .vault import Note, stable_id

TYPES = ("discovery", "decision", "bugfix", "feature", "refactor", "change", "gotcha")
MAX_PER_SESSION = 12
MAX_TITLE = 120
MAX_NARRATIVE = 600
MAX_FILES = 12
MAX_FACTS = 6
MAX_ITEM = 200
SECTION = "\n\n## "  # the narrative is one paragraph; Facts and Files follow as sections of the body


def _flat(value, limit: int) -> str:
    s = " ".join(str(value or "").split())
    return s if len(s) <= limit else s[:limit - 3] + "..."


def _strings(value, count: int) -> list[str]:
    if not isinstance(value, list):
        return []
    out = [_flat(v, MAX_ITEM) for v in value if isinstance(v, (str, int, float)) and str(v).strip()]
    return list(dict.fromkeys(out))[:count]


def parse(data: dict) -> list[dict]:
    """The valid observations of one model reply. A reply with no `observations` key yields []."""
    raw = data.get("observations") if isinstance(data, dict) else None
    out = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type", "")).strip().lower()
        title = _flat(item.get("title"), MAX_TITLE)
        if kind not in TYPES or not title:
            continue
        out.append({"type": kind, "title": title, "narrative": _flat(item.get("narrative"), MAX_NARRATIVE),
                    "files": _strings(item.get("files"), MAX_FILES), "facts": _strings(item.get("facts"), MAX_FACTS)})
        if len(out) >= MAX_PER_SESSION:
            break
    return out


def session_note_id(session: str) -> str:
    return stable_id("session", session)  # the id session_extract gives the session summary note


def to_note(item: dict, session: str, project: str, day: str, seq: int) -> Note:
    body = item["narrative"] or item["title"]
    if item["facts"]:
        body += SECTION + "Facts\n\n" + "\n".join(f"- {f}" for f in item["facts"])
    if item["files"]:
        body += SECTION + "Files\n\n" + "\n".join(f"- `{f}`" for f in item["files"])
    sid_note = session_note_id(session)
    body += f"\n\nSession: [[{sid_note}]]"
    return Note(type="observation", title=item["title"], body=body, id=stable_id("obs", session, str(seq), item["title"]),
                project=project, status="accepted", scope="personal", source=f"session:{session}", generated=True,
                extra={"kind": item["type"], "files": item["files"], "facts": item["facts"], "session": session,
                       "session_note": sid_note, "day": day, "seq": seq})


# ---------- reading ----------
def rows(index, project: str | None = None, kind: str | None = None) -> list[dict]:
    """Every observation (optionally of one project or kind), newest day first, in session order within a day."""
    sql = "SELECT id, title, body, project, source, created, path, extra FROM notes WHERE type='observation'"
    args: list = []
    if project:
        sql += " AND project=?"
        args.append(project)
    out = []
    for r in index.conn.execute(sql, args).fetchall():
        try:
            x = json.loads(r["extra"] or "{}")
        except ValueError:
            x = {}
        if kind and x.get("kind") != kind:
            continue
        session = str(x.get("session") or r["source"].removeprefix("session:"))
        out.append({"id": r["id"], "project": r["project"], "kind": str(x.get("kind", "")), "title": r["title"],
                    "narrative": r["body"].split(SECTION, 1)[0].strip(), "files": _list(x.get("files")),
                    "facts": _list(x.get("facts")), "session": session,
                    "session_note": str(x.get("session_note") or session_note_id(session)),
                    "day": str(x.get("day") or r["created"][:10]), "seq": _int(x.get("seq")),
                    "created": r["created"], "path": r["path"]})
    started: dict = {}  # a session sorts by when its first observation was written, its items by sequence
    for o in out:
        started[o["session"]] = min(started.get(o["session"], o["created"]), o["created"])
    out.sort(key=lambda o: o["seq"])
    out.sort(key=lambda o: (o["day"], started[o["session"]], o["session"]), reverse=True)
    return out


def _list(v) -> list:
    if isinstance(v, list):
        return [str(x) for x in v]
    return [v] if isinstance(v, str) and v else []


def _int(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def timeline(items: list[dict]) -> list[dict]:
    """[{project, days: [{day, sessions: [{session, session_note, items}]}]}], keeping the order of `rows`."""
    projects: dict = {}
    for o in items:
        days = projects.setdefault(o["project"], {})
        sessions = days.setdefault(o["day"], {})
        s = sessions.setdefault(o["session"], {"session": o["session"], "session_note": o["session_note"], "items": []})
        s["items"].append(o)
    return [{"project": p, "days": [{"day": d, "sessions": list(ss.values())} for d, ss in days.items()]}
            for p, days in sorted(projects.items())]


def view_payload(index) -> list[dict]:
    """What the viewer embeds: the flat list; the page groups it by project, day and session itself."""
    return [{k: o[k] for k in ("id", "project", "kind", "title", "narrative", "files", "facts", "session",
                               "session_note", "day", "seq", "path")} for o in rows(index)]


# ---------- `shmem observations` ----------
def run(args) -> int:
    from . import config
    from .api import Engine
    s = config.load(vault_override=getattr(args, "vault", None))
    config.require_vault(settings=s)
    with Engine(s.vault_path) as eng:
        eng.ensure_index()
        items = rows(eng.index, getattr(args, "project", None), getattr(args, "type", None))
    if getattr(args, "json", False):
        print(json.dumps(timeline(items), indent=2, ensure_ascii=False))
        return 0
    if not items:
        print("No observations yet. They are written by the session extraction (SessionEnd) when memory is on.")
        return 0
    for p in timeline(items):
        print(p["project"])
        for d in p["days"]:
            for sess in d["sessions"]:
                print(f"  {d['day']}  session {sess['session'][:8]}  (summary note {sess['session_note']})")
                for o in sess["items"]:
                    files = f"  [{', '.join(o['files'][:4])}{' ...' if len(o['files']) > 4 else ''}]" if o["files"] else ""
                    print(f"    {o['kind']:<9} {o['title']}{files}")
    return 0
