"""Tool-use capture: one compact, redacted JSON line per tool call, appended to <vault>/.shmem/state/obs/<sid>.jsonl.

It runs after every tool call, so it must start fast: it imports only os, json, re, time and the redaction module.
That is why it reads the three settings it needs from the environment itself instead of importing `config` (whose
import alone costs more than this whole hook). `settings_from_env` mirrors `config.load` for those three keys, and
tests/test_observations.py checks the two agree. No model call, no index, no project lookup here: the extraction
worker already knows the session's project. The extraction pass reads this log once, then deletes it.
"""
from __future__ import annotations

import json
import os
import re
import time

from . import redact

MAX_FILE_BYTES = 256 * 1024   # per session; one marker line is written when the cap is reached, then nothing
MAX_TEXT = 160                # command, pattern, query or error kept per line, after redaction
MAX_FILES = 8
PRE_CUT = 4000                # redact this much of a long input, then cut to MAX_TEXT: a cut token is never kept
TEXT_KEYS = ("command", "pattern", "query", "url", "description", "skill", "subagent_type")
FILE_KEYS = ("file_path", "notebook_path", "path")
LEADING_CD = re.compile(r'^\s*cd\s+(?:"[^"]*"|\'[^\']*\'|\S+)\s*(?:&&|;)\s*')  # the folder is noise; the command is the point


def _on(value, default: bool) -> bool:  # same rule as config._bool
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def settings_from_env(env=None) -> tuple[bool, str, bool]:
    """(memory_enabled, vault_path, auto_extract), read with the same precedence as `config.load`."""
    e = os.environ if env is None else env
    enabled = _on(e.get("SHMEM_ENABLED", e.get("CLAUDE_PLUGIN_OPTION_MEMORY_ENABLED")), False)
    vault = e.get("SHMEM_VAULT") or e.get("CLAUDE_PLUGIN_OPTION_VAULT_PATH") or ""
    auto = _on(e.get("CLAUDE_PLUGIN_OPTION_AUTO_EXTRACT"), True)
    return enabled, os.path.expanduser(vault) if vault else "", auto


def safe_name(name: str) -> str:
    """Same result as `vault.safe_name` (tests check it), without importing vault.py."""
    parts = re.split(r"[\\/]+", name or "")
    last = next((p for p in reversed(parts) if p not in ("", ".", "..")), "")
    s = re.sub(r"[^A-Za-z0-9._\- ]+", "-", last).strip(" .-")
    return s.replace(" ", "-") or "unnamed"


def log_path(vault_root, session_id: str) -> str:
    return os.path.join(str(vault_root), ".shmem", "state", "obs", f"{safe_name(session_id)}.jsonl")


def _clean(text, limit: int = MAX_TEXT) -> str:
    """Redact first, then shorten: a secret is never cut into a fragment the patterns no longer recognise."""
    s = " ".join(str(text)[:PRE_CUT].split())
    s = redact.redact(s)[0]
    return s if len(s) <= limit else s[:limit - 3] + "..."


def _rel(path: str, cwd: str) -> str:
    p = str(path).replace("\\", "/")
    base = (cwd or "").replace("\\", "/").rstrip("/")
    if base and p.lower().startswith(base.lower() + "/"):
        p = p[len(base) + 1:]
    return _clean(p, 200)


def record(payload: dict) -> dict:
    """The line for one tool call. Never the file contents, the edit text or the tool's output."""
    ti = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    cwd = str(payload.get("cwd") or "")
    files = []
    for k in FILE_KEYS:
        v = ti.get(k)
        if isinstance(v, str) and v and len(files) < MAX_FILES:
            files.append(_rel(v, cwd))
    for e in (ti.get("edits") or [])[:MAX_FILES] if isinstance(ti.get("edits"), list) else []:
        v = e.get("file_path") if isinstance(e, dict) else None
        if isinstance(v, str) and v and len(files) < MAX_FILES:
            files.append(_rel(v, cwd))
    rec = {"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "tool": _clean(payload.get("tool_name") or "?", 80)}
    failed = payload.get("hook_event_name") == "PostToolUseFailure" or "error" in payload
    rec["ok"] = not failed
    if files:
        rec["files"] = list(dict.fromkeys(files))
    text = next((ti[k] for k in TEXT_KEYS if isinstance(ti.get(k), str) and ti.get(k)), "")
    if text:
        rec["cmd"] = _clean(LEADING_CD.sub("", text, count=1) if ti.get("command") == text else text)
    if failed:
        rec["err"] = "interrupted" if payload.get("is_interrupt") else _clean(payload.get("error") or "error")
    return rec


def append(vault_root, session_id: str, rec: dict) -> bool:
    """One O_APPEND write per line, so parallel tool calls never interleave. False when capped or not written."""
    path = log_path(vault_root, session_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    line = (json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        if os.fstat(fd).st_size + len(line) > MAX_FILE_BYTES:
            try:  # the first call over the cap writes one marker line; the flag file makes it exactly one
                os.close(os.open(path + ".capped", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            except FileExistsError:
                return False
            line = (json.dumps({"t": rec.get("t", ""), "capped": True}) + "\n").encode("utf-8")
        os.write(fd, line)
        return True
    finally:
        os.close(fd)


def main(stream, env=None) -> None:
    """Hook entry for PostToolUse and PostToolUseFailure. Fails open: errors go to the vault log, never stdout."""
    enabled, vault, auto = settings_from_env(env)
    if not (enabled and auto and vault and os.path.isdir(vault)):
        return
    try:
        raw = stream.read()
        payload = json.loads(raw) if raw.strip() else {}
        sid = payload.get("session_id") if isinstance(payload, dict) else ""
        if sid:
            append(vault, sid, record(payload))
    except Exception:
        from .log import log_exception
        log_exception(vault, "hooks")


# ---------- reading side (the extraction worker) ----------
def read(vault_root, session_id: str) -> list[dict]:
    try:
        with open(log_path(vault_root, session_id), encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


def digest(records: list[dict], max_chars: int = 8000) -> str:
    """The capture as compact text lines for the extraction prompt: time, tool, outcome, files, command."""
    lines = []
    for r in records:
        if r.get("capped"):
            lines.append(f"{str(r.get('t', ''))[11:16]} (capture limit reached; later tool calls not recorded)")
            continue
        parts = [str(r.get("t", ""))[11:16], str(r.get("tool", "?")), "ok" if r.get("ok", True) else "ERROR"]
        if r.get("files"):
            parts.append(" ".join(str(f) for f in r["files"]))
        if r.get("cmd"):
            parts.append(f"`{r['cmd']}`")
        if r.get("err"):
            parts.append(f"error: {r['err']}")
        lines.append(" ".join(parts))
    text = "\n".join(lines)
    if len(text) > max_chars:
        head = max_chars // 3
        text = text[:head] + "\n[... middle of tool log omitted ...]\n" + text[-(max_chars - head):]
    return text


def session_day(records: list[dict]) -> str:
    """The day the session ended, from its last captured call ('' when nothing was captured)."""
    days = [str(r.get("t", ""))[:10] for r in records if len(str(r.get("t", ""))) >= 10]
    return max(days) if days else ""


def day_for(records: list[dict], files: list[str]) -> str:
    """The day of the last captured call that touched one of these files ('' when none did). A long session spans
    days, so an observation is dated by its own files. The model often shortens paths, so match on path endings."""
    wanted = [f.replace("\\", "/").strip("/").lower() for f in files if f]
    best = ""
    for r in records:
        t = str(r.get("t", ""))
        if len(t) < 10 or t[:10] <= best:
            continue
        for f in r.get("files") or []:
            got = str(f).replace("\\", "/").lower()
            if any(got == w or got.endswith("/" + w) or w.endswith("/" + got) for w in wanted):
                best = t[:10]
                break
    return best


def remove(vault_root, session_id: str) -> None:
    for p in (log_path(vault_root, session_id), log_path(vault_root, session_id) + ".capped"):
        try:
            os.remove(p)
        except OSError:
            pass
