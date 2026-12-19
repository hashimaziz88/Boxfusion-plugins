"""Working directory -> project, through the git common directory so every worktree of a repo is one project.

Reads `.git` files directly (no subprocess), so it is cheap enough for the per-prompt hook.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass
class ProjectRef:
    name: str          # lower-case folder name of the main checkout, e.g. "lakesidecrm"
    root: str          # main checkout path
    is_worktree: bool


def _gitdir_from_file(git_file: Path) -> Path | None:
    try:
        text = git_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    target = Path(text.split(":", 1)[1].strip())
    return target if target.is_absolute() else (git_file.parent / target).resolve()


def _common_dir(gitdir: Path) -> Path:
    marker = gitdir / "commondir"
    if marker.is_file():
        try:
            rel = marker.read_text(encoding="utf-8").strip()
            return (gitdir / rel).resolve()
        except OSError:
            pass
    return gitdir


def resolve(cwd, aliases: dict | None = None) -> ProjectRef | None:
    start = Path(cwd).resolve()
    for d in (start, *start.parents):
        git = d / ".git"
        if git.is_dir():
            common, is_wt = git, False
        elif git.is_file():
            gitdir = _gitdir_from_file(git)
            if gitdir is None:
                continue
            common = _common_dir(gitdir)
            is_wt = True
        else:
            continue
        root = common.parent if common.name == ".git" else common
        name = root.name.lower().removesuffix(".git")
        if aliases:
            name = aliases.get(name, name)
        return ProjectRef(name=name, root=str(root), is_worktree=is_wt)
    return None
