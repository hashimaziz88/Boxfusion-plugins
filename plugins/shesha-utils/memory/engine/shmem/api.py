"""The one entry point adapters use: a vault plus its index, kept in step on every write."""
from __future__ import annotations

from pathlib import Path

from .index import Index
from .vault import Note, Vault


class Engine:
    def __init__(self, vault_path, force_plain: bool = False):
        self.vault = Vault(Path(vault_path))
        self.index = Index(self.vault, force_plain=force_plain)

    def ensure_index(self, wait: float | None = None) -> bool:
        """A usable index, built only when it is missing or unreadable. True if this call built it. Another process
        building one is waited for (up to `wait` seconds) instead of racing it; check index.ready() after a short wait."""
        return self.index.refresh(check_changes=False, **({} if wait is None else {"wait": wait}))

    def ensure_fresh_index(self) -> bool:
        """For CLI commands that read the index instead of the files: build when the index is missing, or when a file
        it was built from changed outside shmem (an Obsidian edit, a deleted folder), compared file by file, so a later
        shmem write cannot hide an earlier edit. True if it rebuilt. While another process is rebuilding, the index
        that is there is read. Not for hooks: the stat walk takes a few hundred ms on a large vault."""
        return self.index.refresh(check_changes=True)

    def write_note(self, note: Note, keep_updated: bool = False) -> Note:
        written = self.vault.write_note(note, keep_updated=keep_updated)
        self.index.upsert(written)
        return written

    def close(self) -> None:
        self.index.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
