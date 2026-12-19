"""`shmem share ...`: the owner's controls for what may go to the Knowledge Hub. Logic lives in `share`; this prints."""
from __future__ import annotations

import json
import sys

from . import config, settings, share
from .api import Engine


def _vault(args):
    return config.require_vault(args.vault)


def _notes(vault) -> list:
    with Engine(vault) as eng:
        return [n for n in eng.vault.iter_notes() if n.type in share.NOTE_TYPES]


def _confirmed(args, question: str) -> bool:
    """The owner's explicit yes. `--yes` is for the owner to type; an agent must not add it on their behalf."""
    if getattr(args, "yes", False):
        return True
    if not sys.stdin.isatty():
        print("Not confirmed: this needs the owner's explicit yes. Re-run in a terminal and type yes, "
              "or pass --yes yourself.", file=sys.stderr)
        return False
    try:
        return input(f"{question} Type yes to continue: ").strip().lower() == "yes"
    except (EOFError, KeyboardInterrupt):  # Ctrl+Z / Ctrl+D / Ctrl+C at the prompt is a no, not a traceback
        print("\nNot confirmed.", file=sys.stderr)
        return False


PLAN_LIST = 10


def plan_text(project: str, plan: dict) -> str:
    """share.plan for one project, for the owner to read before saying yes."""
    shared = plan.get("would_share") or {}
    total = sum(shared.values())
    kinds = ", ".join(f"{n} {t}" for t, n in sorted(shared.items()))
    out = [f"Would share {total} note(s) from {project}" + (f": {kinds}" if kinds else ".")]
    held = plan.get("held_back") or {}
    out.append(f"Held back: {held.get('blocked_term', 0)} (blocked term), {held.get('retracted', 0)} (retracted)")
    checks = plan.get("double_check") or []
    if checks:
        out.append("Double-check before saying yes:")
        for row in checks[:PLAN_LIST]:
            what = row["check"] if isinstance(row.get("check"), str) else "; ".join(map(str, row.get("check") or []))
            out.append(f"  [{row['id']}] {row['title']}: {what}")
        if len(checks) > PLAN_LIST:
            out.append(f"  ... and {len(checks) - PLAN_LIST} more: shmem share check --project {project}")
    return "\n".join(out)


def status(vault) -> dict:
    cfg = share.load(vault)
    projects = sorted({n.project for n in _notes(vault) if n.project} | set(cfg["projects"]))
    return {"default": "on" if cfg["default"] else "off",
            "projects": {p: "on" if share.enabled(cfg, p) else "off" for p in projects},
            "redact_terms": cfg["redact_terms"], "domain_block_terms": cfg["domain_block_terms"],
            "retracted": cfg["retracted"], "hub_requests": cfg["requests"]}


def _apply(vault, change: dict) -> str:
    return settings.apply(vault, change, who="cli")


def run(args) -> int:
    try:
        return _run(args)
    except settings.ConfirmNeeded as exc:
        print(str(exc), file=sys.stderr)
        for n in exc.details[:20]:
            print(f"  - [{n['id']}] {n['title']} ({n['project']})", file=sys.stderr)
        print("Re-run with --yes to confirm.", file=sys.stderr)
        return 1
    except config.VaultNotFound:
        raise  # the CLI prints it the same way for every command
    except ValueError as exc:  # refused changes, bad names, an unreadable shmem.json
        print(exc, file=sys.stderr)
        return 2


def _run(args) -> int:
    vault = _vault(args)
    act = args.action
    if act == "status":
        print(json.dumps(status(vault), indent=2))
        return 0
    if act in ("on", "off"):
        project = share.valid_project(args.project)
        if act == "on":
            plan = share.plan(vault, _notes(vault), [project], assume_on=True)
            if getattr(args, "json", False):
                print(json.dumps({"project": project, **plan}, indent=2))
            else:
                print(plan_text(project, plan))
            if not _confirmed(args, f"Share {project} notes with the Hub on every `shmem sync push`?"):
                return 1
        print(_apply(vault, {"action": "share_project", "project": project, "on": act == "on", "confirm": project}))
        return 0
    if act == "default":
        if args.value == "on" and not _confirmed(args, "Share every project's notes by default?"):
            return 1
        print(_apply(vault, {"action": "share_default", "on": args.value == "on", "confirm": "all projects"}))
        return 0
    if act == "terms":
        if args.op != "list":
            change = {"action": "terms", "list": "domain" if args.domain else "redact", "op": args.op, "terms": args.terms}
            if args.op == "remove" and getattr(args, "yes", False):
                change["confirm"] = ", ".join(t.strip() for t in args.terms if t.strip())
            print(_apply(vault, change))
        cfg = share.load(vault)
        print(json.dumps({"redact_terms": cfg["redact_terms"], "domain_block_terms": cfg["domain_block_terms"]}, indent=2))
        return 0
    if act == "check":
        projects = [args.project] if args.project else []
        print(json.dumps(share.plan(vault, _notes(vault), projects), indent=2))
        return 0
    if act == "retract":
        print(_apply(vault, {"action": "retract", "id": args.note_id}) + "; the next `shmem sync push` asks the Hub to drop its copy.")
        return 0
    return 2
