"""Project <-> module graph from a repo's own files: PackageReference versions resolved through Directory.Build.props,
DependsOn(typeof(...)) and SheshaModuleInfo names in C#, and @shesha-io/* entries in each portal's package.json.

Read-only: nothing is written into the repo.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

SKIP_DIRS = {"node_modules", "bin", "obj", ".git", ".claude", ".vs", "worktrees", "packages", "dist", ".next", "wwwroot"}
FAMILY = ("Shesha.", "Boxfusion.")
LAYER_SUFFIXES = (".Domain.Service", ".Application", ".Domain", ".Common", ".Web.Core", ".Web.Host", ".Web", ".Core",
                  ".Framework", ".Contracts")
PROP = re.compile(r"<([A-Za-z_][\w.\-]*)>\s*([^<]*?)\s*</\1>")
PACKAGE_REF = re.compile(r"<PackageReference\b([^>]*?)(/>|>(.*?)</PackageReference>)", re.S)
PACKAGE_VERSION = re.compile(r"<PackageVersion\b([^>]*?)/?>")
ATTR = re.compile(r'(\w+)\s*=\s*"([^"]*)"')
DEPENDS = re.compile(r"\[DependsOn\((.*?)\)\s*\]\s*(?:\[[^\]]*\]\s*)*(?:public\s+|internal\s+)?(?:sealed\s+|abstract\s+)?class\s+(\w+)", re.S)
TYPEOF = re.compile(r"typeof\(\s*([\w.]+)\s*\)")
MODULE_INFO = re.compile(r'new\s+SheshaModuleInfo\(\s*"([^"]+)"')


def module_of_package(package_id: str) -> str:
    """Boxfusion.ServiceManagement.Application -> Boxfusion.ServiceManagement. One module per package family."""
    for suffix in LAYER_SUFFIXES:
        if package_id.endswith(suffix):
            stripped = package_id[: -len(suffix)]
            if "." in stripped or stripped in ("Shesha", "Boxfusion"):  # Shesha.Application -> Shesha
                return stripped
    return package_id


def in_family(name: str) -> bool:
    return name.startswith(FAMILY)


def _walk(root: Path, patterns: tuple, max_depth: int = 6):
    root = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        depth = len(Path(dirpath).relative_to(root).parts)
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")] if depth < max_depth else []
        for fn in filenames:
            if fn.endswith(patterns):
                yield Path(dirpath) / fn


def read_props(root: Path) -> dict:
    props: dict = {}
    for f in sorted(_walk(root, (".props", ".targets"), max_depth=3)):
        try:
            text = f.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
        for name, value in PROP.findall(text):
            props.setdefault(name, value.strip())
    return props


def resolve(value: str, props: dict, depth: int = 0) -> str:
    """Resolve $(Name) references, then strip exact-pin brackets: [0.46.4] -> 0.46.4."""
    if depth < 6:
        value = re.sub(r"\$\(([^)]+)\)", lambda m: resolve(props.get(m.group(1), m.group(0)), props, depth + 1), value)
    m = re.fullmatch(r"\[([^,\]]+)\]", value.strip())
    return m.group(1) if m else value.strip()


def package_references(root: Path, props: dict) -> list[dict]:
    out = []
    for f in sorted(_walk(root, (".csproj", ".props"), max_depth=5)):
        try:
            text = f.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
        rel = f.relative_to(root.resolve()).as_posix()
        for m in PACKAGE_REF.finditer(text):
            attrs = dict(ATTR.findall(m.group(1)))
            pid = attrs.get("Include") or attrs.get("Update")
            version = attrs.get("Version")
            if not version and m.group(3):
                vm = re.search(r"<Version>\s*([^<]+?)\s*</Version>", m.group(3))
                version = vm.group(1) if vm else None
            if pid and in_family(pid):
                out.append({"id": pid, "version": resolve(version, props) if version else "", "source": rel})
        for m in PACKAGE_VERSION.finditer(text):
            attrs = dict(ATTR.findall(m.group(1)))
            if attrs.get("Include") and in_family(attrs["Include"]):
                out.append({"id": attrs["Include"], "version": resolve(attrs.get("Version", ""), props), "source": rel})
    # Directory.Packages.props supplies versions for references that have none
    central = {p["id"]: p["version"] for p in out if p["source"].endswith("Directory.Packages.props")}
    seen, result = set(), []
    for p in out:
        if not p["version"]:
            p["version"] = central.get(p["id"], "")
        key = (p["id"], p["version"])
        if key not in seen and not p["source"].endswith("Directory.Packages.props"):
            seen.add(key)
            result.append(p)
    return result


def npm_packages(root: Path) -> list[dict]:
    out = []
    for f in sorted(_walk(root, ("package.json",), max_depth=3)):
        if f.name != "package.json":
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for section in ("dependencies", "devDependencies"):
            for name, version in (data.get(section) or {}).items():
                if name.startswith("@shesha-io/"):
                    out.append({"name": name, "version": str(version).lstrip("^~"),
                                "portal": f.parent.relative_to(root.resolve()).as_posix() or ".",
                                "source": f.relative_to(root.resolve()).as_posix()})
    return out


def code_modules(root: Path) -> list[dict]:
    mods = []
    for f in sorted(_walk(root, (".cs",), max_depth=6)):
        try:
            text = f.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        if "DependsOn" not in text and "SheshaModuleInfo" not in text:
            continue
        names = MODULE_INFO.findall(text)
        deps = DEPENDS.findall(text)
        if deps:
            for body, cls in deps:
                mods.append({"class": cls, "module_name": names[0] if names else "",
                             "depends_on": TYPEOF.findall(body), "file": f.relative_to(root.resolve()).as_posix()})
        elif names:
            mods.append({"class": "", "module_name": names[0], "depends_on": [],
                         "file": f.relative_to(root.resolve()).as_posix()})
    return mods


def _short(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.split(".")[-1].lower())


def build_pins(packages: list[dict], npm: list[dict]) -> tuple[list[dict], list[dict]]:
    """One pin per module: the primary package (.Application if present) gives the version. Returns (pins, unmatched npm)."""
    by_module: dict[str, list[dict]] = {}
    for p in packages:
        by_module.setdefault(module_of_package(p["id"]), []).append(p)
    pins = []
    for module in sorted(by_module):
        pkgs = by_module[module]
        primary = next((p for p in pkgs if p["id"].endswith(".Application")), pkgs[0])
        pins.append({"module": module, "package_id": primary["id"], "version": primary["version"],
                     "source": "PackageReference", "found_in": primary["source"],
                     "packages": [{"id": p["id"], "version": p["version"]} for p in pkgs]})
    unmatched = []
    for n in npm:
        short = re.sub(r"[^a-z0-9]", "", n["name"].split("/")[-1].lower())
        match = next((p for p in pins if _short(p["module"]) == short), None)
        if match:
            match.setdefault("npm", []).append({"name": n["name"], "version": n["version"], "portal": n["portal"]})
        else:
            unmatched.append(n)
    return pins, unmatched


def extract(repo_root) -> dict:
    root = Path(repo_root)
    props = read_props(root)
    packages = package_references(root, props)
    npm = npm_packages(root)
    pins, unmatched = build_pins(packages, npm)
    return {"props": {k: v for k, v in props.items() if k.endswith("Version") or k.endswith("Verison")},
            "packages": packages, "modules": pins, "npm_unmatched": unmatched, "code_modules": code_modules(root)}
