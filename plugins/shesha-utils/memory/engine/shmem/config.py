"""Settings. Plugin options arrive as CLAUDE_PLUGIN_OPTION_<KEY> environment variables (hooks) or are mapped into
the MCP server's env; the CLI also honours SHMEM_VAULT. Per-vault settings live in <vault>/shmem.json.
"""
from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import hub_url as hub_url_mod

DEFAULT_HUB_URL = "http://localhost:21021"
USER_CONFIG = Path.home() / ".shmem" / "config.json"  # per-user defaults for a terminal: {"vault_path": "..."}
VAULT_SETTINGS_FILE = "shmem.json"
RETRIEVAL_MODES = ("fts", "hybrid")


def _bool(value, default: bool) -> bool:
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    memory_enabled: bool = False
    vault_path: Path | None = None
    auto_extract: bool = True
    prompt_recall: bool = True
    hub_url: str = DEFAULT_HUB_URL
    hub_url_source: str = "default (local)"
    mcp_backend: str = "local"  # local = this vault; hub = forward the memory tools to the Knowledge Hub
    hub_token: str = ""
    retrieval_mode: str = "fts"


def is_child(env=None) -> bool:
    """True inside the headless `claude -p` run the extractor starts. Every hook must exit 0 at once."""
    return bool((env if env is not None else os.environ).get("SHMEM_CHILD"))


def load(env=None, vault_override: str | None = None, cwd=None) -> Settings:
    e = env if env is not None else os.environ

    def opt(key: str):
        return e.get(f"CLAUDE_PLUGIN_OPTION_{key.upper()}")

    raw_vault = vault_override or e.get("SHMEM_VAULT") or opt("vault_path") or (user_config().get("vault_path") if env is None else None)
    s = Settings(
        memory_enabled=_bool(e.get("SHMEM_ENABLED", opt("memory_enabled")), False),
        vault_path=Path(raw_vault).expanduser() if raw_vault else None,
        auto_extract=_bool(opt("auto_extract"), True),
        prompt_recall=_bool(opt("prompt_recall"), True),
        hub_token=e.get("SHMEM_HUB_TOKEN") or opt("hub_token") or "",
    )
    s.hub_url, s.hub_url_source = hub_url_mod.resolve(
        cwd=cwd, env=e, plugin_option=opt("hub_url"), extra_dirs=[s.vault_path.parent] if s.vault_path else None)
    s.mcp_backend = (e.get("SHMEM_MCP_BACKEND") or (vault_settings(s.vault_path).get("mcp_backend") if s.vault_path else "") or "local")
    if s.mcp_backend not in ("local", "hub"):
        s.mcp_backend = "local"
    if s.vault_path:
        s.retrieval_mode = vault_settings(s.vault_path).get("retrieval_mode", "fts")
        if s.retrieval_mode not in RETRIEVAL_MODES:
            s.retrieval_mode = "fts"
    return s


def user_config() -> dict:
    """The per-user defaults file (lowest priority: --vault, SHMEM_VAULT and the plugin option all win)."""
    try:
        data = json.loads(USER_CONFIG.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def set_default_vault(path) -> Path:
    """Remember a vault for plain terminals (`shmem` with no --vault). Written by the installer."""
    USER_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    data = user_config()
    data["vault_path"] = str(Path(path).expanduser().resolve())
    USER_CONFIG.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return USER_CONFIG


class VaultNotFound(ValueError):
    """No usable vault for a command. The message says what to do; the CLI prints it and exits 2."""


NO_VAULT = "No vault configured. Pass --vault <folder>, set SHMEM_VAULT, or set the plugin option vault_path."


def require_vault(vault_override: str | None = None, settings: Settings | None = None) -> Path:
    """The vault a command should work on, or VaultNotFound. Never creates anything: a mistyped --vault must not
    turn into a new empty vault. `init`, `status` and `doctor` do not call this (they report a missing vault).
    Pass `settings` when the command has already loaded them."""
    s = settings if settings is not None else load(vault_override=vault_override)
    if not s.vault_path:
        raise VaultNotFound(NO_VAULT)
    from .vault import Vault  # imported here: vault does not depend on config, and config must not load it eagerly
    root = Path(s.vault_path)
    if not Vault(root).is_initialised():
        raise VaultNotFound(f"No shmem vault at {root}. Create one with `shmem init --vault <folder>`, "
                            "or fix --vault / SHMEM_VAULT.")
    return root


class SettingsFileError(ValueError):
    """shmem.json exists but cannot be used; nothing was changed. The message is meant for the person."""


def read_vault_settings(vault_path) -> dict:
    """Strict read for writers: a missing file is {}, an unreadable one is an error (never silently empty)."""
    p = Path(vault_path) / VAULT_SETTINGS_FILE
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SettingsFileError(f"{p} is not valid JSON ({exc}). Fix it by hand; nothing was changed.") from exc
    if not isinstance(data, dict):
        raise SettingsFileError(f"{p} must hold a JSON object. Fix it by hand; nothing was changed.")
    return data


def vault_settings(vault_path) -> dict:
    """Lenient read for everything that only looks: an unusable file reads as no settings (the defaults)."""
    try:
        return read_vault_settings(vault_path)
    except SettingsFileError:
        return {}


_LOCK = threading.RLock()
LOCK_WAIT_S, LOCK_STALE_S = 10.0, 30.0


@contextmanager
def settings_lock(vault_path):
    """One writer at a time, across threads and processes (the page, the CLI and `sync pull` all write shmem.json)."""
    with _LOCK:
        lock = Path(vault_path) / ".shmem" / "settings.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                break
            except FileExistsError:
                try:
                    if time.time() - lock.stat().st_mtime > LOCK_STALE_S:  # left behind by a crashed writer
                        lock.unlink()
                        continue
                except OSError:
                    pass
                if time.monotonic() > deadline:
                    raise SettingsFileError("Settings are being changed by another command. Try again in a moment.")
                time.sleep(0.02)
        try:
            yield
        finally:
            os.close(fd)
            try:
                lock.unlink()
            except OSError:
                pass


def _atomic_write(p: Path, data: dict) -> None:
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for attempt in range(20):  # Windows refuses to replace a file another process is reading at that instant
        try:
            os.replace(tmp, p)
            return
        except PermissionError:
            time.sleep(0.05)
    tmp.unlink(missing_ok=True)
    raise SettingsFileError(f"Could not save {p}: the file stayed locked by another program.")


def update_vault_settings(vault_path, change) -> dict:
    """Read, change (a function that edits the dict in place) and save, under the lock, atomically. Returns the new dict."""
    p = Path(vault_path) / VAULT_SETTINGS_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    with settings_lock(vault_path):
        data = read_vault_settings(vault_path)
        change(data)
        _atomic_write(p, data)
    return data


def set_vault_setting(vault_path, key: str, value) -> None:
    update_vault_settings(vault_path, lambda d: d.__setitem__(key, value))
