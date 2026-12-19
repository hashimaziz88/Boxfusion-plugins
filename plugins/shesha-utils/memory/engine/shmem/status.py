"""`shmem status`: everything about this install on one screen, neofetch style. Read-only, and fast (index queries only)."""
from __future__ import annotations

import json
import os
import platform
import sys
import time
from pathlib import Path

from . import __version__, config, share, term, tokenomics
from .index import Index, fts_available
from .vault import Vault

VERSION = __version__
LOGO = [
    "     ▄▄████████▄▄",
    "   ▄██▀▀      ▀▀██▄",
    "  ██▀   ▄████▄   ▀██",
    " ██    ██▀  ▀██    ██",
    " ██ ━━ ██ ●  ██ ━━ ██",
    " ██    ██▄  ▄██    ██",
    "  ██▄   ▀████▀   ▄██",
    "   ▀██▄▄      ▄▄██▀",
    "     ▀▀████████▀▀",
    "      shmem vault",
]


def _memory_state(s) -> str:
    if os.environ.get("SHMEM_ENABLED") or os.environ.get("CLAUDE_PLUGIN_OPTION_MEMORY_ENABLED"):
        return "on" if s.memory_enabled else "off"
    return "set in Claude Code (plugin option memory_enabled); not visible from a plain terminal"


def _ago(ts: float) -> str:
    s = max(0, time.time() - ts)
    return f"{int(s // 60)} min ago" if s < 3600 else f"{s / 3600:.1f} h ago" if s < 172800 else f"{int(s // 86400)} days ago"


def _json_len(path: Path, key: str) -> int:
    try:
        return len(json.loads(path.read_text(encoding="utf-8")).get(key, []))
    except (OSError, ValueError, AttributeError):
        return 0


def collect(vault_override: str | None = None) -> dict:
    s = config.load(vault_override=vault_override)
    info: dict = {"engine": f"shmem {VERSION}", "python": platform.python_version(),
                  "os": f"{platform.system()} {platform.release()}", "memory": _memory_state(s)}
    if not s.vault_path or not Path(s.vault_path).is_dir():
        info["vault"] = "not set" if not s.vault_path else f"{s.vault_path} (missing)"
        return info
    vault = Vault(s.vault_path)
    if not vault.is_initialised():  # a folder, but not a vault: say so instead of creating .shmem/ in it
        info["vault"] = f"{s.vault_path} (not a shmem vault: run `shmem init --vault <folder>`)"
        return info
    root = vault.root
    info["vault"] = str(root)
    idx = Index(vault)
    try:
        c = idx.conn
        total = c.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
        by = dict(c.execute("SELECT status, COUNT(*) FROM notes WHERE type != 'entity' GROUP BY status").fetchall())
        ent = c.execute("SELECT COUNT(*) FROM notes WHERE type = 'entity'").fetchone()[0]
        projects = c.execute("SELECT COUNT(DISTINCT project) FROM notes WHERE project != ''").fetchone()[0]
        modules = c.execute("SELECT COUNT(DISTINCT module) FROM pins").fetchone()[0]
        items = c.execute("SELECT COUNT(*) FROM inventory").fetchone()[0]
        risks = c.execute("SELECT COUNT(*) FROM inventory WHERE overwrite_risk = 1").fetchone()[0]
        last = c.execute("SELECT title, updated FROM notes WHERE type = 'session' ORDER BY updated DESC LIMIT 1").fetchone()
        info["notes"] = f"{total - ent} ({by.get('accepted', 0)} accepted, {by.get('inbox', 0)} inbox)"
        info["projects"] = str(projects)
        info["entities"] = str(ent)
        info["ref lists"] = str(sum(_json_len(f, "reflists") for f in (root / "projects").glob("*/_reflists.json")))
        info["jobs"] = str(sum(_json_len(f, "jobs") for f in (root / "projects").glob("*/_jobs.json")))
        info["modules"] = f"{modules} ({items} config items, {risks} overwrite risks)"
        info["index"] = f"{'FTS5' if fts_available() else 'plain scan'}, built {_ago(idx.path.stat().st_mtime)}"
        info["tokens"] = tokenomics.status_text(tokenomics.report(idx)["overall"])
        info["last session"] = f"{last['title']} ({last['updated'][:10]})" if last else "none yet"
    except Exception as exc:  # a broken index must not hide the rest of the picture
        info["index"] = f"unreadable ({exc.__class__.__name__}): run `shmem index`"
    finally:
        idx.close()
    info["search"] = s.retrieval_mode
    info["hub"] = f"{s.hub_url} ({s.hub_url_source}); MCP backend {s.mcp_backend}"
    cfg = share.load(root)
    on = sorted(p for p, v in cfg["projects"].items() if v)
    info["sharing"] = ("default on" if cfg["default"] else "off by default") + (f"; on: {', '.join(on)}" if on else "; nothing shared")
    from .session_extract import queued_sessions
    info["extraction"] = f"{len(queued_sessions(root))} queued"
    viewer = root / ".shmem" / "view" / "index.html"
    info["viewer"] = f"built {_ago(viewer.stat().st_mtime)} (shmem view --serve)" if viewer.exists() else "not built (shmem view --serve)"
    return info


def render(info: dict, color: bool) -> str:
    def c(style: str, t: str) -> str:
        return term.paint(t, style, color)
    title = f"{os.environ.get('USERNAME') or os.environ.get('USER') or 'you'}@shmem"
    right = [c("1;38;5;208", title), "-" * len(title)]
    right += [f"{c('1;38;5;208', k)}: {v}" for k, v in info.items()]
    right += ["", "".join(c(f"4{i}", "   ") for i in range(8))]
    width = max(len(line) for line in LOGO)
    rows = max(len(LOGO), len(right))
    out = []
    for i in range(rows):
        logo = LOGO[i] if i < len(LOGO) else ""
        out.append(c("38;5;208", logo.ljust(width)) + "   " + (right[i] if i < len(right) else ""))
    return "\n".join(line.rstrip() for line in out)


def run(args) -> int:
    info = collect(args.vault)
    if getattr(args, "json", False):
        print(json.dumps(info, indent=2, ensure_ascii=False))
        return 0
    print(render(info, color=term.color_enabled(sys.stdout, getattr(args, "no_color", False))))
    return 0

