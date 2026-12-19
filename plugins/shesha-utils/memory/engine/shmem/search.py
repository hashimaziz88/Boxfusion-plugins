"""Full-text search over the index: BM25 through FTS5, or a plain scan when FTS5 is unavailable.

Returns ids, titles and snippets. Full text comes only from `Vault.get` / `memory_get`.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from .index import Index

STOP = frozenset("a an and are as at be by do does for from has have how i if in into is it its of on or our "
                 "so that the their then there this to was we what when where which who why will with you your "
                 "can could should would please just also not no yes me my us".split())
TOKEN = re.compile(r"[A-Za-z0-9_]{2,}")
MIN_HITS_DEFAULT = 2
CANDIDATES = 300


@dataclass
class Hit:
    id: str
    title: str
    type: str
    project: str
    modules: list = field(default_factory=list)
    status: str = ""
    source: str = ""
    snippet: str = ""
    score: float = 0.0
    path: str = ""


def tokens(query: str) -> list[str]:
    seen, out = set(), []
    for t in TOKEN.findall(query or ""):
        t = t.lower()
        if t not in STOP and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def _snippet(body: str, toks: list[str], width: int = 160) -> str:
    flat = re.sub(r"\s+", " ", body).strip()
    low = flat.lower()
    pos = min((p for p in (low.find(t) for t in toks) if p >= 0), default=0)
    start = max(0, pos - 40)
    s = flat[start:start + width]
    return ("..." if start else "") + s + ("..." if start + width < len(flat) else "")


def _matched(text: str, toks: list[str]) -> int:
    words = set(re.findall(r"[a-z0-9_]+", text.lower()))
    return sum(1 for t in toks if any(w.startswith(t) for w in words))


def filters(index: Index, project=None, modules=None, type=None, version=None, status="accepted",
            exclude_types=(), exclude_generated=False) -> tuple[list, list]:
    """SQL conditions and parameters for the scope of a search. Shared by full-text and hybrid search, so
    both apply identical rules (status, type, project, linked modules, version)."""
    conds, params = [], []
    if status:
        conds.append("n.status = ?")
        params.append(status)
    if type:
        conds.append("n.type = ?")
        params.append(type)
    for t in exclude_types:
        conds.append("n.type != ?")
        params.append(t)
    if exclude_generated:
        conds.append("n.generated = 0")
    linked = sorted({m["module"] for m in index.pins_for_project(project)} | set(modules or [])) if project else sorted(modules or [])
    if project:
        # scope in SQL, so thousands of generated notes can never crowd a project's own notes out of the candidates
        marks = ",".join("?" * len(linked)) or "''"
        scope = ("(n.project = ? OR (n.project = '' AND EXISTS (SELECT 1 FROM note_modules nm WHERE nm.id = n.id "
                 f"AND nm.module IN ({marks}))) OR (n.project = '' AND n.shesha_version != '' "
                 "AND NOT EXISTS (SELECT 1 FROM note_modules nm WHERE nm.id = n.id)")
        params.append(project)
        params.extend(linked)
        if version:
            scope += " AND n.shesha_version = ?"
            params.append(version)
        conds.append(scope + "))")
    elif modules:
        marks = ",".join("?" * len(linked))
        conds.append(f"EXISTS (SELECT 1 FROM note_modules nm WHERE nm.id = n.id AND nm.module IN ({marks}))")
        params.extend(linked)
    return conds, params


def search(index: Index, query: str, project: str | None = None, modules: list | None = None,
           type: str | None = None, version: str | None = None, status: str | None = "accepted",
           exclude_types: tuple = (), exclude_generated: bool = False, limit: int = 10,
           min_hits: int | None = None) -> list[Hit]:
    toks = tokens(query)
    if not toks:
        return []
    min_hits = min(len(toks), MIN_HITS_DEFAULT) if min_hits is None else min_hits
    conds, params = filters(index, project, modules, type, version, status, exclude_types, exclude_generated)
    where = (" AND " + " AND ".join(conds)) if conds else ""
    if index.fts:
        match = " OR ".join(f'"{t}"*' for t in toks)
        sql = ("SELECT n.*, bm25(notes_fts, 8.0, 1.0) AS rank FROM notes_fts JOIN notes n ON n.rowid = notes_fts.rowid "
               f"WHERE notes_fts MATCH ?{where} ORDER BY rank, n.id LIMIT {CANDIDATES}")
        rows = index.conn.execute(sql, [match] + params).fetchall()
        scored = [(-r["rank"], r) for r in rows]
    else:
        sql = f"SELECT n.* FROM notes n WHERE 1=1{where}"
        scored = []
        for r in index.conn.execute(sql, params).fetchall():
            title, body = r["title"].lower(), r["body"].lower()
            s = sum(3.0 * title.count(t) + min(body.count(t), 5) for t in toks)
            if s > 0:
                scored.append((s, r))
        scored.sort(key=lambda x: (-x[0], x[1]["id"]))

    hits: list[Hit] = []
    for score, r in scored:
        if _matched(r["title"] + " " + r["body"], toks) < min_hits:
            continue
        hits.append(Hit(id=r["id"], title=r["title"], type=r["type"], project=r["project"],
                        modules=json.loads(r["modules"] or "[]"), status=r["status"], source=r["source"],
                        snippet=_snippet(r["body"], toks), score=float(score), path=r["path"]))
        if len(hits) >= limit:
            break
    return hits


CODE_KINDS = ("service", "endpoint", "permission", "role", "migration", "table", "validator", "setting")


def search_code(index: Index, query: str, project: str | None = None, kinds=None, limit: int = 10) -> list[dict]:
    """Source facts (services, endpoints, permissions, migrations, validators, settings) whose name or summary holds
    the query's words, ranked by how many words match (a name match counts double). A LIKE scan: a few thousand rows
    need no full-text table. Not used by the hooks."""
    toks = tokens(query)
    if not toks:
        return []
    conds, params = [], []
    for t in toks:
        conds.append("(lower(name) LIKE ? OR lower(parent) LIKE ? OR lower(summary) LIKE ?)")
        params += [f"%{t}%"] * 3
    sql = f"SELECT * FROM code_items WHERE ({' OR '.join(conds)})"
    if project:
        sql += " AND project = ?"
        params.append(project)
    kinds = [k for k in (kinds or []) if k in CODE_KINDS]
    if kinds:
        sql += f" AND kind IN ({','.join('?' * len(kinds))})"
        params += kinds
    scored = []
    for r in index.conn.execute(sql, params).fetchall():
        name, summary = f"{r['parent']} {r['name']}".lower(), (r["summary"] or "").lower()
        score = sum(2 if t in name else 1 for t in toks if t in name or t in summary)
        scored.append((score, r))
    scored.sort(key=lambda x: (-x[0], x[1]["kind"], x[1]["name"]))
    return [{"project": r["project"], "kind": r["kind"], "name": r["name"], "parent": r["parent"],
             "summary": _snippet(r["summary"] or "", toks) if r["summary"] else "", "file": r["file"],
             "data": json.loads(r["data"] or "{}"), "score": s} for s, r in scored[:limit]]
