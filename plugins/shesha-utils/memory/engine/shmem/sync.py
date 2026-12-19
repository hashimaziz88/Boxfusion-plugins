"""`shmem sync push` / `shmem sync pull`: the Knowledge Hub is a projection of the vault; the vault wins on conflict.

Push builds one payload from the vault and the index and posts it in chunks. The Hub upserts on stable ids and skips
unchanged content hashes, so a repeated push changes nothing. Pull fetches the review actions people took in the Hub
(PendingChange rows), applies them through `review.apply_change` (which goes through write_note), then acknowledges.
The Hub never writes vault files. The token comes from the environment (SHMEM_HUB_TOKEN or the hub_token plugin
option); it is never written anywhere, and passwords are never stored.
"""
from __future__ import annotations

import getpass
import hashlib
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

from . import config, review, share, tokenomics
from .api import Engine

CHUNK = {"notes": 200, "configItems": 400, "entities": 200, "referenceLists": 100, "jobs": 200, "default": 500}
SYNC_NOTE_TYPES = share.NOTE_TYPES
NOTE_TYPE_NAMES = {"decision": "Decision", "rule": "Rule", "gotcha": "Gotcha", "how-to": "HowTo", "session": "Session",
                   "environment": "Environment", "entity": "Entity", "config-item": "ConfigItem"}
ITEM_TYPE_NAMES = {"form": "Form", "reference-list": "ReferenceList", "permission-definition": "PermissionDefinition",
                   "role": "Role", "notification-type": "NotificationType", "notification-channel": "NotificationChannel",
                   "setting-configuration": "SettingConfiguration", "workflow-definition": "WorkflowDefinition",
                   "entity": "EntityConfig", "file-template": "FileTemplate"}
RISK_NAMES = {"read-only": "ReadOnly", "modifies": "Modifies", "destructive": "Destructive"}
DEFAULT_ROUTES = {"import": "/api/services/ObsBank/Sync/Import", "pending": "/api/services/ObsBank/Sync/GetPendingChanges",
                  "ack": "/api/services/ObsBank/Sync/Acknowledge", "auth": "/api/TokenAuth/Authenticate", "mcp": "/mcp"}


def content_hash(n) -> str:
    """Everything that defines a note except timestamps and location. A measured discovery cost is part of it (so a
    backfill reaches the Hub once); an unmeasured note keeps the hash it always had (no re-push of every note)."""
    fields = [n.type, n.title, n.body.rstrip("\n"), n.status, n.scope, n.project, sorted(n.modules),
              n.shesha_version, n.source, n.supersedes]
    found = tokenomics.discovery(n)
    if found is not None:
        fields.append(found)
    blob = json.dumps(fields, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _publisher(name: str) -> str:
    return "Shesha" if name.startswith("Shesha") else "Boxfusion" if name.startswith("Boxfusion") else "Project"


def build_payload(eng: Engine, only_projects: list | None = None) -> dict:
    return plan(eng, only_projects)[0]


def plan(eng: Engine, only_projects: list | None = None) -> tuple[dict, dict]:
    """The payload to send and a report of what the sharing settings held back (see `share`)."""
    eng.ensure_index()
    root, c = eng.vault.root, eng.index.conn
    wanted = {p.lower() for p in only_projects or []}
    cfg = share.load(eng.vault.root)
    held = {r: 0 for r in share.REASONS}

    def keep(project: str) -> bool:
        return not wanted or (project or "").lower() in wanted

    projects, links = {}, []
    modules: dict = {}
    for f in sorted((root / "projects").glob("*/_modules.json")):
        data = _read(f)
        name = data.get("project") or f.parent.name
        if not keep(name):
            continue
        props = data.get("props") or {}
        version = str(props.get("SheshaVersion", "")).strip("[]")
        projects[name] = {"name": name, "repository": "", "defaultBranch": "", "sheshaVersion": version,
                          "adoProject": "", "description": "", "status": "Active",
                          "sharing": share.enabled(cfg, name)}
        for m in data.get("modules", []):
            modules.setdefault(m["module"], {"packageId": m.get("package_id") or m["module"], "publisher": _publisher(m["module"]),
                                             "latestVersion": m.get("version", ""), "description": ""})
            links.append({"project": name, "module": m.get("package_id") or m["module"], "version": m.get("version", ""),
                          "isPinned": True})
    for f in sorted((root / "projects").glob("*/_project.md")):
        n = eng.vault.read(f)
        if keep(n.project):
            projects.setdefault(n.project, {"name": n.project, "repository": "", "defaultBranch": "", "sheshaVersion": "",
                                            "adoProject": "", "description": "", "status": "Active",
                                            "sharing": share.enabled(cfg, n.project)})

    config_items = []
    for r in c.execute("SELECT * FROM inventory ORDER BY module, item_type, name"):
        modules.setdefault(r["module"], {"packageId": r["package_id"] or r["module"], "publisher": _publisher(r["module"]),
                                         "latestVersion": r["package_version"], "description": ""})
        config_items.append({"owningModule": r["module"], "itemType": ITEM_TYPE_NAMES.get(r["item_type"], "Other"),
                             "writtenInto": r["written_into"], "name": r["name"], "label": r["label"],
                             "modelType": r["model_type"], "packageId": r["package_id"],
                             "packageVersion": r["package_version"], "isOverwriteRisk": bool(r["overwrite_risk"]),
                             "riskNote": r["risk_note"] or ""})

    notes = []
    for n in eng.vault.iter_notes():
        if n.type not in SYNC_NOTE_TYPES or not keep(n.project) and n.project:
            continue
        ok, why = share.decide(cfg, n)
        if not ok:
            held[why] += 1
            continue
        notes.append({"vaultId": n.id, "title": n.title, "body": n.body, "noteType": NOTE_TYPE_NAMES[n.type],
                      "status": n.status.capitalize(), "scope": n.scope.capitalize(), "project": n.project,
                      "module": n.modules[0] if n.modules else "", "sheshaVersion": n.shesha_version, "source": n.source,
                      "extractedOn": n.created, "supersedes": n.supersedes, "contentHash": content_hash(n),
                      "discoveryTokens": tokenomics.discovery(n), "readTokens": tokenomics.read_tokens(n.title, n.body)})

    entities, environments, scripts, nav = [], [], [], []
    for f in sorted((root / "projects").glob("*/_entities.json")):
        d = _read(f)
        if keep(d.get("project", "")):
            for e in d.get("entities", []):
                entities.append({"project": d["project"], "module": e.get("namespace", ""), "className": e["class_name"],
                                 "namespace": e.get("namespace", ""), "tableName": e.get("table_name", ""),
                                 "propertiesJson": json.dumps(e.get("properties", []), ensure_ascii=False),
                                 "propertyCount": len(e.get("properties", [])), "hasCrudApi": bool(e.get("has_crud_api")),
                                 # extra members: a Hub without them ignores unknown JSON members
                                 "kind": e.get("kind", ""), "summary": e.get("summary", ""), "file": e.get("file", "")})
    reflists, jobs = [], []
    for f in sorted((root / "projects").glob("*/_reflists.json")):
        d = _read(f)
        if keep(d.get("project", "")):
            for r in d.get("reflists", []):
                row = {"project": d["project"], "name": r["name"], "listName": r.get("listName", ""), "module": r.get("module", ""),
                       "file": r.get("file", ""), "summary": r.get("summary", ""),
                       "items": [{"value": i.get("value"), "name": i.get("name", ""), "label": i.get("label", ""), "doc": i.get("doc", "")}
                                 for i in r.get("items", [])]}
                reflists.append({**row, "contentHash": _hash(row)})
    for f in sorted((root / "projects").glob("*/_jobs.json")):
        d = _read(f)
        if keep(d.get("project", "")):
            for j in d.get("jobs", []):
                row = {"project": d["project"], "name": j["name"], "kind": j.get("kind", ""), "schedule": j.get("schedule", ""),
                       "cron": j.get("cron", ""), "summary": j.get("summary", ""), "file": j.get("file", ""),
                       "entities": list(j.get("entities", []))}
                jobs.append({**row, "contentHash": _hash(row)})
    for n in eng.vault.iter_notes():
        if n.type == "environment" and keep(n.project):
            if not share.enabled(cfg, n.project):
                held["not_opted_in"] += 1
                continue
            environments.append({"project": n.project, "name": str(n.extra.get("environment", n.title)),
                                 "url": str(n.extra.get("url", "")), "sheshaVersion": n.shesha_version})
    for f in sorted((root / "projects").glob("*/_scripts.json")):
        d = _read(f)
        if keep(d.get("project", "")):
            if d.get("scripts") and not share.enabled(cfg, d.get("project", "")):
                held["not_opted_in"] += len(d["scripts"])
                continue
            for s in d.get("scripts", []):
                scripts.append({"project": d["project"], "environment": s.get("environment", ""), "name": s["name"],
                                "description": s.get("description", ""), "risk": RISK_NAMES.get(s.get("risk", ""), "ReadOnly")})
    for f in sorted((root / "projects").glob("*/_navigation.json")):
        d = _read(f)
        if keep(d.get("project", "")):
            if d.get("rules") and not share.enabled(cfg, d.get("project", "")):
                held["not_opted_in"] += len(d["rules"])
                continue
            for r in d.get("rules", []):
                nav.append({"project": d["project"], "name": r["name"], "site": r.get("site", ""), "role": r.get("role", ""),
                            "page": r.get("page", ""), "accessMode": r.get("accessMode", "read-only")})
    payload = {"projects": list(projects.values()), "modules": list(modules.values()), "links": links,
               "configItems": config_items, "notes": notes, "entities": entities, "referenceLists": reflists, "jobs": jobs,
               "environments": environments, "scripts": scripts, "navigationRules": nav, "retractedNotes": list(cfg["retracted"])}
    return payload, {"held_back": held}


def split(payload: dict):
    """Yield payload slices, each small enough for one request."""
    for key, rows in payload.items():
        size = CHUNK.get(key, CHUNK["default"])
        for i in range(0, len(rows), size):
            yield {key: rows[i:i + size]}


class Hub:
    def __init__(self, base: str, token: str, routes: dict | None = None):
        self.base, self.token = base.rstrip("/"), token
        self.routes = {**DEFAULT_ROUTES, **(routes or {})}

    def _call(self, method: str, route: str, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base + self.routes.get(route, route), data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        with urllib.request.urlopen(req, timeout=120) as resp:
            out = json.loads(resp.read().decode("utf-8") or "{}")
        return out.get("result", out) if isinstance(out, dict) else out

    def mcp_request(self, method: str, params: dict | None = None):
        """One JSON-RPC call to the Hub's MCP endpoint (stateless streamable HTTP, JSON responses)."""
        body = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            body["params"] = params
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + self.routes["mcp"], data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        with urllib.request.urlopen(req, timeout=30) as resp:
            out = json.loads(resp.read().decode("utf-8") or "{}")
        if "error" in out:
            raise ValueError(out["error"].get("message", "MCP error"))
        return out.get("result")

    def import_chunk(self, chunk: dict) -> dict:
        return self._call("POST", "import", chunk)

    def pending(self) -> list:
        return self._call("GET", "pending") or []

    def acknowledge(self, ids: list) -> None:
        self._call("POST", "ack", {"ids": ids})

    def authenticate(self, user: str, password: str) -> str:
        res = self._call("POST", "auth", {"userNameOrEmailAddress": user, "password": password})
        return res["accessToken"]


def _hub(args, s) -> Hub:
    base = getattr(args, "hub_url", None) or s.hub_url
    token = s.hub_token
    user = getattr(args, "user", None)
    if not token and user:
        token = Hub(base, "").authenticate(user, getpass.getpass(f"Hub password for {user} (not stored): "))
    routes = config.vault_settings(s.vault_path).get("hub_routes") if s.vault_path else None
    return Hub(base, token, routes)


def push(args) -> int:
    s = config.load(vault_override=args.vault)
    config.require_vault(settings=s)
    with Engine(s.vault_path) as eng:
        payload, report = plan(eng, getattr(args, "project", None))
        counts = {k: len(v) for k, v in payload.items()}
        held = {k: v for k, v in report["held_back"].items() if v}
        if args.dry_run:
            if getattr(args, "out", None):
                Path(args.out).write_text(json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")
            print(json.dumps({"dry_run": True, "would_send": counts, "held_back": held}))
            return 0
        hub = _hub(args, s)
        totals = {"created": 0, "updated": 0, "unchanged": 0, "errors": 0}
        extra = {"withheld": 0, "retracted": 0}  # counted by a Hub that has the sharing rules; absent from older ones
        try:
            for chunk in split(payload):
                res = hub.import_chunk(chunk) or {}
                for k in totals:
                    totals[k] += int(res.get(k, 0) or 0)
                for k in extra:
                    extra[k] += int(res.get(k, 0) or 0)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            print(f"Hub push failed: {exc}", file=sys.stderr)
            return 1
        totals["changed"] = totals["created"] + totals["updated"]
        hub_side = {f"hub_{k}": v for k, v in extra.items() if v}
        print(json.dumps({"sent": counts, "held_back": held, **totals, **hub_side}))
    return 0 if totals["errors"] == 0 else 1


def pull(args) -> int:
    s = config.load(vault_override=args.vault)
    config.require_vault(settings=s)
    with Engine(s.vault_path) as eng:
        eng.ensure_index()
        hub = _hub(args, s)
        try:
            pending = hub.pending()
        except (urllib.error.URLError, OSError, ValueError) as exc:
            print(f"Hub pull failed: {exc}", file=sys.stderr)
            return 1
        applied, failed, sharing = [], [], []
        for ch in pending:
            if args.dry_run:
                continue
            try:
                payload = json.loads(ch.get("payloadJson") or "{}") if isinstance(ch.get("payloadJson"), str) else (ch.get("payloadJson") or {})
                if str(ch.get("action")) in ("SetSharing", "8"):  # a sharing request made in the Hub
                    outcome = share.apply_request(s.vault_path, payload.get("project", ""), bool(payload.get("enabled")))
                    sharing.append({"project": payload.get("project"), "wants": "on" if payload.get("enabled") else "off", "outcome": outcome})
                else:
                    review.apply_change(eng, ch["action"], ch["noteVaultId"], payload)
                applied.append(ch["id"])
            except (review.ReviewError, KeyError, ValueError) as exc:
                failed.append({"id": ch.get("id"), "error": str(exc)})
        if applied:
            hub.acknowledge(applied)
            eng.index.rebuild()
        out = {"pending": len(pending), "applied": len(applied), "failed": failed, "dry_run": args.dry_run}
        if sharing:
            out["sharing_requests"] = sharing
        print(json.dumps(out))
    return 0 if not failed else 1
