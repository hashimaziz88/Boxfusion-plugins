"""Where is the Knowledge Hub? Local unless a URL is configured.

Order: explicit argument, SHMEM_HUB_URL in the environment, SHMEM_HUB_URL in a `.env` file, the `KnowledgeHub:Url` entry of an
`appsettings.json`, the hub_url plugin option, then http://localhost:21021. Only a URL is ever read from those files, never a
secret, and a URL that carries credentials is refused.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_URL = "http://localhost:21021"
ENV_KEY = "SHMEM_HUB_URL"
MAX_PARENTS = 4


def clean(url: str | None) -> str | None:
    """A usable base URL, or None. http or https only, a host, no embedded credentials."""
    if not url:
        return None
    url = url.strip().strip("\"'").rstrip("/")
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
        return None
    return url


def _search_dirs(start: Path, extra: list[Path]) -> list[Path]:
    dirs = [start, *list(start.parents)[:MAX_PARENTS], *extra]
    seen, out = set(), []
    for d in dirs:
        if d not in seen and d.is_dir():
            seen.add(d)
            out.append(d)
    return out


def from_dotenv(dirs: list[Path]) -> tuple[str, str] | None:
    for d in dirs:
        f = d / ".env"
        if not f.is_file():
            continue
        try:
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                m = re.match(rf"^\s*(?:export\s+)?{ENV_KEY}\s*=\s*(.*?)\s*$", line)
                if m and clean(m.group(1)):
                    return clean(m.group(1)), str(f)
        except OSError:
            continue
    return None


def from_appsettings(dirs: list[Path]) -> tuple[str, str] | None:
    for d in dirs:
        for f in [d / "appsettings.json", *sorted(d.glob("backend/src/*/appsettings.json")), *sorted(d.glob("src/*/appsettings.json"))]:
            if not f.is_file():
                continue
            try:
                data = json.loads(f.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            url = clean((data.get("KnowledgeHub") or {}).get("Url") if isinstance(data.get("KnowledgeHub"), dict) else None)
            if url:
                return url, str(f)
    return None


def resolve(explicit: str | None = None, cwd: Path | str | None = None, env=None, plugin_option: str | None = None,
            extra_dirs: list | None = None) -> tuple[str, str]:
    """Return (url, source). source says where it came from, so `shmem doctor` can show it."""
    e = env if env is not None else os.environ
    if clean(explicit):
        return clean(explicit), "argument"
    if clean(e.get(ENV_KEY)):
        return clean(e[ENV_KEY]), f"environment {ENV_KEY}"
    dirs = _search_dirs(Path(cwd or Path.cwd()).resolve(), [Path(d) for d in (extra_dirs or [])])
    for finder in (from_dotenv, from_appsettings):
        found = finder(dirs)
        if found:
            return found[0], found[1]
    if clean(plugin_option) and clean(plugin_option) != DEFAULT_URL:
        return clean(plugin_option), "plugin option hub_url"
    return DEFAULT_URL, "default (local)"
