"""Derived index in <vault>/.shmem/index.db. Delete it and `rebuild()` and nothing is lost.

SQLite FTS5 when the interpreter has it; otherwise the same data is scanned in plain Python.

Many processes read it at once (the CLI, hooks, the MCP server, the worker, the viewer). A rebuild therefore never
touches index.db until the new index is complete: it is built in memory and copied in with SQLite's backup API, which
readers see as one write, and one process at a time builds (.shmem/index.lock). A process that finds another one
building reads the index that is there instead of starting a second build.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import traceback
from contextlib import contextmanager
from pathlib import Path

from . import log, tokenomics
from .vault import Note, Vault

SCHEMA_VERSION = 8  # written to PRAGMA user_version by rebuild(); ready() is False for any other value
WIKILINK = re.compile(r"\[\[([^\]\|#]+)(?:#[^\]\|]*)?(?:\|[^\]]*)?\]\]")

_DDL = """
CREATE TABLE notes(id TEXT PRIMARY KEY, path TEXT, type TEXT, title TEXT, body TEXT, project TEXT, modules TEXT,
  shesha_version TEXT, status TEXT, scope TEXT, source TEXT, created TEXT, updated TEXT, generated INTEGER,
  supersedes TEXT, extra TEXT, read_tokens INTEGER, discovery_tokens INTEGER);
CREATE TABLE links(src TEXT, target TEXT);
CREATE TABLE note_modules(id TEXT, module TEXT);
CREATE INDEX ix_nm_module ON note_modules(module);
CREATE TABLE pins(project TEXT, module TEXT, package_id TEXT, version TEXT, source TEXT);
CREATE TABLE inventory(module TEXT, package_id TEXT, package_version TEXT, item_type TEXT, name TEXT, label TEXT,
  model_type TEXT, written_into TEXT, overwrite_risk INTEGER, item_path TEXT, risk_note TEXT);
CREATE INDEX ix_notes_project ON notes(project);
CREATE INDEX ix_links_src ON links(src);
CREATE INDEX ix_inv_module ON inventory(module, item_type);
CREATE INDEX ix_inv_name ON inventory(name);
CREATE INDEX ix_pins_module ON pins(module);
CREATE TABLE code_items(project TEXT, kind TEXT, name TEXT, parent TEXT, summary TEXT, file TEXT, data TEXT);
CREATE TABLE code_links(project TEXT, src_kind TEXT, src TEXT, rel TEXT, dst_kind TEXT, dst TEXT);
CREATE INDEX ix_code_items ON code_items(project, kind, name);
CREATE INDEX ix_code_links_dst ON code_links(project, dst_kind, dst);
CREATE INDEX ix_code_links_src ON code_links(project, src_kind, src);
CREATE TABLE entity_forms(project TEXT, entity TEXT, module TEXT, form TEXT, label TEXT, package_version TEXT,
  model_type TEXT, match TEXT);
CREATE INDEX ix_entity_forms ON entity_forms(project, entity);
CREATE TABLE files(path TEXT PRIMARY KEY, mtime_ns INTEGER, size INTEGER);
"""
CODE_FILES = ("services", "permissions", "migrations", "validators", "setting_defs")
LOCK_WAIT_S = 60.0    # how long a command waits for another process's build when it has no usable index
LOCK_STALE_S = 300.0  # a lock older than this was left by a process that died mid-build (a build takes seconds)


def _pid_alive(pid: int) -> bool:
    """False only when the process is certainly gone. Anything unclear counts as alive (the age rule still applies)."""
    if pid <= 0 or pid == os.getpid():
        return True
    try:
        if os.name == "nt":
            import ctypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: no such process
            try:
                code = ctypes.c_ulong()
                return not k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259  # STILL_ACTIVE
            finally:
                k32.CloseHandle(handle)
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except Exception:  # noqa: BLE001 - PermissionError (someone else's live process), no ctypes: assume alive
        return True


def _abandoned(lock: Path) -> bool:
    try:
        age = time.time() - lock.stat().st_mtime
        text = lock.read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return False
    return age > LOCK_STALE_S or (text.isdigit() and not _pid_alive(int(text)))


@contextmanager
def rebuild_lock(lock: Path, wait: float):
    """One index build at a time across processes and threads: an exclusive create of .shmem/index.lock holding the
    builder's pid. Yields True when held, False when another builder kept it for the whole wait. A lock whose process
    is gone, or that is older than LOCK_STALE_S, is taken over."""
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, wait)
    fd = None
    while fd is None:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode("ascii"))
            break
        except FileExistsError:
            if _abandoned(lock):
                try:
                    lock.unlink()
                    continue
                except OSError:
                    pass
        except OSError:  # Windows: the previous holder is deleting it right now
            pass
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    try:
        yield fd is not None
    finally:
        if fd is not None:
            os.close(fd)
            try:
                lock.unlink()
            except OSError:
                pass


def fts_available() -> bool:
    try:
        c = sqlite3.connect(":memory:")
        c.execute("CREATE VIRTUAL TABLE t USING fts5(a)")
        c.close()
        return True
    except sqlite3.Error:
        return False


class Index:
    def __init__(self, vault: Vault, force_plain: bool = False):
        self.vault = vault
        self.path = vault.shmem_dir / "index.db"
        self.fts = fts_available() and not force_plain
        self._conn: sqlite3.Connection | None = None

    # ---------- connection ----------
    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.path))
            self._conn.row_factory = sqlite3.Row
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def ready(self) -> bool:
        """True when index.db exists, was built by this schema version, and can be read."""
        if not self.path.exists():
            return False
        try:
            if self.conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                return False
            return bool(self.conn.execute("SELECT 1 FROM notes LIMIT 1").fetchall() is not None)
        except sqlite3.Error:
            return False

    # ---------- build ----------
    @property
    def lock_path(self) -> Path:
        return self.path.with_name("index.lock")

    def rebuild(self) -> dict:
        """Build the index from the vault now. Waits for a build another process has started, then builds anyway:
        an explicit rebuild must reflect the files as they are after it was asked for."""
        with rebuild_lock(self.lock_path, LOCK_WAIT_S):
            return self._build()

    def stale(self) -> bool:
        """True when the files the index was built from no longer match the vault: a note edited, added, deleted or
        moved outside shmem (an Obsidian edit, a folder removed), or a data file changed. A stat-only walk."""
        try:
            recorded = {r[0]: (r[1], r[2]) for r in self.conn.execute("SELECT path, mtime_ns, size FROM files")}
        except sqlite3.Error:
            return True
        return recorded != self.vault.tracked_files()

    def refresh(self, check_changes: bool, wait: float = LOCK_WAIT_S) -> bool:
        """Build when the index is missing or unreadable (and, with check_changes, when stale()). True if this call
        built it. When another process is building: a usable index is read as it is (no second build); with none,
        wait up to `wait` seconds for that build and use its result."""
        ready = self.ready()
        if ready and not (check_changes and self.stale()):
            return False
        with rebuild_lock(self.lock_path, 0.0 if ready else wait) as got:
            if not got:
                return False
            self.close()  # see what the build we may have waited for wrote
            if self.ready() and not (check_changes and self.stale()):
                return False
            self._build()
            return True

    def _build(self) -> dict:
        files = self.vault.tracked_files()  # stat before reading: a file changed mid-build then looks stale next time
        self.close()
        built = sqlite3.connect(":memory:")
        built.row_factory = sqlite3.Row
        self._conn = built
        try:
            c = built
            c.executescript(_DDL)
            if self.fts:
                c.execute("CREATE VIRTUAL TABLE notes_fts USING fts5(title, body, tokenize='unicode61')")
            count = 0
            for n in self.vault.iter_notes():
                self._insert(n)
                count += 1
            stats = self._guarded("data files", self._load_data_files) or {}  # the notes are indexed whatever the data files hold
            c.executemany("INSERT INTO files(path, mtime_ns, size) VALUES(?,?,?)",
                          [(p, m, z) for p, (m, z) in sorted(files.items())])
            c.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            c.commit()
            self._conn = None
            self._publish(built)
        finally:
            self._conn = None
            built.close()
        return {"notes": count, "fts": self.fts, **stats}

    def _publish(self, built: sqlite3.Connection) -> None:
        """Copy the finished in-memory index over index.db in one write. Readers that have it open (another process,
        on Windows a file that cannot be replaced) see the old index or the new one, never an empty or partial one."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for attempt in (1, 2):
            dst = sqlite3.connect(str(self.path), timeout=30)
            try:
                built.backup(dst)
                return
            except sqlite3.DatabaseError:
                if attempt == 2:
                    raise
            finally:
                dst.close()
            for suffix in ("-journal", "-wal", "-shm", ""):  # not a database (a damaged or foreign file): start over
                Path(str(self.path) + suffix).unlink(missing_ok=True)

    def upsert(self, n: Note) -> None:
        """Keep the index current after a write. Builds it if the index is missing."""
        if not self.ready():
            self.refresh(check_changes=False)
            return
        c = self.conn
        old = c.execute("SELECT path FROM notes WHERE id=?", (n.id,)).fetchone()
        self._delete(n.id)
        self._insert(n)
        st = self.vault.stat_of(n.path) if n.path else None
        if old is not None and old[0] and (st is None or old[0] != st[0]):
            c.execute("DELETE FROM files WHERE path=?", (old[0],))  # the note moved: its old file is gone
        if st is not None:  # this write is not an outside change: record the file as the index now holds it
            c.execute("INSERT OR REPLACE INTO files(path, mtime_ns, size) VALUES(?,?,?)", st)
        self.conn.commit()

    def _delete(self, note_id: str) -> None:
        c = self.conn
        row = c.execute("SELECT rowid FROM notes WHERE id=?", (note_id,)).fetchone()
        if row is not None:
            if self.fts:
                c.execute("DELETE FROM notes_fts WHERE rowid=?", (row[0],))
            c.execute("DELETE FROM notes WHERE id=?", (note_id,))
        c.execute("DELETE FROM links WHERE src=?", (note_id,))
        c.execute("DELETE FROM note_modules WHERE id=?", (note_id,))

    def _insert(self, n: Note) -> None:
        c = self.conn
        rel = n.path.relative_to(self.vault.root).as_posix() if n.path else ""
        cur = c.execute(
            "INSERT INTO notes(id,path,type,title,body,project,modules,shesha_version,status,scope,source,created,"
            "updated,generated,supersedes,extra,read_tokens,discovery_tokens) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (n.id, rel, n.type, n.title, n.body, n.project, json.dumps(n.modules), n.shesha_version, n.status,
             n.scope, n.source, n.created, n.updated, 1 if n.generated else 0, n.supersedes,
             json.dumps(n.extra, sort_keys=True), *tokenomics.note_pair(n)))
        if self.fts:
            c.execute("INSERT INTO notes_fts(rowid,title,body) VALUES(?,?,?)", (cur.lastrowid, n.title, n.body))
        for m in sorted(set(n.modules)):
            c.execute("INSERT INTO note_modules(id,module) VALUES(?,?)", (n.id, m))
        for target in sorted({m.strip() for m in WIKILINK.findall(n.body)}):
            c.execute("INSERT INTO links(src,target) VALUES(?,?)", (n.id, target))

    def _guarded(self, what: str, fn, *args):
        """Run one data-file load inside a SAVEPOINT. A file of the wrong shape (hand-edited, a sync conflict) rolls back
        only its own rows and is logged under .shmem/logs/index.log; the notes and every other file still load."""
        c = self.conn
        c.execute("SAVEPOINT data_file")
        try:
            out = fn(*args)
        except Exception:  # noqa: BLE001 - a bad data file must never cost the notes
            c.execute("ROLLBACK TO data_file")
            c.execute("RELEASE data_file")
            log.log(self.vault.root, "index", f"skipped {what}: {traceback.format_exc().strip().splitlines()[-1]}")
            return None
        c.execute("RELEASE data_file")
        return out

    def _load_data_files(self) -> dict:
        root = self.vault.root
        own_modules: dict[str, set] = {}
        pins = items = 0
        for f in sorted((root / "projects").glob("*/_modules.json")):
            pins += self._guarded(_rel(root, f), self._load_modules_file, f, own_modules) or 0
        for f in sorted((root / "modules").glob("*/_inventory.json")):
            items += self._guarded(_rel(root, f), self._load_inventory_file, f) or 0
        entities = self._project_entities()
        forms = sum(self._guarded(f"entity forms of {project}", self._load_entity_forms, own_modules, {project: rows}) or 0
                    for project, rows in entities.items())
        code = self._load_code_files(own_modules)
        return {"pins": pins, "inventory_items": items, "entity_forms": forms, "code_items": code}

    def _load_modules_file(self, f: Path, own_modules: dict) -> int:
        data = _read_json(f)
        project = _s(data.get("project")) or f.parent.name
        own_modules[project] = {_s(m.get("module_name")) for m in _rows(data, "code_modules")
                                if _s(m.get("module_name")) not in ("", "...")}
        n = 0
        for m in _rows(data, "modules"):
            self.conn.execute("INSERT INTO pins VALUES(?,?,?,?,?)",
                              (project, _s(m.get("module")), _s(m.get("package_id")), _s(m.get("version")),
                               _s(m.get("source"))))
            n += 1
        return n

    def _load_inventory_file(self, f: Path) -> int:
        data = _read_json(f)
        module = _s(data.get("module")) or f.parent.name
        n = 0
        for it in _rows(data, "items"):
            risk = it.get("risk")
            risk = [risk] if isinstance(risk, str) else _strs(risk)
            self.conn.execute("INSERT INTO inventory VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                              (module, _s(it.get("package_id")), _s(it.get("package_version")), _s(it.get("item_type")),
                               _s(it.get("name")), _s(it.get("label")), _s(it.get("model_type")),
                               _s(it.get("written_into")), 1 if it.get("overwrite_risk") else 0, _s(it.get("path")),
                               "; ".join(risk)[:1000]))
            n += 1
        return n

    # ---------- project-level joins: entity forms and source facts ----------
    def _project_entities(self) -> dict:
        out: dict = {}
        for f in sorted((self.vault.root / "projects").glob("*/_entities.json")):
            data = _read_json(f)
            rows = [{**e, "class_name": e["class_name"], "full_namespace": _s(e.get("full_namespace"))}
                    for e in _rows(data, "entities") if isinstance(e.get("class_name"), str) and e["class_name"]]
            out[_s(data.get("project")) or f.parent.name] = rows
        return out

    def _inventory_for(self, project: str, own_modules: dict, item_types: tuple) -> list:
        """Inventory items a project actually gets: its pinned (module, version) pairs, plus its own code modules
        at any version (a project's own DLL inventory is never pinned)."""
        marks = ",".join("?" * len(item_types))
        own = sorted(own_modules.get(project, set()))
        own_marks = ",".join("?" * len(own)) or "''"
        sql = (f"SELECT i.* FROM inventory i WHERE i.item_type IN ({marks}) AND (i.module IN ({own_marks}) OR EXISTS "
               "(SELECT 1 FROM pins p WHERE p.project=? AND p.module=i.module AND p.version=i.package_version)) "
               "ORDER BY i.module, i.name, i.package_version")
        return self.conn.execute(sql, (*item_types, *own, project)).fetchall()

    def _load_entity_forms(self, own_modules: dict, entities: dict) -> int:
        n = 0
        for project, rows in entities.items():
            by_full = {f"{e['full_namespace']}.{e['class_name']}": e["class_name"] for e in rows if e.get("full_namespace")}
            by_name = {e["class_name"]: e["class_name"] for e in rows}
            for r in self._inventory_for(project, own_modules, ("form",)):
                mt = r["model_type"] or ""
                if not mt:
                    continue
                tail = mt.split(".")[-1]
                if mt in by_full:
                    entity, match = by_full[mt], "namespace"
                elif tail in by_name:
                    entity, match = tail, "class-name"
                else:
                    entity, match = tail, "framework"
                self.conn.execute("INSERT INTO entity_forms VALUES(?,?,?,?,?,?,?,?)",
                                  (project, entity, r["module"], r["name"], r["label"], r["package_version"], mt, match))
                n += 1
        return n

    def _code_item(self, project, kind, name, parent="", summary="", file="", data=None) -> None:
        self.conn.execute("INSERT INTO code_items VALUES(?,?,?,?,?,?,?)",
                          (project, kind, _s(name), _s(parent), _s(summary), _s(file),
                           json.dumps(data if isinstance(data, dict) else {}, sort_keys=True, ensure_ascii=False)))

    def _code_link(self, project, src_kind, src, rel, dst_kind, dst) -> None:
        self.conn.execute("INSERT INTO code_links VALUES(?,?,?,?,?,?)",
                          (project, src_kind, _s(src), rel, dst_kind, _s(dst)))

    def _load_code_files(self, own_modules: dict) -> int:
        """projects/*/_{services,permissions,migrations,validators,setting_defs}.json -> code_items and code_links.
        The joins across files happen here (permission required_by, config-item permissions and roles, entity
        links), so the extractor files stay pure source facts. Each project loads on its own: a file of the wrong
        shape costs that project's source facts, never another project's or the notes."""
        before = self.conn.execute("SELECT COUNT(*) FROM code_items").fetchone()[0]
        for pdir in sorted(p for p in (self.vault.root / "projects").glob("*") if p.is_dir()):
            files = {name: _read_json(pdir / f"_{name}.json") for name in CODE_FILES}
            if any(files.values()):
                self._guarded(f"source facts of projects/{pdir.name}", self._load_project_code, pdir, files, own_modules)
        return self.conn.execute("SELECT COUNT(*) FROM code_items").fetchone()[0] - before

    def _load_project_code(self, pdir: Path, files: dict, own_modules: dict) -> None:
        project = next((_s(d.get("project")) for d in files.values() if _s(d.get("project"))), pdir.name)
        required_by: dict[str, list] = {}
        for s in _rows(files["services"], "services"):
            name = _s(s.get("name"))
            endpoints = _rows(s, "endpoints")
            self._code_item(project, "service", name, "", s.get("summary"), s.get("file"),
                            {**{k: s.get(k) for k in ("assembly", "namespace", "base", "route_module", "authorize",
                                                      "entities")}, "endpoint_count": len(endpoints)})
            for e in _strs(s.get("entities")):
                self._code_link(project, "service", name, "uses", "entity", e)
            for ep in endpoints:
                self._code_item(project, "endpoint", ep.get("name"), name, ep.get("summary"), s.get("file"),
                                {k: ep.get(k) for k in ("http", "http_source", "route", "route_source", "returns",
                                                        "params", "authorize")})
                for perm in _strs(_d(ep.get("authorize")).get("permissions")):
                    self._code_link(project, "endpoint", f"{name}.{_s(ep.get('name'))}", "requires", "permission", perm)
                    required_by.setdefault(perm.lower(), []).append({"service": name, "endpoint": _s(ep.get("name")),
                                                                     "name": perm})
        self._load_permissions(project, files["permissions"], required_by, own_modules)
        tables = {t["table"].lower(): t for t in _rows(files["migrations"], "tables")
                  if isinstance(t.get("table"), str) and t["table"]}
        for m in _rows(files["migrations"], "migrations"):
            self._code_item(project, "migration", m.get("class"), "", m.get("summary"), m.get("file"),
                            {k: m.get(k) for k in ("number", "timestamp", "work_items", "ops", "assembly")})
            ops = _d(m.get("ops"))
            for rel, key in (("creates", "create_table"), ("alters", "alter_table")):
                for t in _strs(ops.get(key)):
                    entity = _s(_d(tables.get(t.lower())).get("entity"))
                    if entity:
                        self._code_link(project, "migration", m.get("class"), rel, "entity", entity)
        for t in tables.values():
            self._code_item(project, "table", t.get("table"), t.get("entity"), "", "",
                            {k: t.get(k) for k in ("entity", "entity_match", "created_in", "last_altered_in",
                                                   "migrations")})
        for v in _rows(files["validators"], "validators"):
            self._code_item(project, "validator", v.get("name"), v.get("target"), v.get("summary"), v.get("file"),
                            {k: v.get(k) for k in ("target", "target_kind", "rules")})
            if v.get("target_kind") == "entity" and _s(v.get("target")):
                self._code_link(project, "validator", v.get("name"), "validates", "entity", v.get("target"))
        forms = {_s(r["name"]).lower() for r in self._inventory_for(project, own_modules, ("form",))}
        for st in _rows(files["setting_defs"], "setting_defs"):
            text = " ".join(x for x in (_s(st.get("display_name")), _s(st.get("description"))) if x)
            self._code_item(project, "setting", st.get("name"), st.get("interface"), text, st.get("file"),
                            {k: st.get(k) for k in ("accessor", "category", "display_name", "description",
                                                    "value_type", "value_fields", "editor_form", "client_specific")})
            editor = _s(st.get("editor_form"))
            if editor and editor.lower() in forms:
                self._code_link(project, "setting", st.get("name"), "edited_by", "form", editor)

    def _load_permissions(self, project: str, data: dict, required_by: dict, own_modules: dict) -> None:
        """Code declarations merged with the permission-definition and role items the project's packages ship: one
        row per name (case-insensitive), with every source and the endpoints that require it."""
        perms = {p["name"].lower(): {**p, "sources": [x for x in _list(p.get("sources")) if isinstance(x, dict)]}
                 for p in _rows(data, "permissions") if isinstance(p.get("name"), str) and p["name"]}
        roles = {r["name"].lower(): {**r, "sources": [x for x in _list(r.get("sources")) if isinstance(x, dict)]}
                 for r in _rows(data, "roles") if isinstance(r.get("name"), str) and r["name"]}
        for r in self._inventory_for(project, own_modules, ("permission-definition", "role")):
            if not r["name"]:
                continue
            target = perms if r["item_type"] == "permission-definition" else roles
            row = target.setdefault(r["name"].lower(), {"name": r["name"], "label": "", "description": "", "summary": "",
                                                        "parent": "", "sources": []})
            if not row.get("label"):
                row["label"] = r["label"] or ""
            src = {"kind": "config-item", "module": r["module"], "package_version": r["package_version"]}
            if src not in row["sources"]:
                row["sources"].append(src)
        for key, refs in required_by.items():
            perms.setdefault(key, {"name": refs[0]["name"], "label": "", "description": "", "parent": "", "sources": []})
        for key, p in sorted(perms.items()):
            req = [{"service": r["service"], "endpoint": r["endpoint"]} for r in required_by.get(key, [])]
            self._code_item(project, "permission", p["name"], p.get("parent"), _s(p.get("description")) or p.get("label"),
                            "", {"label": _s(p.get("label")), "description": _s(p.get("description")),
                                 "parent": _s(p.get("parent")), "sources": p["sources"], "required_by": req})
        for key, r in sorted(roles.items()):
            self._code_item(project, "role", r["name"], "", _s(r.get("summary")) or r.get("label"), "",
                            {"sources": r["sources"]})

    # ---------- small queries shared by graph/brief/MCP ----------
    def pins_for_project(self, project: str) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM pins WHERE project=? ORDER BY module", (project,)).fetchall()
        return [dict(r) for r in rows]

    def projects_using(self, module: str) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM pins WHERE module=? ORDER BY project", (module,)).fetchall()
        return [dict(r) for r in rows]

    def row_to_note(self, row) -> Note:
        d = dict(row)
        n = Note(type=d["type"], title=d["title"], body=d["body"], id=d["id"], project=d["project"],
                 modules=json.loads(d["modules"] or "[]"), shesha_version=d["shesha_version"], status=d["status"],
                 scope=d["scope"], source=d["source"], created=d["created"], updated=d["updated"],
                 supersedes=d["supersedes"], generated=bool(d["generated"]),
                 extra=json.loads(d["extra"] or "{}"), path=self.vault.root / d["path"])
        return n


def _read_json(path: Path) -> dict:
    """A data file as a dict. Missing, unreadable, invalid or not a JSON object (a top-level array, a number): {}."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# Data files are written by the extractors but may be hand-edited or sync-conflicted: read every field by shape.
def _d(x) -> dict:
    return x if isinstance(x, dict) else {}


def _list(x) -> list:
    return x if isinstance(x, list) else []


def _rows(data, key: str) -> list[dict]:
    """The dict rows of data[key]; anything else (null, a string, a number, a null row) is skipped."""
    return [r for r in _list(_d(data).get(key)) if isinstance(r, dict)]


def _strs(x) -> list[str]:
    return [v for v in _list(x) if isinstance(v, str) and v]


def _s(x) -> str:
    """A value bound as SQL text: strings as is, numbers as text, anything else (null, a list, a dict) as ''."""
    if isinstance(x, str):
        return x
    if isinstance(x, (int, float)) and not isinstance(x, bool):
        return str(x)
    return ""


def _rel(root: Path, f: Path) -> str:
    try:
        return f.relative_to(root).as_posix()
    except ValueError:
        return str(f)
