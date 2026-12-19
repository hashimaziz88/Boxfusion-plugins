"""The vault: markdown notes with frontmatter in a user-owned folder. The single source of truth.

Only this module reads or writes note files. `write_note` is the single write path: it redacts, validates,
decides the folder and writes atomically.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import frontmatter, redact, tokenomics

TYPES = ("decision", "rule", "gotcha", "how-to", "entity", "config-item", "session", "environment",
         "project", "module", "observation")
STATUSES = ("inbox", "accepted", "superseded")
SCOPES = ("personal", "shared")
TYPE_FOLDER = {"decision": "decisions", "rule": "rules", "gotcha": "gotchas", "how-to": "how-to",
               "entity": "entities", "config-item": "config-items", "session": "sessions",
               "environment": "environments", "observation": "observations"}
CORE_KEYS = ("id", "title", "type", "project", "modules", "shesha_version", "status", "scope", "source",
             "created", "updated", "supersedes", "generated")
SKIP_DIRS = {".shmem", ".obsidian", ".git", ".trash"}
SKIP_FILES = {"00-index.md"}
CATALOGUE_TYPES = tokenomics.NOT_KNOWLEDGE  # read from packages and code, never discovered: one tuple for every reader
WORKLOG_TYPES = ("session", "observation")  # a record of what a session did, not knowledge to reuse


def note_kind(n) -> str:
    """'catalogue', 'worklog' or 'knowledge'. The type decides it, never the source or `generated`: module and project
    notes come from `extractor:graph`, rules from `dictionary:<p>`, and an accepted session candidate keeps
    generated=True, so neither of those can tell a stub from a note a person should read."""
    t = getattr(n, "type", None) if not isinstance(n, dict) else n.get("type")
    if t in CATALOGUE_TYPES:
        return "catalogue"
    return "worklog" if t in WORKLOG_TYPES else "knowledge"


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")  # local time, by design


def slugify(text: str, limit: int = 60) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:limit].strip("-") or "note"


def safe_name(name: str) -> str:
    """A single path segment: letters, digits, dot, dash, underscore. No traversal."""
    parts = re.split(r"[\\/]+", name or "")
    last = next((p for p in reversed(parts) if p not in ("", ".", "..")), "")
    s = re.sub(r"[^A-Za-z0-9._\- ]+", "-", last).strip(" .-")
    return s.replace(" ", "-") or "unnamed"


def walk_key(rel_path: str) -> tuple:
    """Sort key for a vault-relative POSIX path that reproduces Vault.iter_paths order (folders sorted by name, a
    folder's own files before its subfolders). Lets index queries list notes in the order a file walk would."""
    parts = (rel_path or "").split("/")
    return tuple((1, p) for p in parts[:-1]) + ((0, parts[-1]),)


def stable_id(prefix: str, *parts: str) -> str:
    h = hashlib.sha1("\x1f".join(parts).encode("utf-8")).hexdigest()[:10]
    return f"{prefix}-{h}"


def new_id() -> str:
    return f"n-{datetime.now().strftime('%Y%m%d')}-{secrets.token_hex(3)}"


@dataclass
class Note:
    type: str
    title: str
    body: str = ""
    id: str = ""
    project: str = ""
    modules: list = field(default_factory=list)
    shesha_version: str = ""
    status: str = "inbox"
    scope: str = "personal"
    source: str = ""
    created: str = ""
    updated: str = ""
    supersedes: str = ""
    generated: bool = False
    extra: dict = field(default_factory=dict)
    path: Path | None = None

    def meta(self) -> dict:
        m = {k: getattr(self, k) for k in CORE_KEYS}
        m.update(self.extra)
        return m

    @classmethod
    def from_text(cls, text: str, path: Path | None = None) -> "Note":
        meta, body = frontmatter.parse(text)
        extra = {k: v for k, v in meta.items() if k not in CORE_KEYS}
        modules = meta.get("modules", [])
        if isinstance(modules, str):
            modules = [modules] if modules else []
        return cls(type=str(meta.get("type", "")), title=str(meta.get("title", "")), body=body.lstrip("\n"),
                   id=str(meta.get("id", "")), project=str(meta.get("project", "")), modules=list(modules),
                   shesha_version=str(meta.get("shesha_version", "")), status=str(meta.get("status", "inbox")),
                   scope=str(meta.get("scope", "personal")), source=str(meta.get("source", "")),
                   created=str(meta.get("created", "")), updated=str(meta.get("updated", "")),
                   supersedes=str(meta.get("supersedes", "")), generated=meta.get("generated") is True,
                   extra=extra, path=path)


class Vault:
    def __init__(self, root):
        self.root = Path(root)
        self._id_map: dict[str, Path] | None = None  # built once per Vault instance, kept current by writes

    # ---------- layout ----------
    def init(self) -> None:
        for d in ("projects", "modules", "framework", "inbox", ".shmem/logs"):
            (self.root / d).mkdir(parents=True, exist_ok=True)

    @property
    def shmem_dir(self) -> Path:
        return self.root / ".shmem"

    def exists(self) -> bool:
        return self.root.is_dir()

    def is_initialised(self) -> bool:
        """A real shmem vault: the folder exists and `shmem init` has made its .shmem/ folder."""
        return self.root.is_dir() and self.shmem_dir.is_dir()

    def route(self, n: Note) -> Path:
        """Relative path for a note. A note with no source, or in inbox status, lives in inbox/."""
        slug = slugify(n.title)
        if n.status == "inbox" or not n.source:
            return Path("inbox") / f"{slug}.md"
        project = safe_name(n.project) if n.project else ""
        module = safe_name(n.modules[0]) if n.modules else ""
        if n.type == "project" and project:
            return Path("projects") / project / "_project.md"
        if n.type == "module" and module:
            return Path("modules") / module / "_module.md"
        folder = TYPE_FOLDER.get(n.type, "notes")
        if project:
            return Path("projects") / project / folder / f"{slug}.md"
        if module:
            return Path("modules") / module / folder / f"{slug}.md"
        if n.shesha_version:
            return Path("framework") / safe_name(n.shesha_version) / f"{slug}.md"
        return Path("inbox") / f"{slug}.md"

    # ---------- reading ----------
    def iter_paths(self):
        if not self.root.is_dir():
            return
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for fn in sorted(filenames):
                if fn.endswith(".md") and fn not in SKIP_FILES:
                    yield Path(dirpath) / fn

    def tracked_files(self) -> dict[str, tuple[int, int]]:
        """{vault-relative posix path: (mtime_ns, size)} for every file the index is built from: each note file
        iter_paths reads (notes that do not parse too, so they never look new) and each projects/*/_*.json and
        modules/*/_*.json data file. A stat-only walk. Comparing two of these catches an Obsidian edit, a new, deleted
        or moved note, and a deleted or renamed folder; shmem.json and other files the index never reads are not in it."""
        out: dict[str, tuple[int, int]] = {}
        if not self.root.is_dir():
            return out
        top = str(self.root)
        for dirpath, dirnames, filenames in os.walk(top):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            rel_dir = os.path.relpath(dirpath, top).replace(os.sep, "/")
            parts = [] if rel_dir == "." else rel_dir.split("/")
            data_dir = len(parts) == 2 and parts[0] in ("projects", "modules")
            for fn in filenames:
                if (fn.endswith(".md") and fn not in SKIP_FILES) or (data_dir and fn.startswith("_") and fn.endswith(".json")):
                    try:
                        st = os.stat(os.path.join(dirpath, fn))
                    except OSError:
                        continue
                    out["/".join(parts + [fn])] = (st.st_mtime_ns, st.st_size)
        return out

    def stat_of(self, path) -> tuple[str, int, int] | None:
        """(vault-relative posix path, mtime_ns, size) of one file, as tracked_files records it. None if it is gone."""
        try:
            p = Path(path)
            st = os.stat(p)
            return p.relative_to(self.root).as_posix(), st.st_mtime_ns, st.st_size
        except (OSError, ValueError):
            return None

    def read(self, path) -> Note:
        p = Path(path)
        return Note.from_text(p.read_text(encoding="utf-8"), p)

    def iter_notes(self):
        for p in self.iter_paths():
            try:
                n = self.read(p)
            except (OSError, UnicodeDecodeError):
                continue
            if n.id and n.type:
                yield n

    def _ids(self) -> dict[str, Path]:
        if self._id_map is None:
            self._id_map = {n.id: n.path for n in self.iter_notes()}
        return self._id_map

    def locate(self, note_id: str) -> Path | None:
        p = self._ids().get(note_id)
        if p is not None and not Path(p).exists():
            self._id_map = None  # something moved behind our back: rescan once
            p = self._ids().get(note_id)
        return p

    def get(self, note_id: str) -> Note | None:
        p = self.locate(note_id)
        return self.read(p) if p else None

    # ---------- writing ----------
    def write_note(self, n: Note, keep_updated: bool = False) -> Note:
        """The single write path. Redacts, validates, routes, and skips the write when nothing changed.
        keep_updated keeps an existing note's `updated` (a backfilled measurement is not a change of content)."""
        if n.type not in TYPES:
            raise ValueError(f"unknown note type {n.type!r}")
        if n.status not in STATUSES:
            raise ValueError(f"unknown status {n.status!r}")
        if n.scope not in SCOPES:
            raise ValueError(f"unknown scope {n.scope!r}")
        n.title = redact.redact(n.title)[0].replace("\n", " ").strip() or "Untitled"
        n.body = redact.redact(n.body)[0]
        n.project = safe_name(n.project) if n.project else ""
        n.modules = [safe_name(m) for m in redact.redact_value(list(n.modules))]
        n.source = redact.redact(n.source)[0]
        n.extra = {k: redact.redact_value(v) for k, v in n.extra.items()}
        if tokenomics.KEY in n.extra:  # restricted YAML: a positive integer, or no key at all
            tokens = tokenomics.parse(n.extra.pop(tokenomics.KEY))
            if tokens is not None:
                n.extra[tokenomics.KEY] = tokens
        if not n.source:
            n.status = "inbox"  # a note with no source cannot be accepted

        fresh = not n.id  # a freshly minted id cannot exist yet: no lookup needed
        n.id = n.id or new_id()
        old = None
        if not fresh:
            old = n.path if n.path and Path(n.path).exists() else self.locate(n.id)
        existing = self.read(old) if old is not None else None
        now = now_iso()
        n.created = (existing.created if existing and existing.created else n.created) or now

        target = self.root / self.route(n)
        if target.exists() and (old is None or target.resolve() != Path(old).resolve()):
            if self.read(target).id != n.id:
                target = target.with_name(f"{target.stem}-{n.id[-6:]}.md")

        if existing is not None and Path(old).resolve() == target.resolve():
            same = (_content_view(existing) == _content_view(n))
            if same:  # nothing changed: leave the file, and `updated`, alone
                n.updated, n.path = existing.updated, target
                return n
        n.updated = existing.updated if keep_updated and existing is not None and existing.updated else now
        target.parent.mkdir(parents=True, exist_ok=True)
        self._atomic_write(target, frontmatter.dump(n.meta(), n.body.rstrip("\n") + "\n"))
        if old is not None and Path(old).exists() and Path(old).resolve() != target.resolve():
            Path(old).unlink()
        n.path = target
        if self._id_map is not None:
            self._id_map[n.id] = target
        return n

    @staticmethod
    def _atomic_write(target: Path, text: str) -> None:
        fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".tmp-", suffix=".md")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            os.replace(tmp, target)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def write_json(self, rel: str, obj) -> Path:
        """Write a generated, non-note data file (inventory, module pins). Strings are redacted before
        serialising so the file stays valid JSON. Unchanged content is not rewritten."""
        target = (self.root / rel).resolve()
        if not str(target).startswith(str(self.root.resolve())):
            raise ValueError("path escapes the vault")
        text = json.dumps(redact.redact_json(obj), indent=1, sort_keys=True, ensure_ascii=False) + "\n"
        if target.exists() and target.read_text(encoding="utf-8") == text:
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        self._atomic_write(target, text)
        return target


def _content_view(n: Note) -> tuple:
    """Everything that defines a note except the timestamps and its location."""
    def norm(v):  # a value read back from frontmatter is text, so compare text
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (list, tuple)):
            return [norm(x) for x in v]
        return "" if v is None else str(v)
    meta = {k: norm(v) for k, v in n.meta().items() if k not in ("updated", "created")}
    return (json.dumps(meta, sort_keys=True), n.body.rstrip("\n"))
