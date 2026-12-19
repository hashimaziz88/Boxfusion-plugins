"""Opt-in sharing: what may leave this machine for the Knowledge Hub.

Everything is OFF until the vault owner turns it on, per project (or as a default). The setting lives in
<vault>/shmem.json under "share" and is the single source of truth; the Hub shows it and can *ask* for a change, but only
an opt-out from the Hub is applied automatically. An opt-in is recorded as a request that the owner confirms with
`shmem share on <project>`.

What is gated: notes the people wrote or accepted (decisions, rules, gotchas, how-tos, sessions) and the data derived
from them (environments, scripts, navigation rules). What is not gated: the structure that comes from code and package
metadata (projects, modules, links, config items, entities), because the Hub exists to show it.

Withholding rather than rewriting: a note that contains a name on the owner's deny-lists is kept back, not scrubbed. The
check blocks only the names the owner listed; a term nobody listed can still pass, which is why `share check` also
warns about digits, addresses, paths and hosts, and why `share retract` exists. Design ideas (explicit consent, add-only
publishing, deny-lists with an honest limit, retract, results from a shared store treated as untrusted hints) come from
the Hive Mind extension by Emmanuel Hirwa Ashimwe; no code is shared with it.
"""
from __future__ import annotations

import re

from . import config

KEY = "share"
NOTE_TYPES = ("decision", "rule", "gotcha", "how-to", "session", "environment")  # what people write; what sharing gates
REASONS = ("not_opted_in", "retracted", "blocked_term")
_DEFAULTS = {"default": False, "projects": {}, "redact_terms": [], "domain_block_terms": [], "retracted": [], "requests": []}
_RESIDUALS = (
    ("number with 4+ digits", re.compile(r"(?<![\w.])\d{4,}(?![\w.])")),
    ("email address", re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")),
    ("web address or host", re.compile(r"(?:https?://|www\.)\S+|\b[\w-]+\.(?:com|net|org|io|co\.za|gov\.za|local|internal)\b", re.I)),
    ("file path", re.compile(r"(?:[A-Za-z]:\\|/(?:home|Users|var|etc)/)\S+")),
)


PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,119}$")
NOTE_ID_RE = re.compile(r"^[A-Za-z0-9][\w.:-]{0,119}$")


def valid_project(name) -> str:
    """A project name as the vault writes them; refuses anything that could forge a log line or a shell command."""
    name = str(name or "").strip()
    if not PROJECT_RE.match(name):
        raise ValueError(f"not a project name: {name[:60]!r}")
    return name


def valid_note_id(note_id) -> str:
    note_id = str(note_id or "").strip()
    if not NOTE_ID_RE.match(note_id):
        raise ValueError(f"not a note id: {note_id[:60]!r}")
    return note_id


def _normalise(raw) -> dict:
    """The share settings with every value checked: a hand-edited "false" string never counts as on."""
    cfg = {k: (v.copy() if isinstance(v, (dict, list)) else v) for k, v in _DEFAULTS.items()}
    if not isinstance(raw, dict):
        return cfg
    if isinstance(raw.get("default"), bool):
        cfg["default"] = raw["default"]
    if isinstance(raw.get("projects"), dict):
        cfg["projects"] = {k: v for k, v in raw["projects"].items() if isinstance(k, str) and isinstance(v, bool)}
    for key in ("redact_terms", "domain_block_terms", "retracted"):
        if isinstance(raw.get(key), list):
            cfg[key] = [x for x in raw[key] if isinstance(x, str) and x.strip()]
    if isinstance(raw.get("requests"), list):
        cfg["requests"] = [r for r in raw["requests"] if isinstance(r, dict) and isinstance(r.get("project"), str)]
    return cfg


def load(vault) -> dict:
    return _normalise(config.vault_settings(vault).get(KEY))


def _mutate(vault, change):
    """Load, change and save the share settings in one locked, atomic step. Returns what `change` returns."""
    out = []

    def edit(raw: dict) -> None:
        cfg = _normalise(raw.get(KEY))
        out.append(change(cfg))
        raw[KEY] = cfg
    config.update_vault_settings(vault, edit)
    return out[0]


def _drop(projects: dict, name: str) -> dict:
    return {k: v for k, v in projects.items() if k.lower() != name.lower()}


def enabled(cfg: dict, project: str) -> bool:
    """A project's own choice wins; otherwise the default (off)."""
    project = (project or "").lower()
    for name, on in cfg["projects"].items():
        if name.lower() == project and project:
            return bool(on)
    return bool(cfg["default"])


def _terms(cfg: dict) -> list:
    return [t for t in cfg["redact_terms"] + cfg["domain_block_terms"] if t.strip()]


def blocked_term(cfg: dict, text: str) -> str:
    """The first deny-listed term found as a whole word or phrase, or ''."""
    for t in _terms(cfg):
        if re.search(r"(?<!\w)" + re.escape(t.strip()) + r"(?!\w)", text, re.I):
            return t
    return ""


def decide(cfg: dict, note) -> tuple[bool, str]:
    """May this note leave the machine? Returns (allowed, reason-if-not)."""
    if note.id in cfg["retracted"]:
        return False, "retracted"
    if not enabled(cfg, note.project):
        return False, "not_opted_in"
    if blocked_term(cfg, f"{note.title}\n{note.body}\n{note.project}"):
        return False, "blocked_term"
    return True, ""


def residual_warnings(note) -> list:
    """Things a deny-list cannot know about; shown by `share check`, never blocking."""
    text = f"{note.title}\n{note.body}"
    return [label for label, rx in _RESIDUALS if rx.search(text)]


def set_project(vault, project: str, on: bool) -> None:
    project = valid_project(project)

    def change(cfg):
        cfg["projects"] = _drop(cfg["projects"], project)
        cfg["projects"][project] = bool(on)
        cfg["requests"] = [r for r in cfg["requests"] if r["project"].lower() != project.lower()]
    _mutate(vault, change)


def set_default(vault, on: bool) -> None:
    _mutate(vault, lambda cfg: cfg.__setitem__("default", bool(on)))


def edit_terms(vault, terms: list, remove: bool = False, domain: bool = False) -> dict:
    key = "domain_block_terms" if domain else "redact_terms"

    def change(cfg):
        cur = cfg[key]
        for t in (x.strip() for x in terms):
            if not t:
                continue
            if remove:
                cur = [c for c in cur if c.lower() != t.lower()]
            elif t.lower() not in (c.lower() for c in cur):
                cur.append(t)
        cfg[key] = cur
        return cfg
    return _mutate(vault, change)


def retract(vault, note_id: str) -> bool:
    """Never share this note again, and ask the Hub to drop its copy on the next push. True if newly retracted."""
    note_id = valid_note_id(note_id)

    def change(cfg):
        if note_id in cfg["retracted"]:
            return False
        cfg["retracted"].append(note_id)
        return True
    return _mutate(vault, change)


def unretract(vault, note_id: str) -> bool:
    def change(cfg):
        before = len(cfg["retracted"])
        cfg["retracted"] = [i for i in cfg["retracted"] if i != note_id]
        return len(cfg["retracted"]) < before
    return _mutate(vault, change)


def dismiss_request(vault, project: str) -> None:
    _mutate(vault, lambda cfg: cfg.__setitem__("requests", [r for r in cfg["requests"] if r["project"].lower() != str(project).lower()]))


def apply_request(vault, project: str, wants_on: bool) -> str:
    """A change asked for in the Hub. Opt-out is applied; opt-in is only recorded for the owner to confirm.
    The name comes from the Hub, so it is checked like any outside input."""
    project = valid_project(project)
    if not wants_on:
        set_project(vault, project, False)
        return "applied"

    def change(cfg):
        if not any(r["project"].lower() == project.lower() for r in cfg["requests"]):
            cfg["requests"].append({"project": project, "wants": "on"})
    _mutate(vault, change)
    return "recorded"


def released_by_removing(vault, notes, terms: list, domain: bool = False) -> list:
    """Notes that removing these terms would let go to the Hub on the next push (projects already on)."""
    cfg = load(vault)
    key = "domain_block_terms" if domain else "redact_terms"
    after = {**cfg, key: [c for c in cfg[key] if c.lower() not in {t.lower() for t in terms}]}
    out = []
    for n in notes:
        if n.type in NOTE_TYPES and not decide(cfg, n)[0] and decide(after, n)[0]:
            out.append({"id": n.id, "title": n.title, "project": n.project})
    return out


def plan(vault, notes, projects: list, assume_on: bool = False) -> dict:
    """Dry-run view for one or more projects: what would be shared, what is held back and why, what to double-check.
    `assume_on` previews an opt-in that has not been made yet."""
    cfg = load(vault)
    want = {p.lower() for p in projects}
    if assume_on:  # replace any choice for the same project under another spelling, exactly as set_project will
        for p in projects:
            cfg["projects"] = _drop(cfg["projects"], p)
            cfg["projects"][p] = True
    shared, held, warn = {}, {r: 0 for r in REASONS}, []
    for n in notes:
        if want and n.project.lower() not in want:
            continue
        ok, why = decide(cfg, n)
        if ok:
            shared[n.type] = shared.get(n.type, 0) + 1
            w = residual_warnings(n)
            if w:
                warn.append({"id": n.id, "title": n.title, "check": w})
        else:
            held[why] += 1
    return {"would_share": shared, "held_back": held, "double_check": warn}


def status_line(vault, project: str) -> str:
    """One line for the session brief: what is true about sharing for this project right now."""
    cfg = load(vault)
    pending = [r["project"] for r in cfg["requests"] if r.get("wants") == "on"]
    if enabled(cfg, project):
        line = f"Hub sharing: ON for {project or 'this project'} (notes may be pushed; `shmem share check` shows what)."
    else:
        line = (f"Hub sharing: off for {project or 'this project'}; nothing leaves this machine. "
                "`shmem share on <project>` is the owner's opt-in.")
    if pending:
        line += f" The Hub asked to opt in: {', '.join(pending)}; only the owner can confirm."
    return line
