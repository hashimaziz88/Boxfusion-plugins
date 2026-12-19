"""NuGet module pull: what each Shesha.*, Boxfusion.* and project package brings into a project.

Ported from the seed script (extract_shaconfig_from_dlls.py). Each DLL carries embedded .shaconfig archives as managed
resources (a 4-byte length, then a zip). For every archive this lists the configuration items it ships: type, module,
name, label, model type, and which package and version shipped it.

Source order: the newest Web.Host bin folder (with its deps.json for exact versions), then ~/.nuget/packages, then a
temporary restore outside the repo. Feed credentials are never written anywhere; nothing is restored inside a repo.
"""
from __future__ import annotations

import io
import json
import os
import re
import struct
import subprocess
import tempfile
import zipfile
from collections import defaultdict
from pathlib import Path

from .. import config, graph, project_resolver
from ..api import Engine
from ..vault import Note, safe_name, stable_id
from . import modules as modules_mod

FAMILY_PREFIXES = ("Shesha", "Boxfusion")
NOTE_TYPES_WITH_NOTES = ("form", "reference-list")
SOURCE = "extractor:packages"


# ---------- reading DLLs ----------
def iter_archives(data: bytes):
    """Yield (offset, zipfile) for every well-formed length-prefixed zip embedded in the bytes."""
    pos = 0
    while True:
        i = data.find(b"PK\x03\x04", pos)
        if i < 0:
            return
        if i < 4:
            pos = i + 4
            continue
        ln = struct.unpack("<I", data[i - 4:i])[0]
        if 22 < ln <= len(data) - i:
            try:
                yield i, zipfile.ZipFile(io.BytesIO(data[i:i + ln]))
                pos = i + ln
                continue
            except (zipfile.BadZipFile, ValueError):
                pass
        pos = i + 4


def _norm_path(p: str) -> str:
    return p.replace("\\", "/")


def archive_items(z: zipfile.ZipFile) -> list[dict] | None:
    """Config items in one archive, or None when it is not a .shaconfig (for example an Excel template)."""
    items, is_config = [], False
    for n in z.namelist():
        if n.endswith("/") or not n.lower().endswith(".json"):
            continue
        try:
            j = json.loads(z.read(n).decode("utf-8-sig"))
        except (ValueError, KeyError, UnicodeDecodeError):
            continue
        if not isinstance(j, dict):
            continue
        path = _norm_path(n)
        parts = path.split("/")
        item_type = j.get("ItemType") or j.get("itemType") or (parts[1] if len(parts) >= 3 else "")
        if not (j.get("ItemType") or j.get("itemType") or len(parts) >= 3):
            continue
        is_config = True
        items.append({"path": path, "item_type": str(item_type),
                      "module": str(j.get("ModuleName") or j.get("moduleName") or (parts[0] if len(parts) >= 3 else "")),
                      "name": str(j.get("Name") or j.get("name") or Path(parts[-1]).stem),
                      "label": str(j.get("Label") or j.get("label") or ""),
                      "model_type": str(j.get("ModelType") or j.get("modelType") or "")})
    return items if is_config else None


def scan_dll(path: Path) -> dict:
    data = Path(path).read_bytes()
    archives, office = 0, 0
    entries: list[dict] = []
    for _, z in iter_archives(data):
        items = archive_items(z)
        if items is None:
            office += 1
            continue
        archives += 1
        entries.extend(items)
    return {"archives": archives, "ignored_office_documents": office, "entries": entries}


# ---------- where the DLLs are ----------
def find_bin(repo_root: Path) -> Path | None:
    """The newest Web.Host bin folder: highest target framework, then most recent build. Worktree copies are skipped."""
    root = Path(repo_root).resolve()
    candidates = []
    for dirpath, dirnames, _ in os.walk(root):
        rel = Path(dirpath).relative_to(root).parts
        dirnames[:] = [d for d in dirnames if d not in modules_mod.SKIP_DIRS or d == "bin"]
        if len(rel) > 7:
            dirnames[:] = []
            continue
        if rel and rel[-1] == "bin" and "Host" in " ".join(rel):
            for tfm in Path(dirpath).glob("*/net*"):
                if tfm.is_dir() and list(tfm.glob("*.deps.json")):
                    m = re.match(r"net(\d+)", tfm.name)
                    candidates.append((int(m.group(1)) if m else 0, tfm.stat().st_mtime, tfm))
            dirnames[:] = []
    return max(candidates)[2] if candidates else None


def read_deps(bin_dir: Path) -> dict:
    """dll file name (lower) -> {id, version, type}, from the Web.Host deps.json."""
    out: dict = {}
    for f in sorted(Path(bin_dir).glob("*.deps.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        libs = d.get("libraries", {})
        for tgt in d.get("targets", {}).values():
            for key, body in tgt.items():
                pid, _, ver = key.partition("/")
                kind = libs.get(key, {}).get("type", "package")
                for rel in (body.get("runtime") or {}):
                    out.setdefault(Path(rel).name.lower(), {"id": pid, "version": ver, "type": kind})
    return out


def dlls_in_bin(bin_dir: Path, deps: dict) -> list[dict]:
    found = []
    for dll in sorted(Path(bin_dir).glob("*.dll")):
        info = deps.get(dll.name.lower())
        stem = dll.stem
        if not (stem.startswith(FAMILY_PREFIXES) or (info and info["type"] == "project")):
            continue
        found.append({"path": dll, "package_id": info["id"] if info else stem,
                      "version": info["version"] if info else "", "kind": info["type"] if info else "unknown"})
    return found


def dlls_in_nuget_cache(packages: list[dict], cache: Path | None = None) -> list[dict]:
    cache = cache or Path(os.environ.get("NUGET_PACKAGES") or Path.home() / ".nuget" / "packages")
    found = []
    for p in packages:
        base = cache / p["id"].lower() / p["version"] / "lib"
        if not base.is_dir():
            continue
        tfms = sorted((d for d in base.iterdir() if d.is_dir()), key=lambda d: d.name, reverse=True)
        for tfm in tfms:
            hits = [d for d in tfm.glob("*.dll") if d.stem.lower() == p["id"].lower()]
            if hits:
                found.append({"path": hits[0], "package_id": p["id"], "version": p["version"], "kind": "package"})
                break
    return found


def temp_restore(packages: list[dict], repo_root: Path) -> list[dict]:
    """Last resort: restore the packages into a temp folder, using the repo's nuget.config. Never inside the repo,
    never writes credentials. Needs the .NET SDK."""
    dotnet = "dotnet"
    try:
        subprocess.run([dotnet, "--version"], capture_output=True, timeout=20, check=True)
    except (OSError, subprocess.SubprocessError):
        return []
    tmp = Path(tempfile.mkdtemp(prefix="shmem-restore-"))
    refs = "\n".join(f'    <PackageReference Include="{p["id"]}" Version="{p["version"]}" />' for p in packages if p["version"])
    (tmp / "restore.csproj").write_text(
        f'<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup>'
        f"<ItemGroup>\n{refs}\n</ItemGroup></Project>", encoding="utf-8")
    cfg = next((c for c in (Path(repo_root) / "nuget.config", Path(repo_root) / "NuGet.config") if c.exists()), None)
    cmd = [dotnet, "restore", str(tmp / "restore.csproj"), "--packages", str(tmp / "pkgs")]
    if cfg:
        cmd += ["--configfile", str(cfg)]
    try:
        subprocess.run(cmd, capture_output=True, timeout=600, cwd=str(tmp))
    except (OSError, subprocess.SubprocessError):
        return []
    return dlls_in_nuget_cache(packages, tmp / "pkgs")


# ---------- aggregation and risk ----------
def _related(a: str, b: str) -> bool:
    a, b = a.lower(), b.lower()
    return a == b or a.startswith(b + ".") or b.startswith(a + ".")


def aggregate(dll: dict, scan: dict, extra_own: set | None = None) -> list[dict]:
    """Unique (type, module, name) items for one package, with how many archive entries carried each."""
    own = modules_mod.module_of_package(dll["package_id"])
    own_all = {own.lower()} | {m.lower() for m in (extra_own or set())}
    groups: dict = {}
    for e in scan["entries"]:
        key = (e["item_type"], e["module"].lower(), e["name"].lower())
        g = groups.get(key)
        if g is None:
            groups[key] = g = {"package_id": dll["package_id"], "package_version": dll["version"],
                               "owning_module": own, "item_type": e["item_type"], "name": e["name"],
                               "label": e["label"], "model_type": e["model_type"], "written_into": e["module"],
                               "path": e["path"], "entries": 0}
        g["entries"] += 1
        g["label"] = g["label"] or e["label"]
        g["model_type"] = g["model_type"] or e["model_type"]
    for g in groups.values():
        reasons = []
        if g["written_into"] and not any(_related(g["written_into"], o) for o in own_all):
            reasons.append(f"writes into {g['written_into']}, not its own module {own}")
        g["risk"] = reasons
    return list(groups.values())


def mark_shared(items: list[dict]) -> None:
    by_key = defaultdict(set)
    for it in items:
        by_key[(it["item_type"], it["written_into"].lower(), it["name"].lower())].add(it["package_id"])
    for it in items:
        pkgs = by_key[(it["item_type"], it["written_into"].lower(), it["name"].lower())]
        if len(pkgs) > 1:
            it["risk"].append("also shipped by " + ", ".join(sorted(pkgs - {it["package_id"]})))
        it["overwrite_risk"] = bool(it["risk"])


# ---------- orchestration ----------
def canonical_case(pins: list[dict], dlls: list[dict]) -> list[dict]:
    """Package ids differ in case between csproj and deps.json (Shesha.CRM vs Shesha.Crm); the build's casing wins."""
    real = {d["package_id"].lower(): d["package_id"] for d in dlls}
    for pin in pins:
        for p in pin["packages"]:
            p["id"] = real.get(p["id"].lower(), p["id"])
        pin["package_id"] = real.get(pin["package_id"].lower(), pin["package_id"])
        pin["module"] = modules_mod.module_of_package(pin["package_id"])
    merged: dict = {}
    for pin in pins:
        if pin["module"] in merged:
            merged[pin["module"]]["packages"].extend(pin["packages"])
        else:
            merged[pin["module"]] = pin
    return sorted(merged.values(), key=lambda p: p["module"])


def _bin_label(deps_bin: Path, repo_root: Path) -> str:
    """'bin:<path relative to the repo>' for the vault; an absolute local path is never stored."""
    try:
        return f"bin:{deps_bin.resolve().relative_to(repo_root.resolve()).as_posix()}"
    except ValueError:
        return "bin:(outside the repo)"


def refresh(eng: Engine, project: str, repo_root: Path, bin_dir: Path | None = None, allow_restore: bool = True) -> dict:
    repo_root = Path(repo_root)
    mods = modules_mod.extract(repo_root)
    deps_bin = Path(bin_dir) if bin_dir else find_bin(repo_root)
    source, dlls = "none", []
    if deps_bin:
        dlls = dlls_in_bin(deps_bin, read_deps(deps_bin))
        source = _bin_label(deps_bin, repo_root)
    if not dlls:
        dlls = dlls_in_nuget_cache(mods["packages"])
        source = "nuget-cache"
    if not dlls and allow_restore:
        dlls = temp_restore(mods["packages"], repo_root)
        source = "temp-restore"
    if not dlls:
        source = "none"

    pins = canonical_case(mods["modules"], dlls)
    extra_own = {c["module_name"] for c in mods["code_modules"] if c["module_name"]}
    all_items, per_package, ignored = [], [], 0
    for dll in dlls:
        scan = scan_dll(dll["path"])
        if not scan["entries"]:
            continue
        ignored += scan["ignored_office_documents"]
        items = aggregate(dll, scan, extra_own if dll["kind"] == "project" else None)
        all_items.extend(items)
        per_package.append({"package_id": dll["package_id"], "version": dll["version"], "archives": scan["archives"],
                            "entries": len(scan["entries"]), "unique": len(items)})
    mark_shared(all_items)

    pdir = f"projects/{safe_name(project)}"
    eng.vault.write_json(f"{pdir}/_modules.json", {
        "project": project, "modules": pins, "npm_unmatched": mods["npm_unmatched"],
        "code_modules": mods["code_modules"], "props": mods["props"], "inventory_source": source})
    by_module: dict = defaultdict(list)
    for it in all_items:
        by_module[it["owning_module"]].append(it)
    for module, items in by_module.items():
        rel = f"modules/{safe_name(module)}/_inventory.json"
        fresh = [{**{k: v for k, v in i.items() if k != "owning_module"}, "module": module} for i in items]
        # Several projects pin different versions of one module. Replace only the package versions this run read and keep
        # the rest, so a refresh for one project never erases what another project's refresh found.
        replaced = {(i["package_id"], i["package_version"]) for i in fresh}
        kept = [i for i in _read_inventory(eng.vault.root / rel)
                if (i.get("package_id"), i.get("package_version")) not in replaced]
        merged = sorted(kept + fresh, key=lambda i: (i["item_type"], i["package_id"], i["package_version"], i["name"].lower()))
        eng.vault.write_json(rel, {"module": module, "packages": sorted({(i["package_id"], i["package_version"]) for i in merged}),
                                   "items": merged})
    eng.index.rebuild()  # pins and inventory are now queryable; the notes below link to them

    written = _write_notes(eng, all_items)
    eng.index.rebuild()
    structure = graph.refresh_structure(eng.vault, eng.index)
    eng.index.rebuild()
    totals = _totals(all_items)
    return {"project": project, "source": source, "packages": per_package, "totals": totals,
            "overwrite_risks": sum(1 for i in all_items if i["overwrite_risk"]), "notes": written,
            "ignored_office_documents": ignored, **structure}


def _read_inventory(path: Path) -> list[dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("items", [])
    except (OSError, ValueError):
        return []


def _totals(items: list[dict]) -> dict:
    out: dict = {}
    for it in items:
        e = out.setdefault(it["package_id"], {}).setdefault(it["item_type"], {"entries": 0, "unique": 0})
        e["entries"] += it["entries"]
        e["unique"] += 1
    return out


def _write_notes(eng: Engine, items: list[dict]) -> int:
    pins = defaultdict(list)
    for row in eng.index.conn.execute("SELECT project, module, version FROM pins ORDER BY project"):
        pins[(row["module"], row["version"])].append(row["project"])
    n_written = 0
    for it in items:
        if it["item_type"] not in NOTE_TYPES_WITH_NOTES:
            continue
        used = pins.get((it["owning_module"], it["package_version"]), [])
        label = f" ({it['label']})" if it["label"] and it["label"] != it["name"] else ""
        lines = [f"{it['item_type']} `{it['name']}`{label} ships in {it['package_id']} {it['package_version']}, "
                 f"written into module `{it['written_into'] or 'unknown'}`.",
                 f"Owning module: [[{it['owning_module']}]]."]
        if it["model_type"]:
            lines.append(f"Model type: `{it['model_type']}`.")
        if used:
            lines.append("Pinned at this version by: " + ", ".join(f"[[{p}]]" for p in used) + ".")
        if it["risk"]:
            lines.append("Overwrite risk: " + "; ".join(it["risk"]) + ".")
        title = f"{it['name']} ({it['item_type']}, {it['package_id']} {it['package_version']})"
        eng.vault.write_note(Note(
            type="config-item", title=title, body="\n\n".join(lines),
            id=stable_id("cfg", it["package_id"], it["package_version"], it["item_type"], it["written_into"], it["name"]),
            modules=[it["owning_module"]], status="accepted", scope="shared", source=SOURCE, generated=True,
            extra={"item_type": it["item_type"], "item_name": it["name"], "package": it["package_id"],
                   "package_version": it["package_version"], "written_into": it["written_into"],
                   "overwrite_risk": it["overwrite_risk"]}))
        n_written += 1
    return n_written


def run(args) -> int:
    s = config.load(vault_override=args.vault)
    config.require_vault(settings=s)
    root = Path(args.project_root or Path.cwd())
    project = args.project
    if not project:
        ref = project_resolver.resolve(root)
        project = ref.name if ref else root.name.lower()
    with Engine(s.vault_path) as eng:
        eng.vault.init()
        result = refresh(eng, project, root, Path(args.bin) if args.bin else None)
        if getattr(args, "entities", False):
            from . import entities
            bin_dir = Path(args.bin) if args.bin else find_bin(root)
            second = entities.run_pass(bin_dir, "") if bin_dir else {"skipped": "no bin folder"}
            if "graph" in second:
                eng.vault.write_json(f"projects/{safe_name(project)}/_explorer.json", second["graph"])
            result["entities_pass"] = {k: v for k, v in second.items() if k != "graph"}
    print(json.dumps(result, indent=1, default=str))
    return 0
