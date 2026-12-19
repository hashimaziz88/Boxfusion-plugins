"""Review actions on notes: accept, reject, supersede, edit, move to a module, promote to shared.

The one place status transitions live. `shmem review`, the memory-review skill and `shmem sync pull` all call it,
and every change goes through `Engine.write_note`, so redaction and routing always apply.
"""
from __future__ import annotations

import shutil
from pathlib import Path

from .api import Engine
from .vault import Note, safe_name, walk_key


class ReviewError(ValueError):
    pass


def _get(eng: Engine, note_id: str) -> Note:
    n = eng.vault.get(note_id)
    if n is None:
        raise ReviewError(f"no note with id {note_id}")
    return n


def list_inbox(eng: Engine, project: str | None = None) -> list[Note]:
    """Notes waiting for review, in vault order, read from the index (callers keep it fresh: the CLI uses
    Engine.ensure_fresh_index, and every shmem write updates the index itself)."""
    sql = "SELECT * FROM notes WHERE status = 'inbox'" + (" AND project = ?" if project else "")
    rows = eng.index.conn.execute(sql, (project,) if project else ()).fetchall()
    return [eng.index.row_to_note(r) for r in sorted(rows, key=lambda r: walk_key(r["path"]))]


def accept(eng: Engine, note_id: str, source: str | None = None) -> Note:
    n = _get(eng, note_id)
    if source:
        n.source = source
    if not n.source:
        raise ReviewError("a note with no source cannot be accepted; give one with --source")
    n.status = "accepted"
    return eng.write_note(n)


def reject(eng: Engine, note_id: str) -> Path:
    """Move to <vault>/.trash/rejected/. Recoverable, not indexed, never deleted."""
    n = _get(eng, note_id)
    dest = eng.vault.root / ".trash" / "rejected" / n.path.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest = dest.with_name(f"{dest.stem}-{n.id[-6:]}{dest.suffix}")
    shutil.move(str(n.path), str(dest))
    eng.vault._id_map = None
    eng.index.rebuild()
    return dest


def supersede(eng: Engine, old_id: str, new_id: str) -> Note:
    old, new = _get(eng, old_id), _get(eng, new_id)
    new.supersedes = old.id
    eng.write_note(new)
    old.status = "superseded"
    return eng.write_note(old)


def move_to_module(eng: Engine, note_id: str, module: str) -> Note:
    n = _get(eng, note_id)
    n.project, n.modules = "", [safe_name(module)]
    return eng.write_note(n)


def promote(eng: Engine, note_id: str) -> Note:
    n = _get(eng, note_id)
    n.scope = "shared"
    return eng.write_note(n)


def edit(eng: Engine, note_id: str, title: str | None = None, body: str | None = None) -> Note:
    n = _get(eng, note_id)
    if title is not None:
        n.title = title
    if body is not None:
        n.body = body
    return eng.write_note(n)


def _vault_module(name: str) -> str:
    """The Hub names a module by package id (Boxfusion.ServiceManagement.Application); the vault by module."""
    from .extractors.modules import module_of_package
    return module_of_package(name)


def create(eng: Engine, note_id: str, payload: dict) -> Note:
    """A note written through the Hub's MCP endpoint (memory_write). Lands in inbox/ with the Hub's id, so later review
    actions on it match. Never accepted automatically."""
    if eng.vault.locate(note_id):
        return eng.vault.get(note_id)  # already created: applying twice changes nothing
    if payload.get("type") not in ("decision", "rule", "gotcha", "how-to", "entity", "session", "environment"):
        raise ReviewError(f"cannot create a note of type {payload.get('type')!r}")
    return eng.write_note(Note(type=payload["type"], title=payload.get("title", "Untitled"), body=payload.get("body", ""),
                               id=note_id, project=payload.get("project") or "", modules=list(payload.get("modules") or []),
                               shesha_version=payload.get("shesha_version") or "", status="inbox", scope="personal",
                               source=payload.get("source") or "hub:memory_write", generated=False))


ACTIONS = {"Create": lambda e, i, p: create(e, i, p or {}),
           "Accept": lambda e, i, p: accept(e, i, (p or {}).get("source")),
           "Reject": lambda e, i, p: reject(e, i),
           "Supersede": lambda e, i, p: supersede(e, i, (p or {}).get("supersededBy") or (p or {})["by"]),
           "Edit": lambda e, i, p: edit(e, i, (p or {}).get("title"), (p or {}).get("body")),
           "Promote": lambda e, i, p: promote(e, i),
           "MoveToModule": lambda e, i, p: move_to_module(e, i, _vault_module((p or {})["module"]))}


def apply_change(eng: Engine, action: str, note_id: str, payload: dict | None = None):
    """Apply one Hub review action (a PendingChange row) to the vault."""
    if action not in ACTIONS:
        raise ReviewError(f"unknown action {action}")
    return ACTIONS[action](eng, note_id, payload)
