"""Token savings ("tokenomics"): what a note cost to discover against what it costs to read. One owner of these rules.

- discovery_tokens: the tokens a session really spent, read once from its transcripts by the single extraction pass
  (no model call): per assistant message, input_tokens + cache_creation_input_tokens + output_tokens. Cache reads are
  not counted. The transcripts are the session's own `<session>.jsonl` and every `*.jsonl` its subagents and workflows
  wrote under `<session>/` (`subagents/`, `subagents/workflows/wf_*/`). Claude Code writes one JSONL line per content
  block, each repeating the message's usage, so a message is counted once (by message id, the last line wins).
  A resumed session's file repeats its predecessor's messages with the same message ids, so each message id is counted
  once per vault: the ids a measured session was credited with are kept in a ledger (.shmem/state/tokens/<sid>.ids)
  and a later session skips them. The total is spread over the notes, observations and summary the session produced
  (integer split, remainder to the session summary) and kept as the flat frontmatter key `discovery_tokens`, a
  positive integer no larger than MAX (the Hub stores it as a 32-bit int). Notes imported from claude-mem keep
  claude-mem's own figure. A note with no measurement has none.
- read_tokens: computed, never stored in frontmatter: ceil(len(title + body) / 4). Kept in the index.
- savings of a set of notes = sum(discovery_tokens) - sum(read_tokens), over the notes that have discovery_tokens;
  the percentage is savings / discovery.

Used by vault (value check), session_extract, the claude-mem importer, index, brief, `shmem load`, `shmem status`,
`shmem findings`, the viewer payload, sync and `shmem tokens`. Standard library only; imports no other shmem module
at load time (vault imports this one).
"""
from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

KEY = "discovery_tokens"
USAGE_FIELDS = ("input_tokens", "cache_creation_input_tokens", "output_tokens")  # cache_read_input_tokens: not counted
NOT_KNOWLEDGE = ("config-item", "entity", "project", "module")  # catalogue notes: read from packages, never discovered
MAX = 2_147_483_647  # the Hub's NoteImportDto.DiscoveryTokens is a C# int?: a larger value could not sync
LEDGER_WAIT_S, LEDGER_STALE_S = 10.0, 60.0


# ---------- values ----------
def parse(value) -> int | None:
    """A stored discovery_tokens value as an int in 1..MAX, or None (absent, malformed, zero, negative or too large).
    Never raises: a hand-edited note ('\u00b2', a 20-digit figure) must not stop an index rebuild."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 < value <= MAX else None
    if isinstance(value, str):
        s = value.strip()
        # ASCII digits only: str.isdigit() is also True for '\u00b2' and '\u2460', which int() rejects
        if s and len(s) <= len(str(MAX)) and s.isascii() and s.isdigit():
            n = int(s)
            return n if 0 < n <= MAX else None
    return None


def discovery(note) -> int | None:
    """The discovery_tokens of a Note (from its frontmatter extras)."""
    extra = getattr(note, "extra", None)
    return parse(extra.get(KEY)) if isinstance(extra, dict) else None


def read_tokens(title: str, body: str) -> int:
    """ceil(len(title + body) / 4): the rough cost of reading a note in full."""
    return (len(str(title or "") + str(body or "")) + 3) // 4


# ---------- measuring a session ----------
def transcript_files(transcript_path) -> list[Path]:
    """The session's own transcript, then every JSONL its subagents and workflows wrote under `<session>/`."""
    main = Path(transcript_path)
    side = main.with_suffix("")
    extra: list[Path] = []
    try:
        if side.is_dir():
            extra = sorted(p for p in side.rglob("*.jsonl") if p.is_file())
    except OSError:
        extra = []
    return [main] + extra


def _read_usage(path: Path, file_no: int, per_message: dict) -> None:
    with open(path, encoding="utf-8", errors="replace") as fh:
        for i, line in enumerate(fh):
            if '"usage"' not in line:  # cheap filter: most lines are user turns, attachments, snapshots
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict) or d.get("type") != "assistant":
                continue
            msg = d.get("message") if isinstance(d.get("message"), dict) else {}
            usage = msg.get("usage")
            if not isinstance(usage, dict):
                continue
            key = next((k for k in (msg.get("id"), d.get("requestId"), d.get("uuid")) if isinstance(k, str) and k), None)
            # with no id at all, a key private to this file and line: it never enters the vault-wide ledger
            per_message[key if key else (file_no, i)] = sum(_count(usage.get(f)) for f in USAGE_FIELDS)


def session_messages(transcript_path) -> dict | None:
    """{message id: tokens} over the session's transcripts. None when its own transcript is missing or unreadable.
    A subagent or workflow file that cannot be read is skipped."""
    per_message: dict = {}
    for no, path in enumerate(transcript_files(transcript_path)):
        try:
            _read_usage(path, no, per_message)
        except (OSError, TypeError, ValueError):
            if no == 0:
                return None
    return per_message


def session_usage(transcript_path) -> int | None:
    """The tokens a session spent, from its transcripts (its own file plus its subagents' and workflows'). None when
    the file is missing, unreadable or holds no usage. Counts this session alone; `measure` applies the vault ledger."""
    per_message = session_messages(transcript_path)
    total = sum(per_message.values()) if per_message else 0
    return total if total > 0 else None


# ---------- one count per message id across the vault ----------
def _ledger_dir(vault_root) -> Path:
    return Path(vault_root, ".shmem", "state", "tokens")


def _ledger_name(session_id: str) -> str:
    from .vault import safe_name
    return f"{safe_name(session_id)}.ids"


@contextmanager
def _ledger_lock(vault_root):
    """One measurer at a time across processes. Yields False when the lock cannot be had in time."""
    d = _ledger_dir(vault_root)
    lock = d / "ledger.lock"
    fd = None
    try:
        d.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + LEDGER_WAIT_S
        while fd is None:
            try:
                fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    if time.time() - lock.stat().st_mtime > LEDGER_STALE_S:  # left behind by a crashed measurer
                        lock.unlink()
                        continue
                except OSError:
                    pass
                if time.monotonic() > deadline:
                    break
                time.sleep(0.02)
    except OSError:
        fd = None
    try:
        yield fd is not None
    finally:
        if fd is not None:
            os.close(fd)
            try:
                lock.unlink()
            except OSError:
                pass


@contextmanager
def _no_lock():
    yield True


def measured(vault_root, session_id: str) -> bool:
    """True when shmem already credited this session with its own measured spend."""
    return (_ledger_dir(vault_root) / _ledger_name(session_id)).is_file()


def _import_mark(vault_root, session_id: str) -> Path:
    from .vault import safe_name
    return _ledger_dir(vault_root) / f"{safe_name(session_id)}.imported"


def imported(vault_root, session_id: str) -> bool:
    """True when a claude-mem import already brought this session's own figure into the vault."""
    return _import_mark(vault_root, session_id).is_file()


def mark_imported(vault_root, session_id: str) -> None:
    f = _import_mark(vault_root, session_id)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("claude-mem\n", encoding="utf-8")


def claimed_ids(vault_root, exclude: str | None = None) -> set:
    """Every message id a measured session of this vault was credited with, except `exclude`'s own."""
    d = _ledger_dir(vault_root)
    skip = _ledger_name(exclude) if exclude else None
    out: set = set()
    if not d.is_dir():
        return out
    for f in d.iterdir():
        if f.suffix != ".ids" or f.name == skip or not f.is_file():
            continue
        try:
            out.update(x for x in f.read_text(encoding="utf-8").splitlines() if x)
        except OSError:
            continue
    return out


def _claim(vault_root, session_id: str, ids) -> None:
    f = _ledger_dir(vault_root) / _ledger_name(session_id)
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text("".join(f"{i}\n" for i in sorted(ids)), encoding="utf-8")
    os.replace(tmp, f)


def measure(vault_root, session_id: str, transcript_path, use, seen: set | None = None, record: bool = True) -> int | None:
    """What this session spent that no other measured session of the vault was credited with.

    Under the vault's ledger lock: read the session's messages, drop the ids other sessions already claimed (and any
    in `seen`, a caller's in-memory set for a dry run), and call `use(total)`, which spreads the total over the notes
    and returns whether any note took a share. Only then are the ids claimed (written when `record`, and added to
    `seen`). Returns the total (0 when every message was already counted), or None when there is no usage or the
    lock could not be had (no figure is better than a double count)."""
    if imported(vault_root, session_id):
        return None  # a claude-mem import already counted this session: one figure per session, never two
    per_message = session_messages(transcript_path)
    if not per_message or sum(per_message.values()) <= 0:
        return None
    with (_ledger_lock(vault_root) if record else _no_lock()) as locked:  # a dry run reads the ledger, never writes
        if not locked:
            return None
        taken = claimed_ids(vault_root, exclude=session_id) | (seen or set())
        mine = {k: v for k, v in per_message.items() if k not in taken}
        total = sum(mine.values())
        if total > 0 and use(total):
            ids = {k for k in mine if isinstance(k, str)}
            if seen is not None:
                seen.update(ids)
            if record:
                try:
                    _claim(vault_root, session_id, ids)
                except OSError:
                    pass
        return total


def _count(v) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def split(total: int, items: int, has_summary: bool) -> tuple[list[int], int]:
    """Integer split of a session's total over everything it produced: its notes, its observations and its summary
    (the summary is one of the notes, so the session brief's "last session" carries a real share). The remainder goes
    to the summary; with no summary, to the first item. Returns (one share per item, the summary's share)."""
    parts = max(items, 0) + (1 if has_summary else 0)
    if parts == 0:
        return [], 0
    each, rest = divmod(total, parts)
    shares = [each] * max(items, 0)
    if has_summary:
        return shares, each + rest
    shares[0] += rest
    return shares, 0


def assign(total: int | None, items: list, summary=None) -> int:
    """Set discovery_tokens on the Notes of one session before they are written. Returns how many got a value.
    A zero share is left unset (zero is no measurement)."""
    if not total or total <= 0 or (not items and summary is None):
        return 0
    shares, rest = split(total, len(items), summary is not None)
    done = 0
    for n, share in zip(items, shares):
        if share > 0:
            n.extra[KEY] = share
            done += 1
    if summary is not None and rest > 0:
        summary.extra[KEY] = rest
        done += 1
    return done


# ---------- adding up ----------
def totals(notes: int, measured: int, read_all: int, read_measured: int, discovered: int) -> dict:
    savings = discovered - read_measured
    return {"notes": notes, "measured": measured, "read_tokens": read_all, "read_tokens_measured": read_measured,
            "discovery_tokens": discovered, "savings": savings if measured else 0,
            "percent": round(savings * 100 / discovered) if discovered > 0 else None}


def summarize(pairs) -> dict:
    """pairs: (read_tokens, discovery_tokens or None) for each note of a set."""
    n = m = r_all = r_m = disc = 0
    for read, found in pairs:
        n += 1
        r_all += read or 0
        found = parse(found)
        if found is not None:
            m += 1
            r_m += read or 0
            disc += found
    return totals(n, m, r_all, r_m, disc)


def note_pair(note) -> tuple[int, int | None]:
    """(read tokens, discovery tokens or None) for the index. Never raises: one odd note must not empty the index."""
    try:
        read = read_tokens(note.title, note.body)
    except Exception:  # noqa: BLE001
        read = 0
    try:
        found = discovery(note)
    except Exception:  # noqa: BLE001
        found = None
    return read, found


def for_ids(index, ids) -> dict:
    """The summary of the notes with these ids, from the index columns (fast enough for the SessionStart hook)."""
    ids = list(dict.fromkeys(i for i in ids if i))
    pairs = []
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        pairs += [(r[0], r[1]) for r in index.conn.execute(
            f"SELECT read_tokens, discovery_tokens FROM notes WHERE id IN ({','.join('?' * len(chunk))})", chunk)]
    return summarize(pairs)


def report(index, project: str | None = None) -> dict:
    """Per project and overall, over knowledge notes (catalogue notes are left out: nothing discovered them)."""
    marks = ",".join("?" * len(NOT_KNOWLEDGE))
    sql = ("SELECT project, COUNT(*), COUNT(discovery_tokens), COALESCE(SUM(read_tokens), 0), "
           "COALESCE(SUM(CASE WHEN discovery_tokens IS NOT NULL THEN read_tokens END), 0), "
           f"COALESCE(SUM(discovery_tokens), 0) FROM notes WHERE type NOT IN ({marks})")
    args: list = list(NOT_KNOWLEDGE)
    if project:
        sql += " AND project = ?"
        args.append(project)
    rows = index.conn.execute(sql + " GROUP BY project ORDER BY project", args).fetchall()
    projects = [{"project": r[0] or "", **totals(*(int(x or 0) for x in r[1:]))} for r in rows]
    overall = totals(*(sum(p[k] for p in projects) for k in
                       ("notes", "measured", "read_tokens", "read_tokens_measured", "discovery_tokens")))
    return {"projects": projects, "overall": overall}


# ---------- words ----------
def short(n: int) -> str:
    """~3.1k style: 850, 3.1k, 48k, 1.2M. The unit is picked from the rounded figure, so 9,960 is '10k' (not
    '10.0k') and 999,500 is '1.0M' (not '1000k')."""
    n = int(n or 0)
    a, sign = abs(n), "-" if n < 0 else ""
    if a < 1000:
        return str(n)
    k = f"{a / 1000:.1f}"
    if float(k) < 10:
        return f"{sign}{k}k"
    if round(a / 1000) < 1000:
        return f"{sign}{round(a / 1000)}k"
    return f"{sign}{a / 1_000_000:.1f}M"


def _saving(s: dict) -> str:
    if s["savings"] >= 0:
        return f"saves ~{short(s['savings'])}, {s['percent']}%"
    return f"no saving: reading costs ~{short(-s['savings'])} more"


def line(s: dict, verb: str = "Loaded") -> str:
    """One sentence for the brief and `shmem load`. '' for an empty set."""
    n = s["notes"]
    if not n:
        return ""
    head = f"{verb} {n} note{'s' if n != 1 else ''}: ~{short(s['read_tokens'])} tokens to read"
    if not s["measured"]:
        return head + " (no discovery cost recorded for them)."
    if s["measured"] == n:
        return head + f", ~{short(s['discovery_tokens'])} it took to discover them ({_saving(s)})."
    return (head + f"; {s['measured']} of them took ~{short(s['discovery_tokens'])} to discover "
            f"(read ~{short(s['read_tokens_measured'])}, {_saving(s)}).")


def scope_line(s: dict, project: str | None) -> str:
    """The totals line `shmem load` always prints, for the project's knowledge notes (or the whole vault)."""
    return f"Token savings for {project or 'all projects'}: {status_text(s, hint=False)}."


def status_text(s: dict, hint: bool = True) -> str:
    if not s["measured"]:
        return f"no discovery cost recorded yet ({s['notes']} notes" + ("; `shmem tokens backfill`)" if hint else ")")
    return (f"{s['measured']} measured note{'s' if s['measured'] != 1 else ''} took ~{short(s['discovery_tokens'])} to discover, "
            f"~{short(s['read_tokens_measured'])} to read ({_saving(s)})")


# ---------- backfill ----------
def transcripts_root() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    return Path(base) / "projects"


def find_transcript(root: Path, session: str) -> Path | None:
    if not session or not root.is_dir():
        return None
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        f = d / f"{session}.jsonl"
        if f.is_file():
            return f
    return None


def _extracted_sessions(vault_root: Path) -> set:
    d = Path(vault_root, ".shmem", "state", "extracted")
    return {f.name for f in d.iterdir() if f.is_file() and not f.name.endswith(".lock")} if d.is_dir() else set()


def backfill(eng, root: Path | None = None, dry_run: bool = False) -> dict:
    """Fill discovery_tokens for sessions already extracted whose transcript is still on this machine. Notes that
    already have a value (a claude-mem import, an earlier fill) are never touched, and `updated` is kept as it was.
    Sessions are measured oldest transcript first, through the same vault ledger as extraction, so a message a resumed
    session repeats is counted once; `counted_elsewhere` is a session whose every message was already counted."""
    from .observations import session_note_id
    eng.ensure_index()
    root = Path(root) if root else transcripts_root()
    by_session: dict = {}
    for r in eng.index.conn.execute("SELECT id, source, discovery_tokens FROM notes WHERE source LIKE 'session:%'"):
        by_session.setdefault(r["source"][len("session:"):], []).append((r["id"], r["discovery_tokens"]))
    sessions = sorted(_extracted_sessions(eng.vault.root) | set(by_session))
    out = {"sessions": len(sessions), "filled_sessions": 0, "filled_notes": 0, "discovery_tokens": 0,
           "transcripts_missing": 0, "already_measured": 0, "no_notes": 0, "no_usage": 0, "counted_elsewhere": 0,
           "dry_run": dry_run, "missing": []}
    todo = []
    for sid in sessions:
        rows = by_session.get(sid, [])
        if not rows:
            out["no_notes"] += 1
            continue
        if any(parse(d) is not None for _, d in rows):
            out["already_measured"] += 1
            continue
        path = find_transcript(root, sid)
        if path is None:
            out["transcripts_missing"] += 1
            out["missing"].append(sid)
            continue
        try:
            when = path.stat().st_mtime
        except OSError:
            when = 0.0
        todo.append((when, sid, path, rows))
    seen: set = set()  # ids claimed earlier in this run (a dry run writes no ledger)
    for _, sid, path, rows in sorted(todo):
        notes = [n for n in (eng.vault.get(i) for i, _ in sorted(rows)) if n is not None]
        summary = next((n for n in notes if n.id == session_note_id(sid)), None)
        items = [n for n in notes if n is not summary]
        filled = [0]

        def use(total, items=items, summary=summary, filled=filled):
            filled[0] = assign(total, items, summary)
            return filled[0] > 0

        total = measure(eng.vault.root, sid, path, use, seen=seen, record=not dry_run)
        if total is None:
            out["no_usage"] += 1
            continue
        if total == 0:
            out["counted_elsewhere"] += 1
            continue
        if not dry_run:
            for n in notes:
                if KEY in n.extra:
                    eng.write_note(n, keep_updated=True)
        out["filled_sessions"] += 1
        out["filled_notes"] += filled[0]
        out["discovery_tokens"] += total
    out["missing"] = out["missing"][:20]
    return out


# ---------- `shmem tokens` ----------
def _table(rep: dict) -> str:
    head = f"{'project':<32} {'notes':>6} {'measured':>8} {'read':>8} {'discovery':>10} {'saves':>8} {'%':>5}"
    out = [head, "-" * len(head)]
    for p in rep["projects"] + [{**rep["overall"], "project": "overall"}]:
        pct = "" if p["percent"] is None else f"{p['percent']}"
        out.append(f"{(p['project'] or '(no project)')[:32]:<32} {p['notes']:>6} {p['measured']:>8} "
                   f"{'~' + short(p['read_tokens_measured']):>8} {'~' + short(p['discovery_tokens']):>10} "
                   f"{'~' + short(p['savings']):>8} {pct:>5}")
    out.append("")
    out.append("read = tokens to read the measured notes in full; discovery = tokens their sessions spent finding them.")
    if not rep["overall"]["measured"]:
        out.append("Nothing measured yet: new sessions are measured at extraction; `shmem tokens backfill` fills old ones.")
    return "\n".join(out)


def run(args) -> int:
    from . import config
    from .api import Engine
    s = config.load(vault_override=getattr(args, "vault", None))
    config.require_vault(settings=s)
    with Engine(s.vault_path) as eng:
        if getattr(args, "action", "show") == "backfill":
            res = backfill(eng, getattr(args, "transcripts", None), dry_run=getattr(args, "dry_run", False))
            print(json.dumps(res, indent=2))
            return 0
        eng.ensure_index()
        rep = report(eng.index, getattr(args, "project", None))
    print(json.dumps(rep, indent=2) if getattr(args, "json", False) else _table(rep))
    return 0
