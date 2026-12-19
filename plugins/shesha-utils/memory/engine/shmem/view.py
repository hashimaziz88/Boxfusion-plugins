"""`shmem view`: a single-file, Obsidian-style browser for the whole vault (every project, module and note).

No server, no open port: the notes are embedded as JSON in one HTML file under <vault>/.shmem/view/.
"""
from __future__ import annotations

import hmac
import http.server
import json
import os
import re
import secrets
import sys
from urllib.parse import quote, urlsplit
import webbrowser
from datetime import datetime
from pathlib import Path

from . import findings, graph, observations, settings, tokenomics
from .api import Engine
from .index import WIKILINK
from .vault import Vault, note_kind

TEMPLATE = Path(__file__).with_name("view_template.html")


RISKS_PER_MODULE = 100  # overwrite-risk rows carried per module page; the real total is always reported
SUMMARY_CHARS = 280  # code summaries are trimmed so data.js stays bounded on a large project
MENTION_MIN = 5  # class names shorter than this ('User', 'Note') would match ordinary prose
GRAPH_TYPES = ("session",)  # worklog notes shown in the graph besides knowledge; observations hang off their session


def _go(prefix: str, *parts: str) -> str:
    return prefix + "/".join(quote(str(x), safe="-_.!~*'()") for x in parts)


def _graph(notes: list, pins: list, modules=None) -> dict:
    """One node per knowledge note, session note, project and module, keyed so a project or module note and its pin
    merge into one node; config items and entities are left out. Edges are unique and never self-loops.
    modules: the names the page has a module page for (default: the pinned ones). Any other module opens its vault
    note when there is one, so no node leads to an empty module page."""
    nodes: dict = {}
    by_title: dict = {}
    known = set(modules) if modules is not None else {p.get("module") for p in pins if p.get("module")}
    module_notes: dict = {}
    for n in notes:
        if n["type"] == "module":
            module_notes.setdefault(n["title"], n["id"])

    def key_of(n: dict) -> str | None:
        if n["type"] == "project":
            return "p:" + n["title"]
        if n["type"] == "module":
            return "m:" + n["title"]
        if n.get("kind") == "knowledge" or n["type"] in GRAPH_TYPES:
            return n["id"]
        return None

    def add(k: str, label: str, kind: str, go: str) -> int:
        if k not in nodes:
            nodes[k] = {"k": k, "label": label, "kind": kind, "go": go, "i": len(nodes)}
        return nodes[k]["i"]

    def add_project(p: str) -> int:
        return add("p:" + p, p, "project", _go("#/p/", p))

    def add_module(m: str) -> int:
        go = _go("#/n/", module_notes[m]) if m not in known and m in module_notes else _go("#/m/", m)
        return add("m:" + m, m, "module", go)

    for n in notes:
        by_title.setdefault(n["title"].lower(), n)
        by_title.setdefault(n["id"].lower(), n)
    edges: set = set()

    def edge(a: int, b: int) -> None:
        if a != b:
            edges.add((min(a, b), max(a, b)))

    for n in notes:
        k = key_of(n)
        if k is None:
            continue
        me = (add_project(n["title"]) if n["type"] == "project" else add_module(n["title"]) if n["type"] == "module"
              else add(k, n["title"], n["type"], _go("#/n/", n["id"])))
        if n.get("project") and n["type"] != "project":
            edge(me, add_project(n["project"]))
        if n["type"] != "module":
            for m in n.get("modules") or []:
                edge(me, add_module(m))
        for t in n.get("links") or []:
            o = by_title.get(t.lower())
            ok = key_of(o) if o else None
            if ok is None:
                continue
            other = (add_project(o["title"]) if o["type"] == "project" else add_module(o["title"]) if o["type"] == "module"
                     else add(ok, o["title"], o["type"], _go("#/n/", o["id"])))
            edge(me, other)
    for p in pins:
        if p.get("project") and p.get("module"):
            edge(add_project(p["project"]), add_module(p["module"]))
    out = [{k: v for k, v in n.items() if k != "i"} for n in sorted(nodes.values(), key=lambda x: x["i"])]
    return {"nodes": out, "edges": sorted([a, b] for a, b in edges)}


def _modules(pins: list, inventory_rows: list, risks: dict | None = None) -> dict:
    """Per module: the versions projects pin (and which), what the inventory read per package version, the pinned
    versions nobody has read, and the overwrite-risk total. risks: {module: [rows]} for the module page."""
    out: dict = {}

    def mod(m: str) -> dict:
        return out.setdefault(m, {"versions": [], "inventory": [], "inventory_versions": [], "unread_versions": [],
                                  "risk_total": 0, "risks": []})

    vers: dict = {}
    for p in pins:
        if not p.get("module"):
            continue
        mod(p["module"])
        v = vers.setdefault(p["module"], {}).setdefault(p.get("version") or "", {"projects": set(), "package_ids": set()})
        v["projects"].add(p.get("project") or "")
        if p.get("package_id"):
            v["package_ids"].add(p["package_id"])
    for r in inventory_rows:
        m = mod(r["module"])
        m["inventory"].append({"package_version": r["package_version"] or "", "item_type": r["item_type"] or "",
                               "n": int(r["n"] or 0), "risk": int(r["risk"] or 0)})
        m["risk_total"] += int(r["risk"] or 0)
    for name, m in out.items():
        m["versions"] = [{"version": v, "projects": sorted(d["projects"]), "package_ids": sorted(d["package_ids"])}
                         for v, d in sorted(vers.get(name, {}).items())]
        m["inventory"].sort(key=lambda x: (x["package_version"], x["item_type"]))
        m["inventory_versions"] = sorted({x["package_version"] for x in m["inventory"]})
        m["unread_versions"] = [v["version"] for v in m["versions"]
                                if v["version"] and v["version"] not in m["inventory_versions"]]
        m["risks"] = (risks or {}).get(name, [])
    return dict(sorted(out.items()))


def _module_risks(conn, modules) -> dict:
    """Overwrite risks a module ships or has written into it, capped per module (not the global Findings cap)."""
    out = {}
    for m in modules:
        rows = conn.execute(
            "SELECT module, package_id, package_version, item_type, name, written_into, risk_note FROM inventory "
            "WHERE overwrite_risk = 1 AND (module = ? OR written_into = ?) ORDER BY module, item_type, name LIMIT ?",
            (m, m, RISKS_PER_MODULE)).fetchall()
        if rows:
            out[m] = [{**dict(r), "risk_note": (r["risk_note"] or "")[:SUMMARY_CHARS]} for r in rows]
    return out


def _relations(entities: list) -> dict:
    """{class: {to, from, reflists, external}}: links to entities in this dictionary, the entities that link here,
    reference lists used, and entity-typed fields whose type is not in the dictionary (framework or other modules)."""
    known = {e.get("class_name") for e in entities if e.get("class_name")}
    rel = {c: {"to": [], "from": [], "reflists": [], "external": []} for c in known}
    for e in entities:
        c = e.get("class_name")
        if not c:
            continue
        for pr in e.get("properties") or []:
            kind, typ, name = pr.get("kind"), pr.get("type") or "", pr.get("name") or ""
            if kind == "entity" and typ in known:
                rel[c]["to"].append({"prop": name, "type": typ, "collection": bool(pr.get("collection"))})
                rel[typ]["from"].append({"cls": c, "prop": name})
            elif kind == "entity":
                rel[c]["external"].append({"prop": name, "type": typ})
            elif kind == "reflist":
                rel[c]["reflists"].append({"prop": name, "type": typ})
    return rel


def _mentions(notes: list, dictionary: dict) -> dict:
    """{project: {class: [note ids]}}: knowledge and worklog notes that name an entity as a whole word, in that
    project or in no project. Names shorter than MENTION_MIN are skipped."""
    out: dict = {}
    for p, d in dictionary.items():
        names = sorted({e.get("class_name") for e in d.get("entities") or [] if len(e.get("class_name") or "") >= MENTION_MIN},
                       key=lambda x: (-len(x), x))
        if not names:
            continue
        rx = re.compile(r"\b(" + "|".join(re.escape(x) for x in names) + r")\b")
        hits: dict = {}
        for n in notes:
            if n.get("kind") == "catalogue" or (n.get("project") and n["project"] != p):
                continue
            for cls in sorted(set(rx.findall(n["title"] + "\n" + (n.get("body") or "")))):
                hits.setdefault(cls, []).append(n["id"])
        if hits:
            out[p] = hits
    return out


def _trim(s, n: int = SUMMARY_CHARS) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[:n - 1].rstrip() + "\u2026"


def _code(index, dictionary: dict) -> dict:
    """Per project, from the index (one join of the source facts, done there): services with their endpoints,
    permissions and roles, migrations (newest first), setting definitions, and per entity what touches it."""
    c = index.conn
    out: dict = {}

    def rows(project, kind):
        return [(r, json.loads(r["data"] or "{}")) for r in c.execute(
            "SELECT name, parent, summary, file, data FROM code_items WHERE project = ? AND kind = ? ORDER BY name",
            (project, kind))]

    for (project,) in c.execute("SELECT DISTINCT project FROM code_items ORDER BY project").fetchall():
        eps: dict = {}
        for r, d in rows(project, "endpoint"):
            a = d.get("authorize") or {}
            eps.setdefault(r["parent"], []).append({
                "name": r["name"], "http": d.get("http") or "", "route": d.get("route") or "",
                "route_source": d.get("route_source") or "", "returns": d.get("returns") or "",
                "params": [str(x) for x in d.get("params") or []][:12], "summary": _trim(r["summary"]),
                "auth": a.get("state") or "", "perms": [str(x) for x in a.get("permissions") or []],
                "unresolved": [_trim(x, 120) for x in a.get("unresolved") or []][:5]})
        services = []
        for r, d in rows(project, "service"):
            a = d.get("authorize") or {}
            services.append({"name": r["name"], "summary": _trim(r["summary"]), "file": r["file"] or "",
                             "auth": a.get("state") or "", "perms": [str(x) for x in a.get("permissions") or []],
                             "unresolved": [_trim(x, 120) for x in a.get("unresolved") or []][:5],
                             "entities": [str(x) for x in d.get("entities") or []], "endpoints": eps.get(r["name"], [])})
        perms = [{"name": r["name"], "label": d.get("label") or "", "description": _trim(d.get("description") or r["summary"]),
                  "parent": d.get("parent") or "", "sources": sorted({s.get("kind", "") for s in d.get("sources") or []
                                                                      if isinstance(s, dict)}),
                  "required_by": [f"{x.get('service', '')}.{x.get('endpoint', '')}" for x in d.get("required_by") or []]}
                 for r, d in rows(project, "permission")]
        roles = [{"name": r["name"], "summary": _trim(r["summary"])} for r, d in rows(project, "role")]
        migs = [{"name": r["name"], "number": str(d.get("number") or ""), "summary": _trim(r["summary"]),
                 "work_items": [str(x) for x in d.get("work_items") or []],
                 "ops": {k: v for k, v in (d.get("ops") or {}).items() if v}}
                for r, d in rows(project, "migration")]
        migs.sort(key=lambda m: (m["number"].isdigit(), int(m["number"]) if m["number"].isdigit() else 0, m["name"]),
                  reverse=True)
        settings_ = [{"name": r["name"], "summary": _trim(r["summary"]), "category": d.get("category") or "",
                      "editor_form": d.get("editor_form") or "", "value_type": d.get("value_type") or ""}
                     for r, d in rows(project, "setting")]
        validators = [{"name": r["name"], "target": r["parent"] or "", "summary": _trim(r["summary"]),
                       "rules": len(d.get("rules") or [])} for r, d in rows(project, "validator")]
        out[project] = {"services": services, "permissions": perms, "roles": roles, "migrations": migs,
                        "settings": settings_, "validators": validators, "entities": {}}
    for project, d in dictionary.items():
        for e in d.get("entities") or []:
            cls = e.get("class_name")
            if not cls:
                continue
            ctx = graph.entity_context(index, project, cls)
            ctx["forms"] = [{k: f[k] for k in ("module", "form", "label", "package_version", "match")} for f in ctx["forms"]]
            if any((ctx["services"], ctx["validators"], ctx["migrations"]["count"], ctx["settings"], ctx["forms"])):
                out.setdefault(project, {"services": [], "permissions": [], "roles": [], "migrations": [],
                                         "settings": [], "validators": [], "entities": {}})["entities"][cls] = ctx
    return out


def _token_view(s: dict) -> dict:
    """A token summary with the figures the page shows, worded by tokenomics (the page does no arithmetic)."""
    return {**s, "text": tokenomics.status_text(s, hint=False),
            "fmt": {k: tokenomics.short(s[k]) for k in ("discovery_tokens", "read_tokens_measured", "read_tokens")}
            | {"savings": tokenomics.short(abs(s["savings"]))}}


def _tokens(index, notes: list) -> dict:
    """Token savings for the pages: overall and per project (knowledge and worklog notes, as `shmem tokens` reports),
    and for the observations alone, overall and per project."""
    rep = tokenomics.report(index)
    obs = [n for n in notes if n["type"] == "observation"]
    per: dict = {}
    for n in obs:
        per.setdefault(n.get("project") or "", []).append((n["read_tokens"], n["discovery_tokens"]))
    return {"overall": _token_view(rep["overall"]),
            "projects": {p["project"]: _token_view(p) for p in rep["projects"]},
            "observations": {"overall": _token_view(tokenomics.summarize((n["read_tokens"], n["discovery_tokens"]) for n in obs)),
                             "projects": {p: _token_view(tokenomics.summarize(v)) for p, v in sorted(per.items())}}}


NOTE_KEEP = ("id", "title", "type", "kind", "status")


def _compact(rec: dict) -> dict:
    """Drop empty fields ('', None, [], False) from a note record: 1,500 catalogue stubs carry mostly empty keys.
    The page reads every optional field with a default."""
    return {k: v for k, v in rec.items()
            if k in NOTE_KEEP or not (v is None or v is False or (isinstance(v, (str, list)) and not v))}


def build(vault: Vault, out: Path | None = None) -> Path:
    notes, pins = [], []
    for n in vault.iter_notes():
        notes.append({"id": n.id, "title": n.title, "type": n.type, "kind": note_kind(n), "status": n.status,
                      "scope": n.scope, "project": n.project, "modules": n.modules, "shesha_version": n.shesha_version,
                      "source": n.source, "created": n.created, "updated": n.updated, "generated": n.generated,
                      "path": n.path.relative_to(vault.root).as_posix() if n.path else "",
                      "links": sorted({m.strip() for m in WIKILINK.findall(n.body)}), "body": n.body,
                      "discovery_tokens": tokenomics.discovery(n), "read_tokens": tokenomics.read_tokens(n.title, n.body)})
    for f in sorted((vault.root / "projects").glob("*/_modules.json")):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for m in data.get("modules", []):
            pins.append({"project": data.get("project") or f.parent.name, "module": m.get("module", ""),
                         "version": m.get("version", ""), "package_id": m.get("package_id", "")})
    dictionary: dict = {}
    for fname, key in (("_entities.json", "entities"), ("_reflists.json", "reflists"), ("_jobs.json", "jobs")):
        for f in sorted((vault.root / "projects").glob("*/" + fname)):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            dictionary.setdefault(data.get("project") or f.parent.name, {})[key] = data.get(key, [])
    for d in dictionary.values():
        d["relations"] = _relations(d.get("entities") or [])
    with Engine(vault.root) as eng:
        found = findings.collect(eng)
        conf = settings.snapshot(vault.root, list(eng.vault.iter_notes()))
        observed = observations.view_payload(eng.index)
        inventory = [dict(r) for r in eng.index.conn.execute(
            "SELECT module, package_version, item_type, COUNT(*) AS n, SUM(overwrite_risk) AS risk FROM inventory "
            "GROUP BY module, package_version, item_type")]
        modules = _modules(pins, inventory)
        risks = _module_risks(eng.index.conn, list(modules))
        for m, rows in risks.items():
            modules[m]["risks"] = rows
        code = _code(eng.index, dictionary)
        tokens = _tokens(eng.index, notes)
    mentions = _mentions(notes, dictionary)
    graph_data = _graph(notes, pins, modules)
    for i, n in enumerate(notes):
        # an entity note repeats its dictionary entry: the page opens the entity page instead
        if n["type"] == "entity" and n.get("project") and any(
                e.get("class_name") == n["title"] for e in (dictionary.get(n["project"]) or {}).get("entities") or []):
            n.pop("body")
        notes[i] = _compact(n)
    # Every "<" becomes \u003c (same value in JSON and JS): the served page inlines this into a <script>, where "</script>"
    # would end it and "<!--" then "<script" would make the parser swallow the rest of the page.
    payload = json.dumps({"notes": notes, "pins": pins, "dictionary": dictionary, "modules": modules, "code": code,
                          "mentions": mentions, "graph": graph_data, "findings": found, "settings": conf,
                          "observations": observed, "tokenomics": tokens,
                          "generated": datetime.now().strftime("%Y-%m-%d %H:%M")},
                         ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    target = out or (vault.shmem_dir / "view" / "index.html")
    target.parent.mkdir(parents=True, exist_ok=True)
    # The page and its data are two files, so the page stays small and a browser never has to parse one huge document.
    target.with_name("data.js").write_text("window.VAULT_DATA = " + payload + ";\n", encoding="utf-8")
    target.write_text(TEMPLATE.read_text(encoding="utf-8"), encoding="utf-8")
    return target


def open_in_browser(path: Path) -> None:
    webbrowser.open(path.resolve().as_uri())


MAX_BODY = 64 * 1024
DRAIN_LIMIT = 1024 * 1024  # an oversized body is read and dropped up to here, so the refusal arrives


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'",
    "Cross-Origin-Resource-Policy": "same-origin", "Cross-Origin-Opener-Policy": "same-origin",
}


def _handler(directory: Path, vault_root: Path, token: str):
    """Serves the viewer and one small settings API, for this machine's own browser tab only.

    - Host must be this server (blocks DNS rebinding); an Origin, when sent, must be this server.
    - Sec-Fetch headers: only a top-level navigation may come from another site; scripts, frames and API calls may not.
    - The vault data is inlined into the page itself instead of a separate data.js, so another site cannot pull it in
      with a <script> tag; data.js is not served at all in this mode.
    - Every API call carries a per-run secret that is only in this server's page (a custom header also forces a CORS
      preflight, which is never answered). The page cannot be framed (no clickjacking).
    """

    class Handler(http.server.SimpleHTTPRequestHandler):
        timeout = 15  # a stalled client cannot pin a thread

        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(directory), **kw)

        def _here(self) -> set:
            port = self.server.server_address[1]
            return {f"127.0.0.1:{port}", f"localhost:{port}"}

        def _host_ok(self) -> bool:
            return self.headers.get("Host", "") in self._here()

        def _fetch_ok(self, navigation_allowed: bool) -> bool:
            site, dest = self.headers.get("Sec-Fetch-Site"), self.headers.get("Sec-Fetch-Dest", "")
            if dest in ("iframe", "frame", "embed", "object"):
                return False
            if site in (None, "same-origin", "none"):
                return True
            return navigation_allowed and self.headers.get("Sec-Fetch-Mode") == "navigate" and dest == "document"

        def _api_ok(self) -> bool:
            origin = self.headers.get("Origin")
            if origin is not None and origin not in {"http://" + h for h in self._here()}:
                return False
            sent = self.headers.get("X-Shmem-Token", "").encode("utf-8", "surrogateescape")
            return self._host_ok() and self._fetch_ok(False) and hmac.compare_digest(sent, token.encode("ascii"))

        def _json(self, code: int, obj) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def end_headers(self):
            for k, v in SECURITY_HEADERS.items():
                self.send_header(k, v)
            super().end_headers()

        def log_message(self, fmt, *args):
            if len(args) > 1 and str(args[1]).startswith(("4", "5")):
                sys.stderr.write("viewer: " + (fmt % args) + "\n")

        def _page(self) -> bytes:
            html = (directory / "index.html").read_text(encoding="utf-8")
            data = (directory / "data.js").read_text(encoding="utf-8")  # escapes every "<", so no note text can end or nest the tag
            html = html.replace('<script src="data.js"></script>', "<script>\n" + data + "</script>", 1)
            return html.replace("</head>", f'<meta name="shmem-token" content="{token}">\n</head>', 1).encode("utf-8")

        def _snapshot(self):
            return settings.snapshot(vault_root, settings.notes_from_index(vault_root))

        def do_GET(self):
            path = urlsplit(self.path).path
            if not self._host_ok():
                return self.send_error(403, "wrong host")
            if not self._fetch_ok(path in ("/", "/index.html")):
                return self.send_error(403, "not from another site")
            if path in ("/", "/index.html"):
                body = self._page()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            if path == "/api/settings":
                if not self._api_ok():
                    return self._json(403, {"error": "not allowed"})
                try:
                    return self._json(200, self._snapshot())
                except Exception as exc:  # never drop the connection: say what went wrong
                    return self._json(500, {"error": f"could not read the settings: {exc.__class__.__name__}: {exc}"})
            return self.send_error(404, "not served")  # data.js and the rest stay on disk, not on the network

        do_HEAD = do_GET

        def _read_body(self) -> bytes | None:
            """Read the request body before any answer, refusals included: a response sent while body bytes are still
            unread makes Windows reset the connection, so the client sees an abort instead of the status. Nothing is
            parsed here. A body over MAX_BODY is read and dropped in chunks, up to DRAIN_LIMIT, and None is returned;
            past that, or with a bad length, nothing more is read and the connection is closed after the answer."""
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if 0 <= length <= MAX_BODY:
                return self.rfile.read(length) if length else b""
            self.close_connection = True
            if 0 < length <= DRAIN_LIMIT:
                while length > 0:
                    chunk = self.rfile.read(min(length, MAX_BODY))
                    if not chunk:
                        break
                    length -= len(chunk)
            return None

        def do_POST(self):
            raw = self._read_body()
            if urlsplit(self.path).path != "/api/settings":
                return self._json(404, {"error": "not found"})
            if not self._api_ok():
                return self._json(403, {"error": "not allowed"})
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                return self._json(415, {"error": "send JSON"})
            if not raw:
                return self._json(413, {"error": "body missing or too large"})
            try:
                change = json.loads(raw.decode("utf-8"))
                message = settings.apply(vault_root, change)
            except settings.ConfirmNeeded as exc:
                return self._json(409, {"error": str(exc), "confirm": {"expected": exc.expected, "details": exc.details}})
            except ValueError as exc:  # refused change, bad JSON, unreadable shmem.json
                return self._json(400, {"error": str(exc)})
            except Exception as exc:
                return self._json(500, {"error": f"could not save: {exc.__class__.__name__}: {exc}"})
            try:
                snap = self._snapshot()
            except Exception as exc:  # the change is saved; only the refresh failed
                return self._json(200, {"message": message, "settings": None, "warning": str(exc)})
            return self._json(200, {"message": message, "settings": snap})

        def _refuse(self):
            self._read_body()
            return self._json(405, {"error": "not allowed"})

        do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _refuse

    return Handler


class _Server(http.server.ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second server bind a port another one is already listening on, silently. Without it
    # a busy port fails to bind, as it does on macOS and Linux (where the option only reuses a port left in TIME_WAIT).
    allow_reuse_address = os.name != "nt"


def serve(directory: Path, port: int = 8765, vault_root: Path | None = None, on_ready=None) -> None:
    """Serve the viewer in the foreground on 127.0.0.1 until Ctrl+C. Nothing stays running afterwards.
    With a vault, the Settings page can save changes while this runs; a new secret is made for every run.
    on_ready(url) runs once the port is bound (the CLI opens the browser there, never onto a port that failed)."""
    token = secrets.token_urlsafe(32)
    root = Path(vault_root) if vault_root else directory.parents[1]
    with _Server(("127.0.0.1", port), _handler(directory, root, token)) as httpd:
        url = f"http://127.0.0.1:{httpd.server_address[1]}/index.html"
        print(f"Viewer at {url} (Ctrl+C to stop). Settings can be saved while this runs.", flush=True)
        if on_ready is not None:
            try:
                on_ready(url)
            except Exception:  # noqa: BLE001 - a browser that will not open must not stop the server
                pass
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
