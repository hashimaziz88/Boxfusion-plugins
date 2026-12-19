"""Claude Code hook adapter. One entry point: `python hook.py <event>`.

Thin protocol translation only: read the hook payload, call the engine, print the hook JSON. Every path fails open:
on any exception it logs under <vault>/.shmem/logs/, prints nothing and exits 0. When SHMEM_CHILD is set (the
extractor's own headless run) or memory is off, it exits 0 before importing anything else.
"""
import json
import os
import sys

if os.environ.get("SHMEM_CHILD"):
    sys.exit(0)

if sys.argv[1:2] == ["observe"]:
    # Runs after every tool call: take the short path (no config, no pathlib, no engine) and leave at once.
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "engine"))
    try:
        from shmem import capture
        capture.main(sys.stdin)
    except BaseException:
        pass
    sys.exit(0)

from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))


def _emit(event: str, text: str) -> None:
    if text:
        sys.stdout.write(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}))


def main(event: str) -> None:
    from shmem import config
    settings = config.load()
    if not settings.memory_enabled or not settings.vault_path or not settings.vault_path.is_dir():
        return
    vault = settings.vault_path
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        payload = {}
    try:
        handle(event, settings, payload)
    except Exception:
        from shmem.log import log_exception
        log_exception(vault, "hooks")


def handle(event: str, settings, payload: dict) -> None:
    from shmem import brief, findings, project_resolver, session_extract, share
    from shmem.api import Engine

    vault = settings.vault_path
    cwd = payload.get("cwd") or os.getcwd()
    ref = project_resolver.resolve(cwd)
    project = ref.name if ref else None

    if event == "session_start":
        if not project:
            return
        with Engine(vault) as eng:
            eng.ensure_index(wait=5)  # another process mid-build: wait a little, never the whole hook timeout
            if not eng.index.ready():
                return
            _emit("SessionStart", brief.session_brief(eng.index, project, ref.root,
                                                      notes=[share.status_line(vault, project), findings.pointer(eng, project)]))
    elif event == "prompt":
        if not (settings.prompt_recall and project):
            return
        prompt = (payload.get("prompt") or "").strip()
        if len(prompt) < 12 or prompt.startswith("/"):
            return
        eng = Engine(vault)
        try:
            if not eng.index.ready():
                if eng.index.path.exists():  # present but unreadable: say so in the log, stay silent on screen
                    from shmem.log import log
                    log(vault, "hooks", "index.db is unreadable; run `shmem index` to rebuild it")
                return  # never build an index inside a per-prompt hook
            _emit("UserPromptSubmit", brief.prompt_recall(eng.index, prompt, project))
        finally:
            eng.close()
    elif event == "post_tool":
        path = str((payload.get("tool_input") or {}).get("file_path", ""))
        if project and path.lower().endswith((".cs", ".csproj", ".props", "package.json")):
            marker = vault / ".shmem" / "state" / "stale" / f"{project}.json"
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(json.dumps({"file": path, "tool": payload.get("tool_name", "")}), encoding="utf-8")
    elif event == "stop":
        if payload.get("transcript_path"):
            session_extract.record_cursor(vault, payload.get("session_id", ""), payload["transcript_path"])
    elif event in ("precompact", "session_end"):
        if not settings.auto_extract or not payload.get("transcript_path"):
            return
        sid = payload.get("session_id", "")
        queued = session_extract.enqueue(vault, sid, payload["transcript_path"], cwd, project)
        if event == "session_end":
            # PreCompact only queues; the one extraction runs at SessionEnd (the transcript file is complete then).
            # A queued session whose SessionEnd never fired is picked up by `shmem extract --catch-up`.
            session_extract.spawn_worker(vault, sid)


if __name__ == "__main__":
    try:
        main(sys.argv[1] if len(sys.argv) > 1 else "")
    except SystemExit:
        raise
    except BaseException:
        pass
    sys.exit(0)
