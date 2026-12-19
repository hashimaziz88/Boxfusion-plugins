"""`shmem doctor`: check the install and say what is wrong, in plain words."""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

from . import config, redact
from .index import Index, fts_available
from .vault import Vault

OK, WARN, FAIL = "ok", "warn", "fail"


def checks(vault_override: str | None = None) -> list[dict]:
    out: list[dict] = []

    def add(name: str, status: str, detail: str) -> None:
        out.append({"check": name, "status": status, "detail": detail})

    add("python", OK if sys.version_info >= (3, 9) else FAIL, sys.version.split()[0])
    add("sqlite fts5", OK if fts_available() else WARN,
        "full-text search available" if fts_available() else "not available: search falls back to a plain scan (slower)")
    s = config.load(vault_override=vault_override)
    add("memory_enabled", OK if s.memory_enabled else WARN,
        "on" if s.memory_enabled else "off (the default): hooks and the MCP server do nothing until it is turned on")
    if os.environ.get("SHMEM_CHILD"):
        add("SHMEM_CHILD", WARN, "set in this shell: every hook exits at once. It should only be set inside the extractor's child run")
    if not s.vault_path:
        add("vault_path", FAIL, "not set. Pass --vault, set SHMEM_VAULT, or set the vault_path plugin option")
        return out
    vault = Vault(s.vault_path)
    if not vault.exists():
        add("vault", FAIL, f"{s.vault_path} does not exist. Run `shmem init --vault <folder>`")
        return out
    if not vault.is_initialised():  # report it; never create .shmem/ in a folder that is not a vault
        add("vault", FAIL, f"{s.vault_path} is a folder but not a shmem vault (no .shmem/). Run `shmem init --vault <folder>`")
        return out
    try:
        probe = vault.shmem_dir / ".write-test"
        probe.parent.mkdir(parents=True, exist_ok=True)
        probe.write_text("x")
        probe.unlink()
        add("vault writable", OK, str(s.vault_path))
    except OSError as exc:
        add("vault writable", FAIL, str(exc))
    notes = sum(1 for _ in vault.iter_paths())
    idx = Index(vault)
    if idx.ready():
        age_h = (time.time() - idx.path.stat().st_mtime) / 3600
        rows = idx.conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
        status = OK if rows == notes else WARN
        add("index", status, f"{rows} notes indexed, {notes} note files, built {age_h:.1f} h ago"
            + ("" if status == OK else "; run `shmem index` to catch up"))
        idx.close()
    else:
        add("index", WARN, "missing or unreadable: run `shmem index`. Nothing is lost; it is rebuilt from the vault")
    add("knowledge hub", OK, f"{s.hub_url} (from {s.hub_url_source}); MCP backend: {s.mcp_backend}")
    from . import share
    cfg = share.load(s.vault_path)
    on = [p for p, v in cfg["projects"].items() if v]
    add("hub sharing", OK, ("default ON" if cfg["default"] else "off by default") + (f"; opted in: {', '.join(on)}" if on else "")
        + (f"; {len(cfg['redact_terms']) + len(cfg['domain_block_terms'])} deny-list term(s)" if cfg["redact_terms"] or cfg["domain_block_terms"] else "")
        + (f"; Hub asked to opt in: {', '.join(r['project'] for r in cfg['requests'])}" if cfg["requests"] else ""))
    add("claude on PATH", OK if shutil.which("claude") else WARN,
        shutil.which("claude") or "not found: session extraction (auto_extract) cannot run")
    add("redaction", OK if redact.contains_secret("password=hunter2hunter2") else FAIL, "self-test")
    from .session_extract import queued_sessions
    backlog = len(queued_sessions(vault.root))
    add("extraction queue", OK if backlog == 0 else WARN,
        f"{backlog} session(s) queued; `shmem extract --catch-up` runs them" if backlog else "empty")
    log = vault.shmem_dir / "logs" / "hooks.log"
    if log.exists():
        recent = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-3:]
        add("hook errors", WARN, "recent: " + " || ".join(x[:160] for x in recent))
    else:
        add("hook errors", OK, "none logged")
    mode = config.vault_settings(s.vault_path).get("retrieval_mode", "fts")
    if mode == "hybrid":
        try:
            from shmem_vector import hybrid
            from .api import Engine
            with Engine(s.vault_path) as eng:
                ok, why = hybrid.readiness(eng)
            add("retrieval", OK if ok else WARN, why if ok else why + ". Search uses full-text meanwhile")
        except Exception as exc:  # the extra is optional: never let it break doctor
            add("retrieval", WARN, f"hybrid is set but unusable ({exc}): search uses full-text")
    else:
        add("retrieval", OK, "full-text (default)")
    return out


def run(args) -> int:
    results = checks(args.vault)
    if args.json:
        print(json.dumps(results, indent=2))
    else:
        for r in results:
            print(f"[{r['status']:<4}] {r['check']:<18} {r['detail']}")
    return 1 if any(r["status"] == FAIL for r in results) else 0
