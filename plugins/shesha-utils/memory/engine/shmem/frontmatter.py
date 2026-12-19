"""Restricted YAML frontmatter: flat `key: value` pairs and inline lists. Nothing else.

One job: turn note text into (meta, body) and back. Output order is fixed so files diff cleanly
and a rebuilt vault is byte-identical.
"""
from __future__ import annotations

import re

KEY_ORDER = ["id", "title", "type", "project", "modules", "shesha_version", "status", "scope", "source",
             "created", "updated", "supersedes", "generated"]
_PLAIN = re.compile(r"^[A-Za-z0-9_./@+ \-]+$")
_RESERVED = {"true", "false", "null", "~"}


def _split_list(inner: str) -> list[str]:
    items, cur, quote = [], [], ""
    i = 0
    while i < len(inner):
        ch = inner[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < len(inner):
                cur.append(inner[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
            else:
                cur.append(ch)
        elif ch in "\"'":
            quote = ch
        elif ch == ",":
            items.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail or items:
        items.append(tail)
    return [x for x in items if x != ""]


def _parse_value(raw: str):
    raw = raw.strip()
    if raw == "":
        return ""
    if raw.startswith("[") and raw.endswith("]"):
        return _split_list(raw[1:-1])
    if raw[0] == '"' and raw[-1] == '"' and len(raw) >= 2:
        return re.sub(r"\\(.)", r"\1", raw[1:-1])
    if raw[0] == "'" and raw[-1] == "'" and len(raw) >= 2:
        return raw[1:-1].replace("''", "'")
    if raw == "true":
        return True
    if raw == "false":
        return False
    return raw


def _format_scalar(value) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    s = "" if value is None else str(value)
    if s == "":
        return ""
    if s.lower() in _RESERVED or not _PLAIN.match(s) or s != s.strip():
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") + '"'
    return s


def _format_value(value) -> str:
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_format_scalar(v) or '""' for v in value) + "]"
    return _format_scalar(value)


def parse(text: str) -> tuple[dict, str]:
    """Return (meta, body). Text with no frontmatter block yields ({}, text)."""
    if not text.startswith("---"):
        return {}, text
    lines = text.split("\n")
    if lines[0].strip() != "---":
        return {}, text
    end = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end = i
            break
    if end is None:
        return {}, text
    meta: dict = {}
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
            continue
        key, _, raw = line.partition(":")
        meta[key.strip()] = _parse_value(raw)
    body = "\n".join(lines[end + 1:])
    return meta, body


def dump(meta: dict, body: str) -> str:
    keys = [k for k in KEY_ORDER if k in meta] + sorted(k for k in meta if k not in KEY_ORDER)
    out = ["---"]
    for k in keys:
        v = _format_value(meta[k])
        out.append(f"{k}: {v}" if v else f"{k}:")
    out.append("---")
    return "\n".join(out) + "\n" + body
