"""Every setting in one place: what each is, who owns it, and the one validated way to change the vault's own.

Two owners:
  - the vault (`<vault>/shmem.json`): search mode, embedding model, extraction model, MCP backend, Hub sharing. These can be
    changed here (the CLI and the viewer's Settings page both call `apply`).
  - Claude Code (plugin options): memory on/off, vault path, auto-extract, prompt recall, Hub URL and token. These are
    shown, never changed: changing Claude Code's settings is a step the person takes (`claude plugin configure`).

Sharing follows `share`: turning a project ON needs the project's name typed back as confirmation (the CLI asks for
"yes"); turning anything OFF needs nothing, because it only ever shares less.
"""
from __future__ import annotations

import json
import os
import re

from . import config, share
from .log import log

PLUGIN = "shesha-utils@boxfusion-plugins"
MODEL_RE = re.compile(r"^[\w.:/@+-]{1,80}$")
VAULT_KEYS = {
    "retrieval_mode": {"label": "Search mode", "choices": list(config.RETRIEVAL_MODES), "default": "fts",
                       "help": "fts: full-text (default, no model). hybrid: also local embeddings through Ollama; needs vectors built."},
    "embed_model": {"label": "Embedding model", "pattern": MODEL_RE.pattern, "default": "qwen3-embedding:0.6b",
                    "help": "Ollama model for hybrid search. Changing it means rebuilding the vectors."},
    "extract_model": {"label": "Extraction model", "pattern": MODEL_RE.pattern, "default": "haiku",
                      "help": "Model alias for the one `claude -p` run at the end of a session (your subscription, no API key)."},
    "mcp_backend": {"label": "Memory tools answer from", "choices": ["local", "hub"], "default": "local",
                    "help": "local: this vault. hub: forward the MCP memory tools to the Knowledge Hub (the vault answers if the Hub is down)."},
}
PLUGIN_KEYS = [("memory_enabled", "Memory on"), ("vault_path", "Vault path"), ("auto_extract", "Extract at session end"),
               ("prompt_recall", "Recall before each prompt"), ("hub_url", "Hub URL"), ("hub_token", "Hub token")]


class SettingsError(ValueError):
    """A change that was refused; the message is meant for the person."""


class ConfirmNeeded(SettingsError):
    """The change widens sharing: it needs the person to type `expected` back. `details` says what it would release."""

    def __init__(self, message: str, expected: str, details: list):
        super().__init__(message)
        self.expected, self.details = expected, details


def validate(key: str, value) -> str:
    spec = VAULT_KEYS.get(key)
    if spec is None:
        raise SettingsError(f"{key} is not a vault setting that can be changed here")
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        raise SettingsError(f"{spec['label']} needs a value")
    value = str(value).strip()
    if "choices" in spec and value not in spec["choices"]:
        raise SettingsError(f"{spec['label']} must be one of: {', '.join(spec['choices'])}")
    if "pattern" in spec and not re.match(spec["pattern"], value):
        raise SettingsError(f"{spec['label']}: letters, digits and . : / @ + - only, up to 80 characters")
    return value


def _vectors(vault) -> dict:
    try:
        from shmem_vector.hybrid import META
    except ImportError:
        return {"built": False, "detail": "vector support is not installed"}
    meta = vault / ".shmem" / META
    if not meta.exists():
        return {"built": False, "detail": "no vectors built: `shmem-setup vector`"}
    try:
        info = json.loads(meta.read_text(encoding="utf-8"))
        return {"built": True, "detail": f"{info.get('chunks', '?')} chunks with {info.get('model', '?')}"}
    except (OSError, ValueError):
        return {"built": False, "detail": "vector metadata unreadable"}


def notes_from_index(vault) -> list:
    """The shareable notes, read from the index (fast), as light objects with the fields `share` needs."""
    from pathlib import Path
    from types import SimpleNamespace
    from .index import Index
    from .vault import Vault
    idx = Index(Vault(Path(vault)))
    try:
        marks = ",".join("?" * len(share.NOTE_TYPES))
        rows = idx.conn.execute(f"SELECT id, type, project, title, body FROM notes WHERE type IN ({marks})", share.NOTE_TYPES)
        return [SimpleNamespace(**dict(r)) for r in rows]
    finally:
        idx.close()


def snapshot(vault, notes, env=None) -> dict:
    """Everything the Settings page shows. `notes` are the vault's notes (for the per-project sharing preview)."""
    from pathlib import Path
    vault = Path(vault)
    try:
        raw = config.read_vault_settings(vault)
        file_error = ""
    except config.SettingsFileError as exc:  # show it, and let nothing be saved until it is fixed by hand
        raw, file_error = {}, str(exc)
    s = config.load(env=env, vault_override=str(vault))
    e = env if env is not None else os.environ
    visible = bool(e.get("SHMEM_ENABLED") or any(k.startswith("CLAUDE_PLUGIN_OPTION_") for k in e))

    vault_rows = [{"key": k, **{x: spec[x] for x in ("label", "help", "default")}, "value": raw.get(k, spec["default"]),
                   "choices": spec.get("choices"), "pattern": spec.get("pattern")} for k, spec in VAULT_KEYS.items()]
    plugin_rows = []
    for key, label in PLUGIN_KEYS:
        if key == "hub_token":
            value = "set" if s.hub_token else "not set"
        elif key == "hub_url":
            value = f"{s.hub_url} (from {s.hub_url_source})"
        elif not visible:
            value = "set in Claude Code; not visible from this terminal"
        else:
            value = {"memory_enabled": s.memory_enabled, "vault_path": str(s.vault_path or ""), "auto_extract": s.auto_extract,
                     "prompt_recall": s.prompt_recall}[key]
        plugin_rows.append({"key": key, "label": label, "value": value})

    cfg = share.load(vault)
    shareable = [n for n in notes if n.type in share.NOTE_TYPES]
    seen: dict = {}  # one row per project, whatever the spelling: the vault's own spelling wins
    for name in [n.project for n in shareable if n.project] + list(cfg["projects"]) + [r["project"] for r in cfg["requests"]]:
        seen.setdefault(name.lower(), name)
    projects = sorted(seen.values(), key=str.lower)
    by_id = {n.id: n for n in notes}
    sharing = {"default": bool(cfg["default"]), "projects": [], "redact_terms": cfg["redact_terms"],
               "domain_block_terms": cfg["domain_block_terms"], "requests": cfg["requests"],
               "retracted": [{"id": i, "title": by_id[i].title if i in by_id else "(not in this vault)"} for i in cfg["retracted"]]}
    for p in projects:
        plan = share.plan(vault, shareable, [p], assume_on=True)
        sharing["projects"].append({"project": p, "on": share.enabled(cfg, p), "own_choice": any(k.lower() == p.lower() for k in cfg["projects"]),
                                    "preview": plan})
    return {"file": str(vault / config.VAULT_SETTINGS_FILE), "file_error": file_error, "vault": vault_rows, "vectors": _vectors(vault),
            "plugin": plugin_rows, "plugin_command": f"claude plugin configure {PLUGIN}",
            "hub_routes": raw.get("hub_routes"), "sharing": sharing}


def _one_line(text: str) -> str:
    return "".join(ch if ch.isprintable() else "?" for ch in text)


def apply(vault, change: dict, who: str = "settings page", notes=None) -> str:
    """Apply one change. Returns a sentence saying what changed; raises SettingsError (or ConfirmNeeded) when refused.
    Loosening sharing needs a typed confirmation; tightening never does."""
    try:
        msg = _apply(vault, change, notes)
    except config.SettingsFileError as exc:
        raise SettingsError(str(exc)) from exc
    except SettingsError:
        raise
    except ValueError as exc:  # a name or id that failed share's checks
        raise SettingsError(str(exc)) from exc
    log(vault, "settings", f"{_one_line(who)}: {_one_line(msg)}")
    return msg


def _apply(vault, change: dict, notes) -> str:
    if not isinstance(change, dict):
        raise SettingsError("a change must be an object")
    action = change.get("action")
    if action == "set":
        key = str(change.get("key", ""))
        value = validate(key, change.get("value"))
        config.set_vault_setting(vault, key, value)
        return f"{VAULT_KEYS[key]['label']} set to {value}"
    if action == "share_project":
        project = share.valid_project(change.get("project"))
        on = change.get("on") is True
        if on and str(change.get("confirm", "")).strip() != project:
            raise SettingsError(f"type the project name ({project}) to confirm sharing it")
        share.set_project(vault, project, on)
        return f"sharing for {project}: {'on' if on else 'off'}"
    if action == "share_default":
        on = change.get("on") is True
        if on and str(change.get("confirm", "")).strip().lower() != "all projects":
            raise SettingsError("type 'all projects' to confirm sharing every project by default")
        share.set_default(vault, on)
        return f"sharing default: {'on' if on else 'off'}"
    if action == "terms":
        which, op, terms = change.get("list"), change.get("op"), change.get("terms")
        if which not in ("redact", "domain") or op not in ("add", "remove") or not isinstance(terms, list):
            raise SettingsError("terms needs list redact|domain, op add|remove and a list of terms")
        terms = [str(t).strip() for t in terms if isinstance(t, str) and t.strip()]
        if not terms:
            raise SettingsError("no term given")
        if any(len(t) > 120 or not t.isprintable() for t in terms):
            raise SettingsError("a term is one line of plain text, up to 120 characters")
        if op == "remove":
            released = share.released_by_removing(vault, notes if notes is not None else notes_from_index(vault), terms, which == "domain")
            expected = ", ".join(terms)
            if released and str(change.get("confirm", "")).strip().lower() != expected.lower():
                raise ConfirmNeeded(f"removing {expected} lets {len(released)} note(s) go to the Hub on the next push; "
                                    f"type {expected} to confirm", expected, released)
        share.edit_terms(vault, terms, remove=op == "remove", domain=which == "domain")
        return f"{len(terms)} term(s) {'removed from' if op == 'remove' else 'added to'} the {which} list"
    if action == "retract":
        note_id = share.valid_note_id(change.get("id"))
        return f"retracted {note_id}" if share.retract(vault, note_id) else f"{note_id} was already retracted"
    if action == "unretract":
        note_id = share.valid_note_id(change.get("id"))
        if str(change.get("confirm", "")).strip() != note_id:
            raise SettingsError("type the note id to confirm it may be shared again")
        share.unretract(vault, note_id)
        return f"{note_id} may be shared again (if its project is on)"
    if action == "dismiss_request":
        project = share.valid_project(change.get("project"))
        share.dismiss_request(vault, project)
        return f"dismissed the Hub's request for {project}"
    raise SettingsError(f"unknown action {str(action)[:40]!r}")
