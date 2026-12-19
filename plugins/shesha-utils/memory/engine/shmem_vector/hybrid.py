"""Hybrid search: FTS5 (BM25) and vector search, 30 candidates each, merged with Reciprocal Rank Fusion, then the
same scope filter as full-text search, then graph expansion (accepted linked notes, at most 3).

Exact names never go through vectors: entity, form and module names resolve through direct lookups first.
"""
from __future__ import annotations

import array
import hashlib
import json
import math
import re
import sqlite3
import time
from pathlib import Path

from shmem import config, graph
from shmem.search import Hit, filters, search as fts_search, tokens

from . import chunk
from .embed import DEFAULT_HOST, OllamaEmbedder, Unavailable

RRF_K = 60
CANDIDATES = 30
MAX_EXPANSION = 3
DEFAULT_MODEL = "qwen3-embedding:0.6b"
META = "index-meta.json"


def settings(eng) -> dict:
    return config.vault_settings(eng.vault.root)


def default_embedder(eng):
    s = settings(eng)
    return OllamaEmbedder(s.get("embed_model", DEFAULT_MODEL), s.get("embed_host", DEFAULT_HOST))


def _normalise(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def _blob(v: list[float]) -> bytes:
    return array.array("f", v).tobytes()


def _vec(blob: bytes) -> array.array:
    a = array.array("f")
    a.frombytes(blob)
    return a


def _cache(eng) -> sqlite3.Connection:
    c = sqlite3.connect(str(eng.vault.shmem_dir / "embed-cache.db"))
    c.execute("CREATE TABLE IF NOT EXISTS cache(model TEXT, h TEXT, vec BLOB, PRIMARY KEY(model, h))")
    return c


def build(eng, embedder=None, progress=None) -> dict:
    """(Re)build every vector. Cached by model and text hash, so only new or changed text is embedded."""
    embedder = embedder or default_embedder(eng)
    eng.ensure_index()
    conn = eng.index.conn
    conn.execute("DROP TABLE IF EXISTS vectors")
    conn.execute("CREATE TABLE vectors(chunk_id TEXT PRIMARY KEY, note_id TEXT, vec BLOB)")
    conn.execute("CREATE INDEX ix_vec_note ON vectors(note_id)")
    items = []
    for row in conn.execute("SELECT * FROM notes ORDER BY id").fetchall():
        for cid, text in chunk.chunks(eng.index.row_to_note(row)):
            items.append((cid, row["id"], text, hashlib.sha256(text.encode("utf-8")).hexdigest()))
    cache = _cache(eng)
    model = getattr(embedder, "model", "unknown")
    have = {h: b for h, b in cache.execute("SELECT h, vec FROM cache WHERE model=?", (model,))}
    missing = [(h, t) for _, _, t, h in items if h not in have]
    uniq = list({h: t for h, t in missing}.items())
    t0, dim = time.perf_counter(), 0
    for i in range(0, len(uniq), 64):
        batch = uniq[i:i + 64]
        for (h, _), vec in zip(batch, embedder.embed([t for _, t in batch])):
            blob = _blob(_normalise(vec))
            have[h] = blob
            cache.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?)", (model, h, blob))
        cache.commit()
        if progress:
            progress(min(i + 64, len(uniq)), len(uniq))
    for cid, nid, _, h in items:
        conn.execute("INSERT INTO vectors VALUES(?,?,?)", (cid, nid, have[h]))
        dim = len(have[h]) // 4
    conn.commit()
    cache.close()
    meta = {"model": model, "dim": dim, "chunks": len(items), "notes": len({i[1] for i in items}),
            "embedded_now": len(uniq), "seconds": round(time.perf_counter() - t0, 1),
            "built": time.strftime("%Y-%m-%dT%H:%M:%S")}
    (eng.vault.shmem_dir / META).write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return meta


def readiness(eng, embedder=None) -> tuple[bool, str]:
    """Is hybrid usable right now? (ok, reason)."""
    embedder = embedder or default_embedder(eng)
    meta = eng.vault.shmem_dir / META
    if not meta.exists():
        return False, "no vectors built: run `shmem-setup vector` or hybrid.build"
    info = json.loads(meta.read_text(encoding="utf-8"))
    if info.get("model") != getattr(embedder, "model", None):
        return False, f"vectors were built with {info.get('model')}, the configured model is {embedder.model}: rebuild"
    try:
        eng.index.conn.execute("SELECT 1 FROM vectors LIMIT 1")
    except sqlite3.Error:
        return False, "vectors table missing (the index was rebuilt): rebuild vectors"
    if not embedder.available():
        return False, f"embedding model {embedder.model} is not available from Ollama"
    return True, f"hybrid ready, model {info['model']}, {info['chunks']} chunks"


def needs_refresh(eng, embedder) -> str | None:
    """Why the vectors must be (re)built, or None when they are current. A rebuilt index, a new note or a new model all count."""
    meta = eng.vault.shmem_dir / META
    if not meta.exists():
        return "no vectors yet"
    info = json.loads(meta.read_text(encoding="utf-8"))
    if info.get("model") != getattr(embedder, "model", None):
        return "the embedding model changed"
    try:
        have = eng.index.conn.execute("SELECT COUNT(DISTINCT note_id) FROM vectors").fetchone()[0]
    except sqlite3.Error:
        return "the index was rebuilt"
    total = eng.index.conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
    return None if have == total else "notes were added or removed"


def ensure(eng, embedder) -> None:
    """Keep vectors current without a manual step: re-insert from the embedding cache and embed only what is new."""
    if not embedder.available():
        raise Unavailable(f"embedding model {embedder.model} is not available from Ollama")
    if needs_refresh(eng, embedder):
        build(eng, embedder)


def _exact_first(eng, query: str) -> list[str]:
    """Identifier-looking tokens (LoanApplication, Boxfusion.Dep, form-names) resolve by direct lookup, not vectors."""
    ids: list[str] = []
    c = eng.index.conn
    for tok in re.findall(r"[A-Za-z][\w.\-]{3,}", query):
        if not (re.search(r"[a-z][A-Z]", tok) or "." in tok or "-" in tok):
            continue
        for r in c.execute("SELECT id FROM notes WHERE type IN ('entity','module') AND lower(title)=lower(?) ORDER BY id", (tok,)):
            ids.append(r[0])
        for r in c.execute("SELECT id FROM notes WHERE type='config-item' AND status='accepted' AND lower(title) LIKE lower(?) "
                           "ORDER BY title LIMIT 5", (tok + " (%",)):
            ids.append(r[0])
    return list(dict.fromkeys(ids))


def _hit(row, snippet_from: str = "") -> Hit:
    body = " ".join(row["body"].split())
    return Hit(id=row["id"], title=row["title"], type=row["type"], project=row["project"],
               modules=json.loads(row["modules"] or "[]"), status=row["status"], source=row["source"],
               snippet=(snippet_from + body[:160]), path=row["path"])


def search_hybrid(eng, query: str, embedder=None, project=None, modules=None, type=None, version=None,
                  status="accepted", limit: int = 10, expand: bool = True, **_ignored) -> list[Hit]:
    embedder = embedder or default_embedder(eng)
    ensure(eng, embedder)
    index = eng.index
    fts = fts_search(index, query, project=project, modules=modules, type=type, version=version, status=status,
                 limit=CANDIDATES, min_hits=1)
    conds, params = filters(index, project, modules, type, version, status)
    qv = _normalise(embedder.embed([query])[0])
    where = (" AND " + " AND ".join(conds)) if conds else ""
    scored: dict[str, float] = {}
    for r in index.conn.execute(f"SELECT v.note_id, v.vec FROM vectors v JOIN notes n ON n.id = v.note_id WHERE 1=1{where}", params):
        v = _vec(r[1])
        s = sum(a * b for a, b in zip(qv, v))
        if s > scored.get(r[0], -2.0):
            scored[r[0]] = s
    vec_rank = [i for i, _ in sorted(scored.items(), key=lambda kv: (-kv[1], kv[0]))[:CANDIDATES]]

    fused: dict[str, float] = {}
    for rank, h in enumerate(fts):
        fused[h.id] = fused.get(h.id, 0.0) + 1.0 / (RRF_K + rank + 1)
    for rank, nid in enumerate(vec_rank):
        fused[nid] = fused.get(nid, 0.0) + 1.0 / (RRF_K + rank + 1)
    order = [i for i, _ in sorted(fused.items(), key=lambda kv: (-kv[1], kv[0]))]
    exact = _exact_first(eng, query)
    if exact:  # exact names still obey the same scope as everything else
        marks = ",".join("?" * len(exact))
        allowed = {r[0] for r in index.conn.execute(
            f"SELECT n.id FROM notes n WHERE n.id IN ({marks}){where}", [*exact, *params])}
        exact = [i for i in exact if i in allowed]
    order = list(dict.fromkeys(exact + order))[:limit]

    rows = {r["id"]: r for r in index.conn.execute(
        f"SELECT * FROM notes WHERE id IN ({','.join('?' * len(order))})", order)} if order else {}
    hits = [_hit(rows[i]) for i in order if i in rows]
    if expand and hits:
        seen = {h.id for h in hits}
        extra = []
        for h in hits[:3]:
            for nb in graph.neighbors(index, h.id, limit=5):
                if nb["id"] not in seen and len(extra) < MAX_EXPANSION:
                    seen.add(nb["id"])
                    extra.append(nb["id"])
        if extra:
            for r in index.conn.execute(f"SELECT * FROM notes WHERE id IN ({','.join('?' * len(extra))}) AND status='accepted'", extra):
                hits.append(_hit(r, "[related] "))
    return hits


def search(eng, query: str, **kw) -> list[Hit]:
    """The function `shmem search` and the MCP server call when retrieval_mode is hybrid."""
    return search_hybrid(eng, query, **kw)
