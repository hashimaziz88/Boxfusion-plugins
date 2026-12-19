"""Stdio MCP server for the knowledge vault. Python standard library only, no open port.

Protocol translation only; the tools live in shmem.tools. When memory is off, or the vault is not set, the server
starts, answers `initialize` and lists no tools, so the plugin behaves as it did before memory existed.
A value that still looks like an unsubstituted ${user_config.*} placeholder counts as unset.
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))

PROTOCOL = "2025-06-18"


def _clean_env() -> dict:
    env = {}
    for k, v in os.environ.items():
        env[k] = "" if v.startswith("${") and v.endswith("}") else v
    return env


def _settings():
    from shmem import config
    return config.load(env=_clean_env(), cwd=os.getcwd())


def _hub(settings):
    from shmem.sync import Hub
    return Hub(settings.hub_url, settings.hub_token)


def _local_enabled(settings) -> bool:
    return bool(settings.memory_enabled and settings.vault_path and Path(settings.vault_path).is_dir())


def _tools_list(enabled: bool, settings=None) -> list:
    if not enabled:
        return []
    if settings is not None and settings.mcp_backend == "hub":
        try:  # the Knowledge Hub serves the tools; if it is down, the local vault answers instead
            return _hub(settings).mcp_request("tools/list")["tools"]
        except Exception:
            pass
    from shmem import tools
    out = []
    for name, (desc, props, required) in tools.SCHEMAS.items():
        schema = {"type": "object", "properties": {k: ({"type": "array", "items": {"type": "string"}} if t == "array" else {"type": t})
                                                   for k, t in props.items()}, "required": required}
        out.append({"name": name, "description": desc, "inputSchema": schema})
    return out


def _call(settings, name: str, args: dict) -> dict:
    from shmem import tools
    from shmem.api import Engine
    try:
        with Engine(settings.vault_path) as eng:
            hybrid = None
            if settings.retrieval_mode == "hybrid":
                try:
                    from shmem_vector import hybrid as h
                    hybrid = h.search
                except Exception:
                    hybrid = None
            result = tools.call(eng, name, args, hybrid)
        return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=1)}]}
    except Exception as exc:  # report to the model, never crash the server
        return {"content": [{"type": "text", "text": f"error: {exc}"}], "isError": True}


def handle(msg: dict, settings):
    method, mid = msg.get("method"), msg.get("id")
    hub_mode = settings.mcp_backend == "hub"
    enabled = _local_enabled(settings) or bool(settings.memory_enabled and hub_mode and settings.hub_token)
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": (msg.get("params") or {}).get("protocolVersion", PROTOCOL),
            "capabilities": {"tools": {}}, "serverInfo": {"name": "shesha-memory", "version": "1.0.0"}}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": _tools_list(enabled, settings)}}
    if method == "tools/call":
        params = msg.get("params") or {}
        if not enabled:
            return {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": "Memory is off. Turn on memory_enabled and set vault_path."}], "isError": True}}
        if hub_mode:
            try:
                return {"jsonrpc": "2.0", "id": mid, "result": _hub(settings).mcp_request("tools/call", params)}
            except Exception as exc:
                if not _local_enabled(settings):
                    return {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": f"Knowledge Hub unreachable ({exc}) and no local vault is set."}], "isError": True}}
                local = _call(settings, params.get("name", ""), params.get("arguments") or {})
                local["content"].insert(0, {"type": "text", "text": f"(Hub at {settings.hub_url} unreachable: answered from the local vault.)"})
                return {"jsonrpc": "2.0", "id": mid, "result": local}
        return {"jsonrpc": "2.0", "id": mid, "result": _call(settings, params.get("name", ""), params.get("arguments") or {})}
    if mid is None:
        return None  # notification
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}


def main() -> None:
    settings = _settings()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            reply = handle(json.loads(line), settings)
        except Exception as exc:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": str(exc)}}
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
