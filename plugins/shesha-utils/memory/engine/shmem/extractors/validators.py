"""FluentValidation rules per target: which property, which checks, the message, whether a condition applies.

Each RuleFor chain is read from the masked text up to its ';', so braces inside lambdas never split it. Lambda bodies
and other expressions are never stored: only check names, numeric limits, and a message literal or constant name.
"""
from __future__ import annotations

import re

from . import csharp

_RULE = re.compile(r"(?<![.\w])RuleFor(?:Each)?\s*\(")
_COND = re.compile(r"(?<![.\w])(When|Unless|WhenAsync|UnlessAsync|RuleSet)\s*\(")
MODIFIERS = {"WithMessage", "WithName", "WithErrorCode", "WithSeverity", "WithState", "When", "Unless", "WhenAsync",
             "UnlessAsync", "OverridePropertyName", "Cascade", "DependentRules", "Configure", "WithLocalizedMessage"}
NUMERIC = re.compile(r"\s*-?\d+(?:\.\d+)?[mMdDfFL]?\s*")


def _statement_end(masked: str, i: int, limit: int) -> int:
    k = i
    while k < limit:
        c = masked[k]
        if c in "([{":
            k = csharp.match_close(masked, k, c, {"(": ")", "[": "]", "{": "}"}[c]) + 1
            continue
        if c in ";}":
            return k
        k += 1
    return limit


def _calls(masked: str, start: int, end: int):
    """(name, (args_start, args_end)) for each .Name(...) call at the top level of a chain segment."""
    k = start
    while k < end:
        c = masked[k]
        if c in "([{":
            k = csharp.match_close(masked, k, c, {"(": ")", "[": "]", "{": "}"}[c]) + 1
            continue
        if c == ".":
            m = re.match(r"\.\s*(\w+)\s*(?:<[^()]*>)?\s*\(", masked[k:end])
            if m:
                p_open = k + m.end() - 1
                p_close = csharp.match_close(masked, p_open, "(", ")")
                yield m.group(1), (p_open + 1, p_close)
                k = p_close + 1
                continue
        k += 1


def _property(text: str) -> str:
    m = re.fullmatch(r"\s*\(?\s*(\w+)\s*\)?\s*=>\s*\1\s*\.\s*([\w.]+)\s*", text, re.S)
    return m.group(2) if m else "(whole)"


def _check(f, name: str, span: tuple) -> str:
    args = csharp.split_top(f.masked, span[0], span[1])
    if args and all(NUMERIC.fullmatch(f.masked[a:b]) for a, b in args):
        return f"{name}({', '.join(f.text[a:b].strip() for a, b in args)})"
    return name


def _message(f, span: tuple) -> str:
    args = csharp.split_top(f.masked, span[0], span[1])
    if not args:
        return ""
    arg = csharp.parse_arg(f.text, f.masked, *args[0])
    if "literal" in arg:
        return arg["literal"]
    expr = arg.get("expr", "")
    return expr if re.fullmatch(r"[A-Za-z_][\w.]*", expr) else ""  # a constant's name; a lambda stays out


def _conditions(f, body: tuple) -> list:
    """(start, end, kind, rule_set) for When/Unless/RuleSet calls inside the class body."""
    out = []
    for m in _COND.finditer(f.masked, body[0], body[1]):
        p_open = m.end() - 1
        p_close = csharp.match_close(f.masked, p_open, "(", ")")
        rule_set = ""
        if m.group(1) == "RuleSet":
            first = csharp.split_top(f.masked, p_open + 1, p_close)[:1]
            rule_set = (csharp.literal_at(f.text, f.masked, first[0]) or "") if first else ""
        out.append((p_open, p_close, m.group(1), rule_set))
    return out


def rules(f, t) -> list:
    out = []
    conds = _conditions(f, t.body_span)
    for m in _RULE.finditer(f.masked, t.body_span[0], t.body_span[1]):
        p_open = m.end() - 1
        p_close = csharp.match_close(f.masked, p_open, "(", ")")
        end = _statement_end(f.masked, p_close + 1, t.body_span[1])
        checks, message, conditional = [], "", False
        for name, span in _calls(f.masked, p_close + 1, end):
            if name == "WithMessage" and not message:
                message = _message(f, span)
            if name in ("When", "Unless", "WhenAsync", "UnlessAsync"):
                conditional = True
            if name not in MODIFIERS:
                checks.append(_check(f, name, span))
        around = [c for c in conds if c[0] < m.start() < c[1]]
        conditional = conditional or any(c[2] != "RuleSet" for c in around)
        rule_set = next((c[3] for c in around if c[2] == "RuleSet"), "")
        row = {"property": _property(f.text[p_open + 1:p_close]), "checks": checks or ["Custom"], "message": message,
               "conditional": conditional, "async": any(c.split("(")[0].endswith("Async") for c in checks)}
        if rule_set:
            row["rule_set"] = rule_set
        out.append(row)
    return out


def extract(ctx) -> dict:
    rows = []
    for f in ctx.files:
        for t in f.types:
            if t.kind != "class" or "AbstractValidator" not in t.bases:
                continue
            args = t.generic_args.get("AbstractValidator") or [""]
            target = args[0].split(".")[-1]
            rows.append({"name": t.name, "target": target, "target_kind": "entity" if target in ctx.entities else "other",
                         "file": f.rel, "summary": t.doc[:400], "rules": rules(f, t)})
    rows.sort(key=lambda r: (r["target"], r["name"]))
    return {"validators": rows}
