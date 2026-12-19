"""A small, fully deterministic vault for the CLI tests (fixed ids and dates, hand-written note files).

Written directly as files, the way an Obsidian edit would land, so `load`, `review list` and `findings` output can be
compared byte for byte across engine changes (tests/fixtures/cli/*.txt are the goldens).
"""
from __future__ import annotations

import json
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem import frontmatter

NOTES = [
    # (relative path, meta, body)
    ("projects/alpha/gotchas/unicode.md", dict(id="n-20260102-aaa001", title="Unicode \u2713 arrows", type="gotcha",
     project="alpha", status="accepted", source="session:s1", updated="2026-01-02T10:00:00", discovery_tokens=9000),
     "Watch the arrow: a \u2192 b. Caf\u00e9 cr\u00e8me."),
    ("projects/alpha/gotchas/tie-b.md", dict(id="n-20260102-aaa002", title="Tie B", type="gotcha", project="alpha",
     status="accepted", source="session:s1", updated="2026-01-02T10:00:00"), "Second note with the same updated time."),
    ("projects/alpha/gotchas/older.md", dict(id="n-20260101-aaa003", title="Older gotcha", type="gotcha", project="alpha",
     status="accepted", source="session:s0", updated="2026-01-01T09:00:00"), "An older one. " * 80),
    ("projects/alpha/rules/rule.md", dict(id="n-20260103-aaa004", title="Alpha rule", type="rule", project="alpha",
     status="accepted", source="manual", updated="2026-01-03T08:00:00"), "Always pin the version."),
    ("projects/alpha/decisions/generated.md", dict(id="n-20260103-aaa005", title="Generated decision", type="decision",
     project="alpha", status="accepted", source="extractor", updated="2026-01-03T08:00:00", generated=True), "generated"),
    ("projects/alpha/decisions/old.md", dict(id="n-20260103-aaa006", title="Superseded decision", type="decision",
     project="alpha", status="superseded", source="manual", updated="2026-01-03T08:00:00"), "old"),
    ("modules/Mod/gotchas/mod.md", dict(id="n-20260104-aaa007", title="Module gotcha", type="gotcha", project="",
     modules=["Mod"], status="accepted", source="manual", updated="2026-01-04T08:00:00"), "Applies to every Mod user."),
    ("modules/Other/rules/other.md", dict(id="n-20260104-aaa008", title="Other module rule", type="rule", project="",
     modules=["Other"], status="accepted", source="manual", updated="2026-01-04T08:00:00"), "Not linked to alpha."),
    ("projects/beta/rules/beta.md", dict(id="n-20260105-aaa009", title="Beta rule", type="rule", project="beta",
     status="accepted", source="manual", updated="2026-01-05T08:00:00"), "Beta only."),
    ("inbox/first.md", dict(id="n-20260106-bbb001", title="Inbox one", type="gotcha", project="alpha", status="inbox",
     source="session:s2", created="2026-01-06T08:00:00", updated="2026-01-06T08:00:00"), "candidate one"),
    ("inbox/second.md", dict(id="n-20260107-bbb002", title="Inbox two \u2713", type="rule", project="beta",
     status="inbox", source="", created="2026-01-07T08:00:00", updated="2026-01-07T08:00:00"), "candidate two"),
]


def build(root: Path) -> Path:
    """Write the fixture vault into root (created). Returns root. Does not build the index."""
    root = Path(root)
    for d in ("projects", "modules", "framework", "inbox", ".shmem/logs"):
        (root / d).mkdir(parents=True, exist_ok=True)
    for rel, meta, body in NOTES:
        meta = {"modules": [], "shesha_version": "", "scope": "personal", "created": meta.get("updated", ""),
                "supersedes": "", "generated": False, **meta}
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(frontmatter.dump(meta, body.rstrip("\n") + "\n"), encoding="utf-8", newline="\n")
    (root / "projects" / "alpha" / "_modules.json").write_text(json.dumps(
        {"project": "alpha", "modules": [{"module": "Mod", "package_id": "Mod.Application", "version": "1.0"}]}),
        encoding="utf-8")
    (root / "projects" / "alpha" / "_entities.json").write_text(json.dumps({"project": "alpha", "entities": [
        {"class_name": "Account", "namespace": "A.Domain"}, {"class_name": "Shared Thing", "namespace": "A.Domain"}]}),
        encoding="utf-8")
    (root / "projects" / "beta" / "_entities.json").write_text(json.dumps({"project": "beta", "entities": [
        {"class_name": "Account", "namespace": "B.Domain"}]}), encoding="utf-8")
    (root / "projects" / "alpha" / "_reflists.json").write_text(json.dumps({"project": "alpha", "reflists": [
        {"name": "RefListStatus", "listName": "Status", "items": []}]}), encoding="utf-8")
    return root
