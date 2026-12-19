"""One shared C# lexer for the source extractors. Standard library only, regex plus a small scanner: not a parser.

`mask()` blanks the inside of every string, char literal, comment and preprocessor line while keeping the text's length
and newlines, so brace matching and pattern searches on the masked text never trip over code-looking text inside a
string. Every position in the masked text is the same position in the original, so a literal found in the masked text
is read back from the original with `read_literal`.

Read-only: nothing here writes anywhere. Method bodies are never returned to callers as text.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import modules as modules_mod

# ---------- masking ----------
_START = re.compile(r'//|/\*|\$+"""|"""|\$+@"|@\$+"|\$+"|@"|"|\'|^[ \t]*#', re.M)
_ESC = {"n": "\n", "t": "\t", "r": "\r", "0": "\0", "\\": "\\", '"': '"', "'": "'"}


def _blank(s: str) -> str:
    return re.sub(r"[^\n]", " ", s)


def _end_regular(text: str, i: int) -> int:
    """i is just after the opening quote of a "..." string. Returns the index just after the closing quote."""
    n = len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == '"' or c == "\n":
            return i + 1
        i += 1
    return n


def _end_verbatim(text: str, i: int) -> int:
    n = len(text)
    while i < n:
        if text[i] == '"':
            if i + 1 < n and text[i + 1] == '"':
                i += 2
                continue
            return i + 1
        i += 1
    return n


def _end_hole(text: str, i: int) -> int:
    """i is just after the '{' of an interpolation hole. Skips code, nested strings and braces; returns index after '}'."""
    depth, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in "\"'@$" or text.startswith("/*", i) or text.startswith("//", i):
            m = _START.match(text, i)
            if m and not m.group(0).lstrip().startswith("#"):
                i = _skip_token(text, i, m.group(0))
                continue
        if c == "{":
            depth += 1
        elif c == "}":
            if depth == 0:
                return i + 1
            depth -= 1
        i += 1
    return n


def _end_interpolated(text: str, i: int, verbatim: bool) -> int:
    n = len(text)
    while i < n:
        c = text[i]
        if c == "{":
            if i + 1 < n and text[i + 1] == "{":
                i += 2
                continue
            i = _end_hole(text, i + 1)
            continue
        if c == "}" and i + 1 < n and text[i + 1] == "}":
            i += 2
            continue
        if not verbatim and c == "\\":
            i += 2
            continue
        if c == '"':
            if verbatim and i + 1 < n and text[i + 1] == '"':
                i += 2
                continue
            return i + 1
        if c == "\n" and not verbatim:
            return i + 1
        i += 1
    return n


def _end_raw(text: str, i: int) -> int:
    """i is at the first quote of a raw string literal (three or more quotes)."""
    j = i
    while j < len(text) and text[j] == '"':
        j += 1
    quotes = '"' * (j - i)
    k = text.find(quotes, j)
    return len(text) if k < 0 else k + len(quotes)


def _end_char(text: str, i: int) -> int:
    """i is at the opening apostrophe."""
    if i + 1 < len(text) and text[i + 1] == "\\":
        k = text.find("'", i + 3)
    else:
        k = i + 2 if i + 2 < len(text) and text[i + 2] == "'" else -1
    if k < 0:
        return i + 1  # not a char literal we understand: leave it
    return k + 1


def _skip_token(text: str, i: int, tok: str) -> int:
    """Return the index just after the string/comment/char that starts at i with the matched start token."""
    if tok == "//" or tok.lstrip().startswith("#"):
        k = text.find("\n", i)
        return len(text) if k < 0 else k
    if tok == "/*":
        k = text.find("*/", i + 2)
        return len(text) if k < 0 else k + 2
    if tok == "'":
        return _end_char(text, i)
    if tok.endswith('"""'):
        return _end_raw(text, i + tok.index('"'))
    if "$" in tok:
        return _end_interpolated(text, i + len(tok), verbatim="@" in tok)
    if tok == '@"':
        return _end_verbatim(text, i + 2)
    return _end_regular(text, i + 1)


def mask(text: str) -> str:
    """Same length as `text`, newlines kept. String/char contents, comments and preprocessor lines become spaces;
    the opening and closing quote characters of strings stay, so literals can still be located."""
    out, pos = [], 0
    for m in _START.finditer(text):
        if m.start() < pos:
            continue
        i, tok = m.start(), m.group(0)
        end = _skip_token(text, i, tok)
        out.append(text[pos:i])
        seg = text[i:end]
        if tok.startswith(("//", "/*")) or tok.lstrip().startswith("#") or tok == "'":
            out.append(_blank(seg))
        else:
            q = seg.index('"')
            head = seg[:q + 1]
            closes = seg.endswith('"') and len(seg) > q + 1
            body = seg[q + 1:-1] if closes else seg[q + 1:]
            out.append(head + _blank(body) + ('"' if closes else ""))
        pos = end
    out.append(text[pos:])
    return "".join(out)


_LIT_AT = re.compile(r'\$*@?\$*"')


def read_literal(text: str, i: int) -> str | None:
    """Decode the string literal starting at i (its prefix or opening quote). Interpolated strings return None:
    their value is only known at run time."""
    m = _LIT_AT.match(text, i)
    if not m:
        return None
    tok = m.group(0)
    if "$" in tok:
        return None
    if text.startswith('"""', i):
        end = _end_raw(text, i)
        j = i
        while text[j] == '"':
            j += 1
        return text[j:end - (j - i)].strip("\n")
    if tok.startswith("@"):
        end = _end_verbatim(text, i + 2)
        return text[i + 2:end - 1].replace('""', '"')
    end = _end_regular(text, i + 1)
    raw = text[i + 1:end - 1]
    return re.sub(r"\\(u[0-9a-fA-F]{4}|.)", lambda e: chr(int(e.group(1)[1:], 16)) if e.group(1)[0] == "u" and len(e.group(1)) == 5
                  else _ESC.get(e.group(1), e.group(1)), raw)


def literal_at(text: str, masked: str, span: tuple[int, int]) -> str | None:
    """The decoded literal inside text[span] (the span may include surrounding whitespace), or None."""
    seg = masked[span[0]:span[1]]
    m = re.search(r'\S', seg)
    if not m:
        return None
    return read_literal(text, span[0] + m.start())


# ---------- structure ----------
def match_close(masked: str, i: int, open_ch: str = "{", close_ch: str = "}") -> int:
    """i is at an opening bracket. Returns the index of its matching close, or len(masked) - 1 when unbalanced."""
    depth = 0
    for k in range(i, len(masked)):
        c = masked[k]
        if c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
            if depth == 0:
                return k
    return len(masked) - 1


def block(masked: str, i: int) -> tuple[int, int]:
    """The first {...} block at or after i: (index of '{', index of the matching '}')."""
    start = masked.find("{", i)
    if start < 0:
        return (len(masked), len(masked))
    return (start, match_close(masked, start))


def split_top(masked: str, start: int, end: int, sep: str = ",") -> list[tuple[int, int]]:
    """Spans of masked[start:end] split on `sep` outside (), [], {} and <>."""
    spans, depth, last = [], 0, start
    for k in range(start, end):
        c = masked[k]
        if c in "([{<":
            depth += 1
        elif c in ")]}>":
            depth -= 1
        elif c == sep and depth == 0:
            spans.append((last, k))
            last = k + 1
    if masked[last:end].strip():
        spans.append((last, end))
    return spans


def _xml_to_text(xml: str) -> str:
    s = re.sub(r'<(?:see|seealso)\s+(?:cref|langword|href)="(?:[A-Z]:)?([^"]+)"\s*/>', r"\1", xml)
    s = re.sub(r'<(?:paramref|typeparamref)\s+name="([^"]+)"\s*/>', r"\1", s)
    s = re.sub(r"</?(?:c|b|i|em|strong|code)>", "", s)  # inline markup
    s = re.sub(r"<[^>]+>", " ", s)
    s = s.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    return re.sub(r"\s+", " ", s).strip()


def doc_before(text: str, i: int) -> str:
    """The /// doc comment that ends just before position i, as plain text (the <summary> when there is one).
    Attribute lines between the comment and i are crossed."""
    lines = text[:i].split("\n")
    lines.pop()  # the partial line i is on
    docs: list[str] = []
    while lines:
        s = lines[-1].strip()
        if s.startswith("///"):
            docs.insert(0, s[3:])
            lines.pop()
        elif s.startswith("[") and not docs:
            lines.pop()
        elif not s and not docs:
            lines.pop()
        else:
            break
    if not docs:
        return ""
    xml = "\n".join(docs)
    m = re.search(r"<summary>(.*?)</summary>", xml, re.S)
    return _xml_to_text(m.group(1) if m else xml)


_MODIFIERS = {"public", "private", "protected", "internal", "static", "sealed", "abstract", "partial", "readonly",
              "unsafe", "new", "file", "ref", "virtual", "override", "async", "extern", "const", "volatile", "required",
              "event", "implicit", "explicit", "operator"}


def parse_attribute_list(text: str, masked: str, start: int, end: int) -> list[dict]:
    """Attributes inside one [...] (start/end exclude the brackets)."""
    out = []
    inner_start = start
    m = re.match(r"\s*(assembly|module|return|method|field|property|type|param)\s*:", masked[start:end])
    if m:
        inner_start = start + m.end()
    for s, e in split_top(masked, inner_start, end):
        seg = masked[s:e]
        nm = re.match(r"\s*([\w.]+)\s*(\()?", seg)
        if not nm:
            continue
        name = nm.group(1).split(".")[-1]
        if name.endswith("Attribute"):
            name = name[:-len("Attribute")]
        args = []
        if nm.group(2):
            p_open = s + nm.end() - 1
            p_close = match_close(masked, p_open, "(", ")")
            for a, b in split_top(masked, p_open + 1, p_close):
                args.append(parse_arg(text, masked, a, b))
        out.append({"name": name, "args": args})
    return out


def parse_arg(text: str, masked: str, a: int, b: int) -> dict:
    """One argument: {'literal': value} | {'name': n, 'value': {...}} | {'expr': 'Dotted.Identifier or code text'}."""
    seg = masked[a:b]
    named = re.match(r"\s*(\w+)\s*(?<![=!<>])=(?!=)\s*", seg) or re.match(r"\s*(\w+)\s*:(?!:)\s*", seg)
    if named:
        return {"name": named.group(1), "value": parse_arg(text, masked, a + named.end(), b)}
    if re.fullmatch(r'@?"[^"]*"', seg.strip()):  # exactly one plain or verbatim literal (contents are blanked)
        val = literal_at(text, masked, (a, b))
        if val is not None:
            return {"literal": val}
    return {"expr": re.sub(r"\s+", " ", text[a:b].strip())}


def attributes_before(masked: str, text: str, i: int) -> tuple[list[dict], int]:
    """Attributes written before position i (the start of a declaration). Returns (attrs, start of the first one)."""
    attrs: list[dict] = []
    k = i
    while True:
        j = k - 1
        while j >= 0 and masked[j] in " \t\r\n":
            j -= 1
        if j < 0 or masked[j] != "]":
            break
        depth, o = 0, j
        while o >= 0:
            if masked[o] == "]":
                depth += 1
            elif masked[o] == "[":
                depth -= 1
                if depth == 0:
                    break
            o -= 1
        if o < 0:
            break
        # an indexer or array type ends in ']' too: an attribute list starts a line, or follows the end of a statement
        # or block, or another attribute list, on the same line (`namespace A { [X] class C`, `} [X] class C`,
        # `using Y; [X] class C`, `[X] [Y] class C`)
        line_start = masked.rfind("\n", 0, o) + 1
        before = masked[:o].rstrip()
        if masked[line_start:o].strip() and before[-1:] not in ("{", "}", ";", "]"):
            break
        if re.match(r"\s*(assembly|module)\s*:", masked[o + 1:j]):
            break  # [assembly: ...] / [module: ...] target the assembly, never the type that follows
        attrs = parse_attribute_list(text, masked, o + 1, j) + attrs
        k = o
    return attrs, k


@dataclass
class TypeDecl:
    kind: str
    name: str
    bases: list
    attrs: list
    doc: str
    body_span: tuple
    namespace: str
    decl_start: int
    modifiers: list = field(default_factory=list)
    parent: str = ""
    generic_args: dict = field(default_factory=dict)  # base name -> [type args]

    @property
    def full_name(self) -> str:
        return ".".join(p for p in (self.namespace, self.parent, self.name) if p)


@dataclass
class Member:
    kind: str  # method | ctor | property | field | event | other
    name: str
    return_type: str = ""
    params: list | None = None
    modifiers: list = field(default_factory=list)
    attrs: list = field(default_factory=list)
    doc: str = ""
    header_span: tuple = (0, 0)
    body_span: tuple | None = None  # for callers that scan a body; never stored
    initializer: str = ""  # fields only: the text after '='


_TYPE_DECL = re.compile(r"\b(class|interface|struct|enum|record(?:\s+(?:struct|class))?)\s+(@?[A-Za-z_]\w*)")
_NAMESPACE = re.compile(r"\bnamespace\s+([\w.]+)\s*([;{])")
_NOT_NAMES = {"where", "new", "struct", "class", "unmanaged", "notnull", "default"}


def _namespaces(masked: str) -> list[tuple[int, int, str]]:
    out = []
    for m in _NAMESPACE.finditer(masked):
        if m.group(2) == ";":
            out.append((m.start(), len(masked), m.group(1)))
        else:
            s, e = block(masked, m.end() - 1)
            out.append((s, e, m.group(1)))
    return out


def _namespace_at(spaces, i: int) -> str:
    return ".".join(name for s, e, name in sorted(spaces) if s <= i <= e)


def _decl_start(masked: str, i: int) -> tuple[int, list]:
    """Walk back over modifiers from the type keyword at i. Returns (start, modifiers)."""
    mods: list[str] = []
    k = i
    while True:
        m = re.search(r"(\w+)\s*$", masked[max(0, k - 40):k])
        if not m or m.group(1) not in _MODIFIERS:
            break
        mods.insert(0, m.group(1))
        k = k - (len(masked[max(0, k - 40):k]) - m.start())
    return k, mods


def _split_generic(name: str) -> tuple[str, list]:
    m = re.match(r"\s*([\w.]+)\s*(?:<(.*)>)?\s*$", name, re.S)
    if not m:
        return name.strip(), []
    args = []
    if m.group(2):
        depth, cur = 0, ""
        for ch in m.group(2):
            if ch == "<":
                depth += 1
            elif ch == ">":
                depth -= 1
            if ch == "," and depth == 0:
                args.append(cur.strip())
                cur = ""
            else:
                cur += ch
        if cur.strip():
            args.append(cur.strip())
    return m.group(1).split(".")[-1], args


def types(masked: str, text: str) -> list[TypeDecl]:
    spaces = _namespaces(masked)
    found: list[TypeDecl] = []
    for m in _TYPE_DECL.finditer(masked):
        name = m.group(2).lstrip("@")
        if name in _NOT_NAMES:
            continue
        # `where T : class` and similar constraints: the keyword follows ':' or ','
        before = masked[max(0, m.start() - 3):m.start()].strip()
        if before.endswith((":", ",")):
            continue
        kind = m.group(1).split()[0]
        start, mods = _decl_start(masked, m.start())
        attrs, attr_start = attributes_before(masked, text, start)
        doc = doc_before(text, attr_start)
        k = m.end()
        if k < len(masked) and masked[k] == "<":
            k = match_close(masked, k, "<", ">") + 1
        # primary constructor
        j = k
        while j < len(masked) and masked[j] in " \t\r\n":
            j += 1
        if j < len(masked) and masked[j] == "(":
            k = match_close(masked, j, "(", ")") + 1
        brace = masked.find("{", k)
        semi = masked.find(";", k)
        if brace < 0 or (0 <= semi < brace):
            head_end, body = (semi if semi >= 0 else len(masked)), (semi, semi)
        else:
            head_end, body = brace, (brace, match_close(masked, brace))
        head = masked[k:head_end]
        head = re.split(r"\bwhere\b", head)[0]
        bases, generic_args = [], {}
        if ":" in head:
            colon = k + head.index(":")
            for a, b in split_top(masked, colon + 1, k + len(head)):
                bname, gargs = _split_generic(text[a:b])
                if bname:
                    bases.append(bname)
                    generic_args[bname] = gargs
        found.append(TypeDecl(kind=kind, name=name, bases=bases, attrs=attrs, doc=doc, body_span=body,
                              namespace=_namespace_at(spaces, m.start()), decl_start=attr_start, modifiers=mods,
                              generic_args=generic_args))
    for t in found:  # nested types: the enclosing type is the innermost body that contains the declaration
        outer = [o for o in found if o is not t and o.body_span[0] < t.decl_start < o.body_span[1]]
        if outer:
            t.parent = max(outer, key=lambda o: o.body_span[0]).name
    return found


def _params(text: str, masked: str, a: int, b: int) -> list[str]:
    out = []
    for s, e in split_top(masked, a, b):
        seg = masked[s:e]
        # drop attributes and default values, keep "Type name"
        seg_text = text[s:e]
        cut = seg.find("=")
        if cut >= 0:
            seg_text, seg = seg_text[:cut], seg[:cut]
        seg_text = re.sub(r"^\s*(\[[^\]]*\]\s*)+", "", seg_text)
        words = re.sub(r"\b(this|ref|out|in|params|scoped)\s+", "", seg_text.strip())
        out.append(re.sub(r"\s+", " ", words).strip())
    return out


def members(decl: TypeDecl, masked: str, text: str) -> list[Member]:
    """Members declared directly in the type body (depth 1). Nested types, lambdas and local functions are skipped.
    A header that cannot be read is recorded by name only, never guessed."""
    s0, e0 = decl.body_span
    if e0 <= s0:
        return []
    out: list[Member] = []
    i, seg_start, n = s0 + 1, s0 + 1, e0
    while i < n:
        c = masked[i]
        if c in "([":
            i = match_close(masked, i, c, ")" if c == "(" else "]") + 1
            continue
        if c == "{" or c == ";" or (c == "=" and masked[i + 1:i + 2] == ">"):
            header = (seg_start, i)
            body = None
            if c == "{":
                close = match_close(masked, i)
                body = (i, close)
                end = close + 1
                rest = re.match(r"\s*=[^;]*;", masked[end:n])  # property initializer: { get; set; } = value;
                if rest and "(" not in masked[header[0]:header[1]]:
                    end += rest.end()
            elif c == ";":
                end = i + 1
            else:  # expression body: to the next ';' at this depth
                k = i + 2
                while k < n and masked[k] != ";":
                    if masked[k] in "([{":
                        k = match_close(masked, k, masked[k], {"(": ")", "[": "]", "{": "}"}[masked[k]])
                    k += 1
                body = (i + 2, k)
                end = k + 1
            mem = _member(text, masked, header, body, decl.name)
            if mem is not None:
                out.append(mem)
            i = seg_start = end
            continue
        if c == "}":  # stray close: stop
            break
        i += 1
    return out


_HEADER = re.compile(r"^(?P<mods>(?:\s*\b(?:%s)\b)*)\s*(?P<rest>.*)$" % "|".join(sorted(_MODIFIERS)), re.S)


def _member(text: str, masked: str, header: tuple, body, class_name: str) -> Member | None:
    a, b = header
    attrs: list[dict] = []
    # leading attributes
    while True:
        m = re.match(r"\s*\[", masked[a:b])
        if not m:
            break
        o = a + m.end() - 1
        close = match_close(masked, o, "[", "]")
        attrs += parse_attribute_list(text, masked, o + 1, close)
        a = close + 1
    seg = masked[a:b]
    if not seg.strip():
        return None
    lead = len(seg) - len(seg.lstrip())
    doc = doc_before(text, a + lead) or doc_before(text, header[0] + (len(masked[header[0]:b]) - len(masked[header[0]:b].lstrip())))
    if re.search(r"\b(class|interface|struct|enum|record)\s+\w+", seg) and "(" not in seg.split("class")[0]:
        return None  # a nested type
    hm = _HEADER.match(seg)
    mods = (hm.group("mods") or "").split()
    rest_start = a + hm.start("rest")
    rest = hm.group("rest")
    is_event = "event" in mods
    field_init = ""
    eq = _top_eq(rest)
    if eq >= 0:  # a field with an initializer (a '{' block after '=' is a collection initializer)
        field_init = re.sub(r"\s+", " ", text[rest_start + eq + 1:b]).strip()
        rest = rest[:eq]
        body = None
    paren = _first_call_paren(rest)
    if paren >= 0:
        before = rest[:paren].rstrip()
        gm = re.search(r"(@?[A-Za-z_]\w*)\s*(<[^()]*>)?\s*$", before)
        if not gm:
            return Member(kind="other", name="", modifiers=mods, attrs=attrs, doc=doc, header_span=header, body_span=body)
        name = gm.group(1).lstrip("@")
        ret = re.sub(r"\s+", " ", before[:gm.start()]).strip()
        p_open = rest_start + paren
        p_close = match_close(masked, p_open, "(", ")")
        try:
            params = _params(text, masked, p_open + 1, p_close)
        except Exception:  # noqa: BLE001 - name-only rather than a guess
            params = None
        if name == class_name and not ret:
            kind = "ctor"
        elif ret.endswith("operator") or name == "operator" or "~" in before:
            kind, name = "other", name
        else:
            kind = "method"
        return Member(kind=kind, name=name, return_type=text[rest_start:rest_start + len(ret)].strip() if ret else "",
                      params=params, modifiers=mods, attrs=attrs, doc=doc, header_span=header, body_span=body)
    words = re.findall(r"@?[A-Za-z_][\w.]*(?:<[^;{}]*?>)?(?:\[\])?\??", rest)
    if not words:
        return None
    name = words[-1].lstrip("@")
    if "this" == name or "[" in rest and "this[" in rest.replace(" ", ""):
        return Member(kind="other", name="this", modifiers=mods, attrs=attrs, doc=doc, header_span=header, body_span=body)
    rtype = re.sub(r"\s+", " ", text[rest_start:rest_start + rest.rstrip().rfind(name)]).strip() if name in rest else ""
    if is_event:
        kind = "event"
    elif body is not None and masked[body[0]] == "{" or (body is not None and masked[body[0] - 2:body[0]] == "=>"):
        kind = "property"
    else:
        kind = "field"
    return Member(kind=kind, name=name, return_type=rtype, modifiers=mods, attrs=attrs, doc=doc, header_span=header,
                  body_span=body, initializer=field_init)


def _top_eq(s: str) -> int:
    depth = 0
    for k, c in enumerate(s):
        if c in "(<[{":
            depth += 1
        elif c in ")>]}":
            depth -= 1
        elif c == "=" and depth <= 0 and s[k + 1:k + 2] not in ("=", ">") and s[k - 1:k] not in ("=", "!", "<", ">"):
            return k
    return -1


def _first_call_paren(s: str) -> int:
    m = re.search(r"[A-Za-z_]\w*\s*(<[^()]*>)?\s*\(", s)
    return m.end() - 1 if m else -1


# ---------- files ----------
def iter_cs(root: Path, skip=None):
    """(rel_path, text, masked) for every .cs file under root. Read-only; skips build output and tool folders."""
    skip = modules_mod.SKIP_DIRS if skip is None else skip
    root = Path(root)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in skip and not d.startswith("."))
        for fn in sorted(filenames):
            if not fn.endswith(".cs"):
                continue
            p = Path(dirpath) / fn
            try:
                text = p.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                continue
            yield p.relative_to(root).as_posix(), text, mask(text)


@dataclass(eq=False)
class SourceFile:
    rel: str
    text: str
    masked: str
    assembly: str = ""
    _types: list | None = None

    @property
    def types(self) -> list[TypeDecl]:
        if self._types is None:
            self._types = types(self.masked, self.text)
        return self._types

    def members(self, decl: TypeDecl) -> list[Member]:
        return members(decl, self.masked, self.text)

    def type_at(self, i: int) -> TypeDecl | None:
        inside = [t for t in self.types if t.body_span[0] < i < t.body_span[1]]
        return max(inside, key=lambda t: t.body_span[0]) if inside else None


_CONST = re.compile(r"\b(?:const|static\s+readonly|readonly\s+static)\s+(?:string|int|long|bool)\s+(\w+)\s*=\s*")


class ConstTable:
    """String/number constants declared in the scanned files. There is no way to list them: a caller asks for one
    expression it found in an attribute or call argument, so an unreferenced constant never reaches any output."""

    def __init__(self, files):
        self._by_class: dict[str, dict[str, str]] = {}
        for f in files:
            for m in _CONST.finditer(f.masked):
                t = f.type_at(m.start())
                if t is None:
                    continue
                end = f.masked.find(";", m.end())
                if end < 0:
                    continue
                self._by_class.setdefault(t.name, {}).setdefault(m.group(1), f.text[m.end():end].strip())

    def resolve(self, expr: str, scope_class: str = "", _depth: int = 0) -> str | None:
        """Class.Name, a bare Name in scope_class, nameof(X), a literal, '+' concatenation, through at most a few
        alias hops. None when any part cannot be resolved."""
        expr = (expr or "").strip()
        if not expr or _depth > 3:
            return None
        if expr.startswith(('"', '@"')):
            if re.fullmatch(r'@?"[^"]*"', mask(expr).strip()):
                return read_literal(expr, 0)
            return self._concat(expr, scope_class, _depth)
        if re.fullmatch(r"-?\d+L?", expr):
            return expr.rstrip("L")
        nm = re.fullmatch(r"nameof\(\s*([\w.]+)\s*\)", expr)
        if nm:
            return nm.group(1).split(".")[-1]
        if "+" in mask(expr):
            return self._concat(expr, scope_class, _depth)
        dm = re.fullmatch(r"(?:global::)?([\w.]+)", expr)
        if not dm:
            return None
        parts = dm.group(1).split(".")
        if len(parts) == 1:
            cls, name = scope_class, parts[0]
        else:
            cls, name = parts[-2], parts[-1]
        value = self._by_class.get(cls, {}).get(name)
        if value is None:
            return None
        return self.resolve(value, cls, _depth + 1)

    def _concat(self, expr: str, scope_class: str, depth: int) -> str | None:
        masked = mask(expr)
        pieces = []
        for a, b in split_top(masked, 0, len(masked), "+"):
            v = self.resolve(expr[a:b], scope_class, depth + 1)
            if v is None:
                return None
            pieces.append(v)
        return "".join(pieces) if pieces else None
