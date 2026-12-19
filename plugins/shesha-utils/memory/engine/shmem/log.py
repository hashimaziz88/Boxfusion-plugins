"""Hooks fail open: errors go to <vault>/.shmem/logs/, never to stdout."""
from __future__ import annotations

import traceback
from datetime import datetime
from pathlib import Path

MAX_BYTES = 512 * 1024


def log(vault_root, name: str, message: str) -> None:
    try:
        d = Path(vault_root) / ".shmem" / "logs"
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{name}.log"
        if f.exists() and f.stat().st_size > MAX_BYTES:
            f.replace(d / f"{name}.log.1")
        with f.open("a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now().isoformat(timespec='seconds')} {message}\n")
    except OSError:
        pass


def log_exception(vault_root, name: str) -> None:
    log(vault_root, name, traceback.format_exc().strip().replace("\n", " | "))
