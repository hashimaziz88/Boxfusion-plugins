"""Detached extraction worker: `python worker.py <session_id>`. Started by the SessionEnd hook, never waited on."""
import os
import sys
from pathlib import Path

if os.environ.get("SHMEM_CHILD"):
    sys.exit(0)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))


def main() -> None:
    from shmem import config, session_extract
    from shmem.api import Engine
    from shmem.log import log, log_exception

    settings = config.load()
    if not settings.vault_path or len(sys.argv) < 2:
        return
    try:
        with Engine(settings.vault_path) as eng:
            result = session_extract.run_queued(eng, sys.argv[1])
            log(settings.vault_path, "extract", f"{sys.argv[1]}: {result}")
            viewer = eng.vault.shmem_dir / "view" / "index.html"
            if viewer.exists():  # keep an already-built viewer current; never create one uninvited
                from shmem import view
                view.build(eng.vault)
    except Exception:
        log_exception(settings.vault_path, "extract")


if __name__ == "__main__":
    try:
        main()
    finally:
        sys.exit(0)
