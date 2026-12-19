"""Launcher: `python shmem.py <command>` works from anywhere, no install. Adds engine/ to sys.path."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "engine"))
from shmem.cli import main  # noqa: E402

raise SystemExit(main())
