"""The one redaction module. `vault.write_note` calls it on every string it persists.

Rule of thumb: a value that follows password/token/key/secret/connection-string wording, or that has the
shape of a well-known credential, is replaced with [REDACTED]. Redaction is idempotent.
"""
from __future__ import annotations

import re

MARK = "[REDACTED]"

_KEYWORDS = (r"password|passwd|pwd|passphrase|secret|client[_-]?secret|token|access[_-]?token|refresh[_-]?token|"
             r"api[_-]?key|apikey|access[_-]?key|account[_-]?key|shared[_-]?access[_-]?signature|private[_-]?key|"
             r"connection[_-]?string|connectionstring")

_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)
_URL_CREDS = re.compile(r"(://[^\s/:@]+:)([^\s/@]+)(@)")
_KEY_VALUE = re.compile(
    rf"(?i)(\b[\w.\-]*(?:{_KEYWORDS})[\w.\-]*[\"']?\s*[:=]\s*)(\"[^\"\n]*\"|'[^'\n]*'|[^\s,;\"']+)")
_BEARER = re.compile(r"(?i)\b(Bearer|Basic)(\s+)([A-Za-z0-9._~+/=\-]{12,})")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}")
_PREFIXED = re.compile(
    r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|"
    r"xox[abprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{30,})")


def redact(text: str) -> tuple[str, int]:
    """Return (clean_text, number_of_replacements)."""
    if not text:
        return text, 0
    count = 0

    def sub_const(m):
        nonlocal count
        count += 1
        return MARK

    def sub_kv(m):
        nonlocal count
        value = m.group(2)
        if value.strip("\"'") == MARK or value.strip("\"'").startswith(MARK):
            return m.group(0)
        count += 1
        return m.group(1) + MARK

    def sub_url(m):
        nonlocal count
        if m.group(2) == MARK:
            return m.group(0)
        count += 1
        return m.group(1) + MARK + m.group(3)

    def sub_bearer(m):
        nonlocal count
        if m.group(3).startswith("[REDACTED"):
            return m.group(0)
        count += 1
        return m.group(1) + m.group(2) + MARK

    text = _PRIVATE_KEY.sub(sub_const, text)
    text = _URL_CREDS.sub(sub_url, text)
    text = _KEY_VALUE.sub(sub_kv, text)
    text = _BEARER.sub(sub_bearer, text)
    text = _JWT.sub(sub_const, text)
    text = _PREFIXED.sub(sub_const, text)
    return text, count


def contains_secret(text: str) -> bool:
    return redact(text)[1] > 0


def redact_value(value):
    """Redact strings, and strings inside lists. Other types pass through."""
    if isinstance(value, str):
        return redact(value)[0]
    if isinstance(value, (list, tuple)):
        return [redact_value(v) for v in value]
    return value


def redact_json(obj):
    """Redact every string inside a JSON-compatible structure, so serialising it afterwards stays valid JSON."""
    if isinstance(obj, str):
        return redact(obj)[0]
    if isinstance(obj, list):
        return [redact_json(v) for v in obj]
    if isinstance(obj, dict):
        return {k: redact_json(v) for k, v in obj.items()}
    return obj
