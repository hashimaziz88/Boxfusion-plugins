"""Second pass, optional: entity types and module declarations through the shesha-explorer tool that ships in the
wiki-generator skill. This calls the tool and reads its JSON; it is not a second tool. Needs the .NET SDK.

The tool is copied to a temp folder and built there, so nothing is written into the plugin or the repo.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

EXPLORER_SRC = Path(__file__).resolve().parents[4] / "skills" / "wiki-generator" / "shesha-explorer" / "src"


def sdk_available() -> bool:
    try:
        subprocess.run(["dotnet", "--version"], capture_output=True, timeout=20, check=True)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def run_pass(bin_dir: Path, namespace: str = "", timeout: int = 900) -> dict:
    if not sdk_available():
        return {"skipped": "no .NET SDK found"}
    if not EXPLORER_SRC.is_dir():
        return {"skipped": "wiki-generator/shesha-explorer is not in this plugin"}
    tmp = Path(tempfile.mkdtemp(prefix="shmem-explorer-"))
    try:
        work = tmp / "src"
        shutil.copytree(EXPLORER_SRC, work, ignore=shutil.ignore_patterns("bin", "obj"))
        out = tmp / "graph.json"
        cmd = ["dotnet", "run", "--project", str(work), "--", "--dll-path", str(bin_dir), "--output", str(out)]
        if namespace:
            cmd += ["--namespace", namespace]
        env = dict(os.environ, DOTNET_ROLL_FORWARD="Major", DOTNET_NOLOGO="1")
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        if not out.exists():
            return {"skipped": "explorer produced no output", "stderr": res.stderr[-300:]}
        graph = json.loads(out.read_text(encoding="utf-8"))
        nodes = graph.get("nodes") or graph.get("Nodes") or []
        return {"graph": graph, "nodes": len(nodes)}
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {"skipped": f"explorer failed: {exc}"}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
