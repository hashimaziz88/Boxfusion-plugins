"""Import a claude-mem SQLite database into the vault: observations become `observation` notes and session summaries
become `session` notes. Run: python -m shmem.importers.claude_mem --db <claude-mem.db> [--vault <path>] [--dry-run]

What it guarantees:
- Every note goes through `Vault.write_note`, so the vault's redaction, validation and routing apply.
- Ids are derived from claude-mem's own ids (cm-obs-<id>, cm-sum-<id>), so a second run rewrites nothing.
- Every note is accepted, generated and filed under a project: nothing lands in inbox/ as a candidate.
- The Hub sharing settings are only read, never written. A session note for a project that is opted in to Hub
  sharing would become shareable, so those are held back (and reported) unless --allow-shared-projects is given.
- The source database is opened read-only. Its rows are data: nothing in them is acted on.

claude-mem was used as a design reference only; nothing here is taken from its code.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from .. import config, share, tokenomics
from .. import vault as vault_mod
from ..observations import MAX_FACTS, MAX_FILES, MAX_ITEM, SECTION
from ..vault import Note, Vault

OBS_PREFIX = "cm-obs-"
SUM_PREFIX = "cm-sum-"
ID_WIDTH = 7  # zero-padded, so the last six characters (write_note's collision suffix) differ for every row

# claude-mem's free-form observation types -> shmem's seven kinds. Anything not listed is a discovery.
# The original type is always kept in the note's `cm_type`.
KIND_MAP = {
    "discovery": "discovery", "decision": "decision", "bugfix": "bugfix", "feature": "feature",
    "refactor": "refactor", "change": "change", "gotcha": "gotcha",
    "fix": "bugfix", "bug": "bugfix", "root-cause-fix": "bugfix", "critical_fix": "bugfix", "guard-fix": "bugfix",
    "security_note": "gotcha", "security_alert": "gotcha", "sensitive": "gotcha", "overconfidence": "gotcha",
    "warning": "gotcha", "regression": "gotcha", "failure": "gotcha", "error": "gotcha", "test-failure": "gotcha",
    "implementation": "feature", "feature-implementation": "feature", "enhancement": "feature",
    "improvement": "feature", "addition": "feature",
    "code-change": "change", "edit": "change", "update": "change", "configuration": "change",
    "config-update": "change", "configuration-update": "change", "documentation-update": "change",
    "technical_decision": "decision", "decision-documentation": "decision", "commitment": "decision",
}

SUMMARY_SECTIONS = (("investigated", "Investigated"), ("learned", "Learned"), ("completed", "Completed"),
                    ("next_steps", "Next steps"), ("notes", "Notes"))


# ---------- small helpers ----------
def _text(value) -> str:
    """Multi-line text with Unix newlines and no surrounding blank space (what write_note will read back)."""
    s = "" if value is None else str(value)
    return s.replace("\r\n", "\n").replace("\r", "\n").strip()


def _flat(value, limit: int | None = None) -> str:
    s = " ".join(str(value or "").split())
    return s if limit is None or len(s) <= limit else s[:limit - 3] + "..."


def _jlist(value) -> list[str]:
    """A claude-mem list column (a JSON array as text) as a list of non-empty one-line strings."""
    if value is None or value == "":
        return []
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        data = [value]
    if not isinstance(data, list):
        data = [data]
    out = [_flat(x) for x in data if isinstance(x, (str, int, float)) and _flat(x)]
    return list(dict.fromkeys(out))


def _local(created_at: str, epoch) -> datetime:
    """claude-mem stores UTC; the vault stores local time without an offset."""
    try:
        return datetime.fromisoformat(str(created_at).replace("Z", "+00:00")).astimezone().replace(tzinfo=None)
    except (TypeError, ValueError):
        e = float(epoch or 0)
        return datetime.fromtimestamp(e / 1000 if e > 1e11 else e)


def _stamp(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def obs_id(n: int) -> str:
    return f"{OBS_PREFIX}{n:0{ID_WIDTH}d}"


def sum_id(n: int) -> str:
    return f"{SUM_PREFIX}{n:0{ID_WIDTH}d}"


def kind_for(cm_type) -> str:
    return KIND_MAP.get(str(cm_type or "").strip().lower(), "discovery")


def project_for(raw, merged_into, mapping: dict) -> str:
    """claude-mem project -> vault project. An explicit mapping wins; otherwise a worktree name ("repo/branch")
    folds into its repo and the name is lower-cased, matching the resolver's naming. "" means skip."""
    name = str(merged_into or raw or "").strip()
    if name in mapping:
        return mapping[name]
    if raw in mapping:
        return mapping[raw]
    name = name.split("/", 1)[0].split("\\", 1)[0].strip()
    if name in mapping:  # a mapped repo also takes its worktrees
        return mapping[name]
    name = name.lower()
    return vault_mod.safe_name(name) if name else ""


@contextlib.contextmanager
def _clock(stamp: str):
    """write_note stamps `updated` with the time of the write. An imported record was last changed when claude-mem
    recorded it, and the session brief picks the "last session" by `updated`, so pin the clock to that time."""
    if not callable(getattr(vault_mod, "now_iso", None)):
        raise RuntimeError("shmem.vault.now_iso is gone: update the importer's clock pin")
    real = vault_mod.now_iso
    vault_mod.now_iso = lambda: stamp
    try:
        yield
    finally:
        vault_mod.now_iso = real


# ---------- reading the source ----------
def open_source(db) -> sqlite3.Connection:
    p = Path(db).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"no claude-mem database at {p}")
    c = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def _columns(c, table: str) -> set:
    return {r[1] for r in c.execute(f'PRAGMA table_info("{table}")')}


def _sessions(c) -> dict:
    """memory_session_id -> the Claude Code session id (content_session_id), when claude-mem recorded it."""
    if "sdk_sessions" not in {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}:
        return {}
    return {r["memory_session_id"]: r["content_session_id"] for r in
            c.execute("SELECT memory_session_id, content_session_id FROM sdk_sessions WHERE memory_session_id IS NOT NULL")}


def _get(row, key, cols):
    return row[key] if key in cols else None


# ---------- building notes ----------
def summary_note(row, cols, project: str, session: str) -> Note:
    when = _local(row["created_at"], row["created_at_epoch"])
    day = when.strftime("%Y-%m-%d")
    request = _text(_get(row, "request", cols))
    title = f"Session {day} {session[:8]}" + (f": {_flat(request, 90)}" if request else "")
    parts = [f"**Request:** {request}" if request else "**Request:** (not recorded)"]
    for key, label in SUMMARY_SECTIONS:
        val = _text(_get(row, key, cols))
        if val:
            parts.append(f"## {label}\n\n{val}")
    for key, label in (("files_read", "Files read"), ("files_edited", "Files edited")):
        files = _jlist(_get(row, key, cols))
        if files:
            parts.append(f"## {label}\n\n" + "\n".join(f"- `{f}`" for f in files))
    parts.append(f"Imported from claude-mem session summary {row['id']}.")
    extra = {"cm_id": row["id"], "session": session, "day": day, "prompt_number": row["prompt_number"] or 0}
    _keep_tokens(row, cols, extra)
    return Note(type="session", title=title, body="\n\n".join(parts), id=sum_id(row["id"]), project=project,
                status="accepted", scope="personal", source=f"claude-mem:summary:{row['id']}", created=_stamp(when),
                generated=True, extra=extra)


def _keep_tokens(row, cols, extra: dict) -> None:
    """claude-mem's own discovery_tokens figure, when it recorded one (zero or missing means no measurement)."""
    tokens = tokenomics.parse(_get(row, tokenomics.KEY, cols))
    if tokens is not None:
        extra[tokenomics.KEY] = tokens


def observation_note(row, cols, project: str, session: str, seq: int, session_note: str) -> Note:
    when = _local(row["created_at"], row["created_at_epoch"])
    narrative = _text(_get(row, "narrative", cols)) or _text(_get(row, "text", cols))
    subtitle = _flat(_get(row, "subtitle", cols))
    title = _flat(_get(row, "title", cols)) or subtitle or _flat(narrative, 100) or f"claude-mem observation {row['id']}"
    facts = _jlist(_get(row, "facts", cols))
    concepts = _jlist(_get(row, "concepts", cols))
    read, modified = _jlist(_get(row, "files_read", cols)), _jlist(_get(row, "files_modified", cols))
    files = list(dict.fromkeys(modified + read))
    body = narrative or subtitle or title
    if facts:
        body += SECTION + "Facts\n\n" + "\n".join(f"- {f}" for f in facts)
    if modified:
        body += SECTION + "Files modified\n\n" + "\n".join(f"- `{f}`" for f in modified)
    if read:
        body += SECTION + "Files read\n\n" + "\n".join(f"- `{f}`" for f in read)
    if concepts:
        body += SECTION + "Concepts\n\n" + ", ".join(concepts)
    if session_note:
        body += f"\n\nSession: [[{session_note}]]"
    cm_type = _flat(_get(row, "type", cols), 80)
    body += f"\n\nImported from claude-mem observation {row['id']} (type: {cm_type or 'none'})."
    extra = {"kind": kind_for(cm_type), "cm_type": cm_type, "cm_id": row["id"],
             "files": [_flat(f, MAX_ITEM) for f in files[:MAX_FILES]],
             "facts": [_flat(f, MAX_ITEM) for f in facts[:MAX_FACTS]],
             "session": session, "session_note": session_note, "day": when.strftime("%Y-%m-%d"), "seq": seq}
    if subtitle:
        extra["subtitle"] = _flat(subtitle, 300)
    if concepts:
        extra["concepts"] = [_flat(x, 80) for x in concepts[:12]]
    _keep_tokens(row, cols, extra)
    return Note(type="observation", title=title, body=body, id=obs_id(row["id"]), project=project, status="accepted",
                scope="personal", source=f"claude-mem:observation:{row['id']}", created=_stamp(when), generated=True,
                extra=extra)


# ---------- the import ----------
def plan_notes(c, mapping: dict, shared_cfg: dict | None, allow_shared: bool = False,
               max_obs: int | None = None, max_sum: int | None = None):
    """Yield (note, None) for each note to write, or (None, reason-dict) for each record held back or skipped."""
    sessions = _sessions(c)
    scols, ocols = _columns(c, "session_summaries"), _columns(c, "observations")
    merged_s = "merged_into_project" if "merged_into_project" in scols else "NULL"
    merged_o = "merged_into_project" if "merged_into_project" in ocols else "NULL"

    # summaries first: the observations link to them
    written_sums: dict = defaultdict(list)  # memory_session_id -> [(prompt_number, note id)]
    sql = f"SELECT *, {merged_s} AS _merged FROM session_summaries"
    sql += " WHERE id <= ?" if max_sum else ""
    for row in c.execute(sql + " ORDER BY created_at_epoch, id", (max_sum,) if max_sum else ()):
        project = project_for(row["project"], row["_merged"], mapping)
        if not project:
            yield None, {"table": "session_summaries", "id": row["id"], "reason": "no_project", "project": row["project"]}
            continue
        if shared_cfg is not None and not allow_shared and share.enabled(shared_cfg, project):
            yield None, {"table": "session_summaries", "id": row["id"], "reason": "project_shares_to_hub",
                         "project": project}
            continue
        msid = row["memory_session_id"]
        session = sessions.get(msid) or msid or f"summary-{row['id']}"
        written_sums[msid].append((row["prompt_number"] or 0, sum_id(row["id"])))
        yield summary_note(row, scols, project, str(session)), None

    seqs: Counter = Counter()
    sql = f"SELECT *, {merged_o} AS _merged FROM observations"
    sql += " WHERE id <= ?" if max_obs else ""
    for row in c.execute(sql + " ORDER BY created_at_epoch, id", (max_obs,) if max_obs else ()):
        project = project_for(row["project"], row["_merged"], mapping)
        if not project:
            yield None, {"table": "observations", "id": row["id"], "reason": "no_project", "project": row["project"]}
            continue
        msid = row["memory_session_id"]
        session = str(sessions.get(msid) or msid or f"observation-{row['id']}")
        seqs[session] += 1
        cands = written_sums.get(msid, [])
        pn = row["prompt_number"] or 0
        link = next((sid for p, sid in cands if p >= pn), cands[-1][1] if cands else "")
        yield observation_note(row, ocols, project, session, seqs[session], link), None


def run(vault_root, db, mapping: dict | None = None, dry_run: bool = False, allow_shared: bool = False,
        max_obs: int | None = None, max_sum: int | None = None) -> dict:
    v = Vault(Path(vault_root))
    if not dry_run:
        v.init()
    shared_cfg = None
    if v.exists():
        config.read_vault_settings(v.root)  # an unreadable settings file stops the import instead of reading as "off"
        shared_cfg = share.load(v.root)
    writes = Counter()
    real_write = v._atomic_write

    def counting_write(target, text):  # count real file writes: a second run must make none
        writes["files"] += 1
        return real_write(target, text)

    v._atomic_write = counting_write
    report = {"source_rows": {}, "notes": Counter(), "by_project": Counter(), "by_kind": Counter(),
              "held_back": Counter(), "held_back_ids": [], "skipped": Counter(), "files_written": 0, "dry_run": dry_run,
              "tokens_already_measured": 0}
    with contextlib.closing(open_source(db)) as c:
        for t, cap in (("observations", max_obs), ("session_summaries", max_sum)):
            q = f"SELECT COUNT(*) FROM {t}" + (" WHERE id <= ?" if cap else "")
            report["source_rows"][t] = c.execute(q, (cap,) if cap else ()).fetchone()[0]
        for note, held in plan_notes(c, mapping or {}, shared_cfg, allow_shared, max_obs, max_sum):
            if held:
                bucket = "held_back" if held["reason"] == "project_shares_to_hub" else "skipped"
                report[bucket][f"{held['table']}:{held['reason']}:{held['project']}"] += 1
                if bucket == "held_back":
                    report["held_back_ids"].append(sum_id(held["id"]))
                continue
            session = str(note.extra.get("session") or "")
            if tokenomics.KEY in note.extra and session and tokenomics.measured(v.root, session):
                note.extra.pop(tokenomics.KEY)  # shmem measured this session itself: keep one figure, not two
                report["tokens_already_measured"] += 1
            report["notes"][note.type] += 1
            report["by_project"][note.project] += 1
            if note.type == "observation":
                report["by_kind"][note.extra["kind"]] += 1
            if dry_run:
                continue
            with _clock(note.created):
                written = v.write_note(note)
            if tokenomics.KEY in note.extra and session:
                tokenomics.mark_imported(v.root, session)  # a later shmem measurement of this session stands down
            rel = Path(written.path).relative_to(v.root) if written.path else Path("inbox")
            if rel.parts[0] != "projects":  # never a candidate in inbox/, never outside a project
                raise RuntimeError(f"{note.id} was routed to {rel.as_posix()}; stopping")
    report["files_written"] = writes["files"]
    return {k: (dict(x) if isinstance(x, Counter) else x) for k, x in report.items()}


def _parse_map(items: list, map_file: str | None) -> dict:
    mapping = {}
    if map_file:
        mapping.update(json.loads(Path(map_file).read_text(encoding="utf-8")))
    for item in items or []:
        k, sep, val = item.partition("=")
        if not sep:
            raise SystemExit(f"--map needs name=project, got {item!r}")
        mapping[k] = val
    return {str(k): (vault_mod.safe_name(str(val).lower()) if val else "") for k, val in mapping.items()}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m shmem.importers.claude_mem", description=__doc__.split("\n")[0])
    ap.add_argument("--db", required=True, help="claude-mem SQLite file (a snapshot is safer than the live file)")
    ap.add_argument("--vault", help="vault folder (default: the configured vault)")
    ap.add_argument("--map", action="append", default=[], metavar="NAME=PROJECT",
                    help="map a claude-mem project to a vault project; an empty PROJECT skips it")
    ap.add_argument("--map-file", help="JSON object of claude-mem project -> vault project")
    ap.add_argument("--max-observation-id", type=int, help="import observations up to this id (a fixed watermark)")
    ap.add_argument("--max-summary-id", type=int, help="import session summaries up to this id")
    ap.add_argument("--allow-shared-projects", action="store_true",
                    help="also write session notes for projects that are opted in to Hub sharing")
    ap.add_argument("--dry-run", action="store_true", help="count and map only; write nothing")
    args = ap.parse_args(argv)
    try:
        vault_root = config.require_vault(args.vault)
    except config.VaultNotFound as exc:  # its own entry point, so it prints the CLI's message itself
        print(f"shmem: {exc}", file=sys.stderr)
        return 2
    rep = run(vault_root, args.db, _parse_map(args.map, args.map_file), args.dry_run, args.allow_shared_projects,
              args.max_observation_id, args.max_summary_id)
    print(json.dumps(rep, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
