"""Findings: what in the vault needs a person's attention, in one place.

Used by `shmem findings` (terminal), the viewer's Findings page, and the SessionStart brief's one-line pointer. It only
reads: the vault, the index, the sharing settings and the extraction queue. Acting on a finding is a command the page
shows next to it (`shmem review accept <id>`); the viewer itself never writes anything.
"""
from __future__ import annotations

import json

from . import config, share, term, tokenomics
from .api import Engine
from .vault import walk_key

OVERWRITE_LIMIT = 300  # rows carried into the viewer; the real total is always reported


def inbox_row(n) -> dict:
    """One inbox note as `findings`, the viewer and `shmem review list --json` show it."""
    return {"id": n.id, "title": n.title, "type": n.type, "project": n.project, "source": n.source,
            "created": n.created, "accept": f"shmem review accept {n.id}", "reject": f"shmem review reject {n.id}"}


def _notes(eng: Engine, where: str, params=()) -> list:
    """Notes from the index in vault walk order (the order a file walk would give), as Note objects."""
    rows = eng.index.conn.execute(f"SELECT * FROM notes WHERE {where}", params).fetchall()
    return [eng.index.row_to_note(r) for r in sorted(rows, key=lambda r: walk_key(r["path"]))]


def collect(eng: Engine) -> dict:
    eng.ensure_fresh_index()  # reads the index, so an edit made in Obsidian must be in it first
    c = eng.index.conn

    inbox = [inbox_row(n) for n in sorted(_notes(eng, "status = 'inbox'"), key=lambda x: x.created, reverse=True)]

    total_risks = c.execute("SELECT COUNT(*) FROM inventory WHERE overwrite_risk = 1").fetchone()[0]
    risks = [dict(r) for r in c.execute(
        "SELECT module, package_id, package_version, item_type, name, written_into, risk_note FROM inventory "
        "WHERE overwrite_risk = 1 ORDER BY module, item_type, name LIMIT ?", (OVERWRITE_LIMIT,))]

    versions: dict = {}
    for r in c.execute("SELECT project, module, version FROM pins WHERE version != ''"):
        versions.setdefault(r["module"], {}).setdefault(r["version"], set()).add(r["project"])
    drift = [{"module": m, "versions": [{"version": v, "projects": sorted(ps)} for v, ps in sorted(vs.items())]}
             for m, vs in sorted(versions.items()) if len(vs) > 1]

    cfg = share.load(eng.vault.root)
    shareable = _notes(eng, f"type IN ({','.join('?' * len(share.NOTE_TYPES))})", tuple(share.NOTE_TYPES))
    projects = sorted({n.project for n in shareable if n.project} | set(cfg["projects"]))
    sharing = {"default": bool(cfg["default"]), "requests": cfg["requests"], "projects": []}
    for p in projects:
        plan = share.plan(eng.vault.root, shareable, [p], assume_on=True)
        sharing["projects"].append({
            "project": p, "on": share.enabled(cfg, p), "shareable": sum(plan["would_share"].values()),
            "held_back": plan["held_back"]["blocked_term"] + plan["held_back"]["retracted"],
            "double_check": plan["double_check"][:10], "double_check_total": len(plan["double_check"])})

    from .session_extract import queued_sessions  # lazily: findings.pointer runs in the SessionStart hook
    waiting = [{"sid": q["sid"][:8], "project": q["project"], "queued_at": q["queued_at"]}
               for q in queued_sessions(eng.vault.root)]
    sessions = sorted(_notes(eng, "type = 'session'"), key=lambda n: n.updated, reverse=True)
    extraction = {"queued": len(waiting), "sessions": waiting,
                  "last_session": ({"id": sessions[0].id, "title": sessions[0].title, "updated": sessions[0].updated}
                                   if sessions else None)}

    return {"inbox": inbox, "overwrite_risks": {"total": total_risks, "shown": len(risks), "rows": risks},
            "version_drift": drift, "sharing": sharing, "extraction": extraction,
            "code_authorize_gaps": code_authorize_gaps(c), "tokens": tokens(eng)}


def tokens(eng: Engine) -> dict:
    """Token savings overall, and how many extracted sessions still have no measurement (`shmem tokens backfill`)."""
    rows = eng.index.conn.execute("SELECT source, MAX(discovery_tokens IS NOT NULL) FROM notes "
                                  "WHERE source LIKE 'session:%' GROUP BY source").fetchall()
    return {**tokenomics.report(eng.index)["overall"], "unmeasured_sessions": sum(1 for r in rows if not r[1])}


CODE_GAP_LABEL = "no [AbpAuthorize] in code; runtime PermissionedObject settings may still restrict it"


def code_authorize_gaps(c) -> dict:
    """Endpoints whose code declares no authorization at all (from `shmem source refresh`). A hypothesis to check
    against a running backend's PermissionedObject list, not a verdict. [AbpAllowAnonymous] ones are counted apart."""
    rows, anonymous = [], 0
    for r in c.execute("SELECT project, parent, name, data FROM code_items WHERE kind = 'endpoint' "
                       "ORDER BY project, parent, name"):
        state = (json.loads(r["data"] or "{}").get("authorize") or {}).get("state")
        if state == "anonymous":
            anonymous += 1
        elif state == "none":
            rows.append({"project": r["project"], "service": r["parent"], "endpoint": r["name"]})
    return {"total": len(rows), "shown": min(len(rows), OVERWRITE_LIMIT), "anonymous": anonymous,
            "label": CODE_GAP_LABEL, "rows": rows[:OVERWRITE_LIMIT]}


def attention(inbox: int, queued: int, requests: int = 0) -> list:
    """The one rule for what needs a person: notes waiting for review, sessions waiting for extraction and Hub opt-in
    requests. Overwrite risks, drift and code gaps are information, not a call to act. [(kind, count)], non-zero only."""
    return [(k, n) for k, n in (("inbox", inbox), ("queued", queued), ("requests", requests)) if n]


def needs_attention(data: dict) -> list:
    """`shmem findings --check`: the reasons, worded for a terminal. Empty when nothing needs a person."""
    words = {"inbox": "{} inbox", "queued": "{} queued", "requests": "{} Hub opt-in request(s)"}
    return [words[k].format(n) for k, n in attention(len(data["inbox"]), data["extraction"]["queued"],
                                                     len(data["sharing"]["requests"]))]


def pointer(eng: Engine, project: str) -> str:
    """The line put in the session brief: only what needs a person for this project, and where to look. '' if nothing.
    Index only and project scoped (it runs in the SessionStart hook); the rule is `attention`, the wording is its own."""
    waiting = eng.index.conn.execute("SELECT COUNT(*) FROM notes WHERE status = 'inbox' AND project = ?", (project,)).fetchone()[0]
    from .session_extract import queued_sessions
    queued = len(queued_sessions(eng.vault.root))
    words = {"inbox": "{} note(s) await review", "queued": "{} session(s) queued for extraction"}
    bits = [words[k].format(n) for k, n in attention(waiting, queued)]
    return ("Findings: " + "; ".join(bits) + ". `shmem findings`, or the viewer's Findings page.") if bits else ""


def text(data: dict, limit: int = 8, color: bool = False) -> str:
    limit = max(0, int(limit))  # a negative slice would drop rows from the end and miscount the rest
    def head(line: str, warn: bool = False) -> str:  # a section heading: bold, or a warning colour when it needs you
        return term.paint(line, "warn" if warn else "bold", color)

    out = [head(f"Inbox: {len(data['inbox'])} note(s) waiting for review", bool(data["inbox"]))]
    for n in data["inbox"][:limit]:
        out.append(f"  - [{n['id']}] {n['type']}: {n['title']} ({n['project'] or 'no project'}; source {n['source'] or 'none'})")
        out.append(f"      accept: {n['accept']}   reject: {n['reject']}")
    if len(data["inbox"]) > limit:
        out.append(f"  ... {len(data['inbox']) - limit} more: `shmem review list`")
    r = data["overwrite_risks"]
    out += ["", head(f"Overwrite risks: {r['total']} config item(s) are written into another module or shipped by more than one package", bool(r["total"]))]
    for row in r["rows"][:limit]:
        out.append(f"  - {row['name']} ({row['item_type']}) from {row['package_id']} {row['package_version']} -> {row['written_into']}")
    out += ["", head(f"Version drift: {len(data['version_drift'])} module(s) on different versions across projects", bool(data["version_drift"]))]
    for d in data["version_drift"][:limit]:
        out.append(f"  - {d['module']}: " + "; ".join(f"{v['version']} ({', '.join(v['projects'])})" for v in d["versions"]))
    sh = data["sharing"]
    out += ["", head("Hub sharing (off unless a project is opted in):", bool(sh["requests"]))]
    for p in sh["projects"]:
        extra = f", {p['held_back']} held back, {p['double_check_total']} to double-check" if p["on"] or p["held_back"] or p["double_check_total"] else ""
        out.append(f"  - {p['project']}: {'ON' if p['on'] else 'off'}, {p['shareable']} note(s) shareable{extra}")
    for req in sh["requests"]:
        out.append(f"  - the Hub asked to opt in {req['project']}: only you can confirm (`shmem share on {req['project']}`)")
    gaps = data.get("code_authorize_gaps") or {}
    if gaps.get("total") or gaps.get("anonymous"):
        out += ["", head(f"Code authorization: {gaps['total']} endpoint(s) with {gaps['label']}; "
                         f"{gaps['anonymous']} marked [AbpAllowAnonymous]")]
        for row in gaps["rows"][:limit]:
            out.append(f"  - {row['project']}: {row['service']}.{row['endpoint']}")
    tk = data.get("tokens")
    if tk:
        out += ["", head("Tokens:") + " " + tokenomics.status_text(tk, hint=not tk["unmeasured_sessions"])
                + (f"; {tk['unmeasured_sessions']} extracted session(s) not measured (`shmem tokens backfill`)"
                   if tk["unmeasured_sessions"] else "")]
    ex = data["extraction"]
    out += ["", head(f"Extraction: {ex['queued']} session(s) queued;", bool(ex["queued"])) + " last session note: "
                + (f"{ex['last_session']['title']} ({ex['last_session']['updated']})" if ex["last_session"] else "none")]
    return "\n".join(out)


def run(args) -> int:
    with Engine(config.require_vault(args.vault)) as eng:
        data = collect(eng)
    as_json = getattr(args, "json", False)
    if getattr(args, "check", False):  # for scripts: exit 1 when something needs a person, 0 when nothing does
        reasons = needs_attention(data)
        if as_json:
            print(json.dumps({"needs_attention": reasons}, ensure_ascii=False))
        else:
            print(("Needs you: " + "; ".join(reasons)) if reasons else "Nothing needs you.")
        return term.EXIT_FAIL if reasons else term.EXIT_OK
    if as_json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        color = term.color_enabled(None, getattr(args, "no_color", False))
        print(text(data, limit=getattr(args, "limit", 8), color=color))
    return 0
