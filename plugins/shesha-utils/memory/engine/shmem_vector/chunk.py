"""One chunk per note; notes over 400 words split on headings. Every chunk gets a context line before embedding."""
from __future__ import annotations

import re

MAX_WORDS = 400


def context_line(note) -> str:
    return (f"[project: {note.project or '-'} | modules: {', '.join(note.modules) or '-'} | type: {note.type} | "
            f"shesha_version: {note.shesha_version or '-'}]")


def chunks(note) -> list[tuple[str, str]]:
    """Return [(chunk_id, text)]. chunk_id is '<note id>#<n>'."""
    head = f"{context_line(note)}\n{note.title}\n"
    body = note.body.strip()
    if len(body.split()) <= MAX_WORDS:
        return [(f"{note.id}#0", head + body)]
    parts, cur = [], []
    for line in body.splitlines():
        if re.match(r"^#{1,6}\s", line) and cur:
            parts.append("\n".join(cur))
            cur = []
        cur.append(line)
    parts.append("\n".join(cur))
    out, buf = [], ""
    for part in parts:  # merge tiny sections, split oversized ones on word count
        words = part.split()
        while len(words) > MAX_WORDS:
            out.append(" ".join(words[:MAX_WORDS]))
            words = words[MAX_WORDS:]
        part = " ".join(words)
        if len((buf + " " + part).split()) <= MAX_WORDS:
            buf = (buf + "\n" + part).strip()
        else:
            if buf:
                out.append(buf)
            buf = part
    if buf:
        out.append(buf)
    return [(f"{note.id}#{i}", head + t) for i, t in enumerate(out)]
