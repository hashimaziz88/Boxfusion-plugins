"""`shmem source refresh`: read a repo's C# once and record its API, permission, migration, validator and setting facts
in the vault as projects/<project>/_<name>.json.

Read-only on the repo: files are only read, and .git is read for the commit id. Repo paths are never stored; only the
project name, relative file paths and the commit id are. Every file is written through `Vault.write_json`, which
redacts strings and skips unchanged text. An extractor that fails leaves its previous file untouched.

The project name is matched to the one the vault already uses (case-insensitive); an unknown name is refused unless
--new. A run that would replace recorded facts with empty lists, or with facts from assemblies the project never had
(a test folder, a sibling repo), writes nothing unless --force.

Runs only in the foreground when a person asks for it; no hook calls it.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .. import config, project_resolver
from ..api import Engine
from ..vault import safe_name
from . import csharp
from . import migrations as migrations_x
from . import modules as modules_mod
from . import permissions as permissions_x
from . import services as services_x
from . import setting_defs as setting_defs_x
from . import validators as validators_x

SOURCE = "extractor:source"
EXTRACTORS = {"services": services_x, "permissions": permissions_x, "migrations": migrations_x,
              "validators": validators_x, "setting_defs": setting_defs_x}
PHASES = {"PreInitialize": 0, "Initialize": 1, "PostInitialize": 2}
ABP_DEFAULT_MODULE = "app"  # CreateControllersForAppServices(assembly, moduleName = "app", useConventionalHttpVerbs = true)


@dataclass
class Context:
    """What every extractor may read. Built once per refresh."""
    files: list                      # code files (no Migrations folder), csharp.SourceFile
    migration_files: list            # files under a Migrations folder
    assemblies: dict                 # assembly name -> {table_prefix, route_module, conventional_verbs, registrations}
    entities: dict                   # class name -> _entities.json row
    consts: csharp.ConstTable
    classes: dict = field(default_factory=dict)  # simple class name -> [(SourceFile, TypeDecl)]

    def find_class(self, name: str, near_namespace: str = ""):
        """The (file, decl) for a class or interface by simple name, preferring the closest namespace."""
        cands = self.classes.get(name) or []
        if not cands:
            return None
        return max(cands, key=lambda fd: (_common_prefix(fd[1].namespace, near_namespace), -len(fd[0].rel)))


def _common_prefix(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a.split("."), b.split(".")):
        if x != y:
            break
        n += 1
    return n


def source_root(repo_root: Path) -> Path:
    for cand in (repo_root / "backend" / "src", repo_root / "backend"):
        if cand.is_dir():
            return cand
    return repo_root


def _assembly_folders(root: Path) -> dict:
    """relative folder -> assembly name, from the .csproj files under root."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in modules_mod.SKIP_DIRS and not d.startswith(".")]
        for fn in filenames:
            if fn.endswith(".csproj"):
                rel = Path(dirpath).relative_to(root).as_posix()
                out[rel if rel != "." else ""] = fn[:-len(".csproj")]
    return out


def _assembly_of(rel: str, folders: dict) -> str:
    """The nearest .csproj above the file; with none, a dotted top folder name (e.g. PCX.AccountsReceivable.Domain)."""
    parts = rel.split("/")[:-1]
    top = parts[0] if parts else ""
    while parts:
        hit = folders.get("/".join(parts))
        if hit:
            return hit
        parts.pop()
    return folders.get("", "") or (top if "." in top else "")


def read_files(root: Path) -> tuple[list, list]:
    folders = _assembly_folders(root)
    code, migs = [], []
    for rel, text, masked in csharp.iter_cs(root):
        f = csharp.SourceFile(rel=rel, text=text, masked=masked, assembly=_assembly_of(rel, folders))
        (migs if "Migrations" in rel.split("/")[:-1] else code).append(f)
    return code, migs


_REGISTER = re.compile(r"\bCreateControllersForAppServices\s*\(")
_TYPEOF = re.compile(r"typeof\(\s*([\w.]+?)\s*\)\s*\.\s*(?:Assembly|GetAssembly\s*\(\s*\))")
_PREFIX = re.compile(r"\bTablePrefix\s*\(")


def _phase(f, i: int) -> str:
    t = f.type_at(i)
    if t is None:
        return ""
    for m in f.members(t):
        if m.body_span and m.body_span[0] <= i <= m.body_span[1]:
            return m.name
    return ""


def build_assemblies(files: list, classes: dict, consts: csharp.ConstTable | None = None) -> dict:
    """Per assembly: its TablePrefix and the live CreateControllersForAppServices registration that sets its routes.
    Registrations are read from masked text, so a commented-out call never counts. Only registrations whose
    assembly resolves to a class in this repo count (a framework assembly is not this repo's API)."""
    out: dict = {}
    for f in files:
        if not f.assembly:
            continue
        a = out.setdefault(f.assembly, {"assembly": f.assembly, "table_prefix": "", "route_module": "",
                                        "conventional_verbs": None, "registrations": []})
        for m in _PREFIX.finditer(f.masked):
            close = csharp.match_close(f.masked, m.end() - 1, "(", ")")
            val = csharp.literal_at(f.text, f.masked, (m.end(), close))
            if val is not None:
                a["table_prefix"] = val
    for f in files:
        for m in _REGISTER.finditer(f.masked):
            p_open = m.end() - 1
            p_close = csharp.match_close(f.masked, p_open, "(", ")")
            args = [csharp.parse_arg(f.text, f.masked, s, e) for s, e in csharp.split_top(f.masked, p_open + 1, p_close)]
            positional = [x for x in args if "name" not in x]
            named = {x["name"]: x["value"] for x in args if "name" in x}
            if not positional:
                continue
            first = positional[0].get("expr", "")
            tm = _TYPEOF.search(first)
            target = ""
            if tm:
                hit = classes.get(tm.group(1).split(".")[-1])
                target = hit[0][0].assembly if hit else ""
            elif "GetExecutingAssembly" in first:
                target = f.assembly
            if not target:
                continue  # a framework assembly: not this repo's API
            module = named.get("moduleName") or (positional[1] if len(positional) > 1 else None)
            verbs = named.get("useConventionalHttpVerbs") or (positional[2] if len(positional) > 2 else None)
            owner = f.type_at(m.start())
            scope = owner.name if owner is not None else ""
            module_name = None
            if module is not None:
                module_name = module["literal"] if "literal" in module else (
                    consts.resolve(module.get("expr", ""), scope) if consts is not None else None)
            verbs_val = None
            if verbs is not None:
                verbs_val = {"true": True, "false": False}.get(str(verbs.get("expr", verbs.get("literal", ""))).lower())
            out.setdefault(target, {"assembly": target, "table_prefix": "", "route_module": "",
                                    "conventional_verbs": None, "registrations": []})["registrations"].append({
                "file": f.rel, "line": f.masked.count("\n", 0, m.start()) + 1, "phase": _phase(f, m.start()),
                "module_name": module_name, "conventional_verbs": verbs_val,
                # supplied but not readable (a variable, an unresolved constant): no default may stand in for it
                "unresolved_args": [k for k, arg, val in (("moduleName", module, module_name),
                                                          ("useConventionalHttpVerbs", verbs, verbs_val))
                                    if arg is not None and val is None]})
    for a in out.values():
        _pick_registration(a)
    return out


def _pick_registration(a: dict) -> None:
    """ABP routes an assembly's services by the FIRST registration of that assembly (all PreInitialize calls run
    before any PostInitialize call; within one method, in line order). A registration without moduleName or
    useConventionalHttpVerbs gets ABP's defaults, "app" and true; one that passes a value this scan cannot read leaves
    the route unresolved. Two first-phase registrations in different files run in module dependency order, which is
    not read here: they count only when they agree."""
    regs = sorted(a["registrations"], key=lambda r: (PHASES.get(r["phase"], 3), r["file"], r["line"]))
    if not regs:
        return
    phase = PHASES.get(regs[0]["phase"], 3)
    first_phase = [r for r in regs if PHASES.get(r["phase"], 3) == phase]
    several_modules = len({r["file"] for r in first_phase}) > 1
    if first_phase[0].get("unresolved_args") or (several_modules and any(r.get("unresolved_args") for r in first_phase)):
        return
    effective = lambda r: (r["module_name"] or ABP_DEFAULT_MODULE,  # noqa: E731
                           True if r["conventional_verbs"] is None else r["conventional_verbs"])
    if several_modules and len({effective(r) for r in first_phase}) > 1:
        return
    a["route_module"], a["conventional_verbs"] = effective(first_phase[0])
    a["route_module_source"] = "registration" if first_phase[0]["module_name"] else "abp-default"


def build_context(code: list, migs: list, entities: dict) -> Context:
    classes: dict = {}
    for f in code + migs:
        for t in f.types:
            classes.setdefault(t.name, []).append((f, t))
    consts = csharp.ConstTable(code + migs)
    return Context(files=code, migration_files=migs, assemblies=build_assemblies(code, classes, consts),
                   entities=entities, consts=consts, classes=classes)


def head_commit(repo_root: Path) -> str:
    """The commit id HEAD points at, read from .git without running git. '' when unknown."""
    git = repo_root / ".git"
    gitdir = git if git.is_dir() else (project_resolver._gitdir_from_file(git) if git.is_file() else None)
    if gitdir is None:
        return ""
    common = project_resolver._common_dir(gitdir)
    try:
        head = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not head.startswith("ref:"):
        return head if re.fullmatch(r"[0-9a-f]{40,64}", head) else ""
    ref = head[4:].strip()
    for base in (gitdir, common):
        try:
            val = (base / ref).read_text(encoding="utf-8").strip()
            if re.fullmatch(r"[0-9a-f]{40,64}", val):
                return val
        except OSError:
            pass
    try:
        for line in (common / "packed-refs").read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1] == ref:
                return parts[0]
    except OSError:
        pass
    return ""


def _read(path: Path) -> dict:
    """A vault data file as a dict; missing, invalid or not a JSON object gives {}."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _entity_namespaces(ctx: Context) -> dict:
    """class name -> namespace of the entity class in the repo. A class whose file name matches the dictionary's
    `file` wins over a same-named class elsewhere (a DTO, a test double)."""
    out = {}
    code = {id(f) for f in ctx.files}
    for name, row in ctx.entities.items():
        cands = [(f, t) for f, t in ctx.classes.get(name, []) if t.kind in ("class", "record") and id(f) in code]
        if not cands:
            continue
        want = (row.get("file") or "").replace("\\", "/").split("/")[-1].lower()
        module = row.get("module") or row.get("namespace") or ""

        def rank(ft):
            f, t = ft
            base = f.rel.split("/")[-1].lower()
            return (bool(want) and base == want, bool(module) and t.namespace.startswith(module),
                    "Domain" in f.assembly, "dto" not in f.rel.lower(), -len(f.rel))
        f, t = max(cands, key=rank)
        out[name] = ".".join(p for p in (t.namespace, t.parent) if p)
    return out


def known_projects(eng: Engine) -> tuple[set, set]:
    """(names the vault already uses for projects, project folder names). Names come from note frontmatter (through the
    index, when it is built) and from the project data files that are not source facts (_entities.json, _modules.json),
    so a name an earlier refresh stored wrongly in _services.json can never become canonical."""
    base = eng.vault.root / "projects"
    folders = {p.name for p in base.glob("*") if p.is_dir()} if base.is_dir() else set()
    names: set = set()
    for folder in folders:
        for fn in ("_entities.json", "_modules.json"):
            v = _read(base / folder / fn).get("project")
            if isinstance(v, str) and v.strip():
                names.add(v)
    try:
        if eng.index.ready():
            names |= {r[0] for r in eng.index.conn.execute("SELECT DISTINCT project FROM notes WHERE project != ''")}
    except Exception:  # noqa: BLE001 - an unreadable index only means fewer candidates; the folders still count
        pass
    return names, folders


def resolve_project(eng: Engine, name: str, new: bool = False) -> tuple[str, str]:
    """(canonical project name, '') or ('', reason). Matches the name the vault already uses, ignoring case, so
    `--project Acme` writes the same key as the notes and _entities.json of project 'acme' on every OS. A name no
    project uses is refused unless `new` is set; a new name is stored as its safe single-segment form."""
    names, folders = known_projects(eng)
    want = safe_name(name).lower()

    def matches(pool):
        return sorted({k for k in pool if k.lower() == name.lower() or safe_name(k).lower() == want})

    for pool in (names, folders):
        hits = matches(pool)
        if name in hits:
            return name, ""
        if len(hits) == 1:
            return hits[0], ""
        if len(hits) > 1:
            return "", f"project {name!r} matches several projects ({', '.join(hits)}); pass the exact name"
    if new:
        return safe_name(name), ""
    close = difflib.get_close_matches(name.lower(), sorted({k.lower(): k for k in names | folders}), n=3, cutoff=0.6)
    hint = f" Did you mean {', '.join(close)}?" if close else ""
    return "", (f"no project named {name!r} in the vault.{hint} Pass --project with an existing project, or --new "
                f"to start a new one.")


def _rows_in(data: dict) -> int:
    """Fact rows in one extractor's output. The services file's assembly table is context, not a fact row."""
    return sum(len(v) for k, v in data.items() if isinstance(v, list) and k != "assemblies")


def _assemblies_in(data) -> set:
    """Assembly names recorded in an existing source file: its assembly table and every row's `assembly` field."""
    out: set = set()
    if not isinstance(data, dict):
        return out
    for v in data.values():
        for row in v if isinstance(v, list) else []:
            a = row.get("assembly") if isinstance(row, dict) else None
            if isinstance(a, str) and a:
                out.add(a)
    return out


def guard(old: dict, new: dict, assemblies_now: set) -> list:
    """Reasons to refuse writing `new` over `old` (both: extractor name -> file data). A wrong --project-root that
    holds only a test project or a sibling repo still has .cs files, so 'no .cs files' alone is not enough:
    - the assemblies read now share none with the ones the existing files recorded, or
    - an extractor that had rows now finds none."""
    reasons = []
    before = set().union(*(_assemblies_in(d) for d in old.values())) if old else set()
    if before and assemblies_now and before.isdisjoint(assemblies_now):
        reasons.append(f"the assemblies under this root ({', '.join(sorted(assemblies_now)[:5])}) share none with the "
                       f"ones already recorded ({', '.join(sorted(before)[:5])})")
    for name, data in new.items():
        was = _rows_in(old.get(name) or {}) if isinstance(old.get(name), dict) else 0
        if was and not _rows_in(data):
            reasons.append(f"{name}: {was} rows recorded before, 0 found now")
    return reasons


def refresh(eng: Engine, project: str, repo_root: Path, only: list | None = None, dry_run: bool = False,
            force: bool = False, new: bool = False) -> dict:
    """Read the repo, then check, then write. Nothing is written when the project name matches no project (unless
    `new`), or when the result would replace recorded facts with empty lists or with another repo's facts (unless
    `force`). A refused run reports why under 'refused' and leaves every file and the index as they were."""
    repo_root = Path(repo_root)
    canonical, why = resolve_project(eng, project, new=new)
    if not canonical:
        return {"project": project, "refused": [why], "unknown_project": True}
    project = canonical
    pdir = f"projects/{safe_name(project)}"
    ent_path = eng.vault.root / pdir / "_entities.json"
    ent_data = _read(ent_path)
    ent_rows = ent_data.get("entities") if isinstance(ent_data.get("entities"), list) else []
    entities = {e["class_name"]: e for e in ent_rows
                if isinstance(e, dict) and isinstance(e.get("class_name"), str) and e["class_name"]}
    code, migs = read_files(source_root(repo_root))
    if not code and not migs:  # a mistyped --project-root must never overwrite good files with empty lists
        return {"project": project, "files": 0, "migration_files": 0,
                "skipped": "no .cs files found under the project root; nothing was written"}
    ctx = build_context(code, migs, entities)
    commit = head_commit(repo_root)
    report: dict = {"project": project, "files": len(code), "migration_files": len(migs), "repo_commit": commit,
                    "assemblies": {k: {"table_prefix": v["table_prefix"], "route_module": v["route_module"]}
                                   for k, v in sorted(ctx.assemblies.items()) if v["table_prefix"] or v["registrations"]}}
    fresh: dict = {}
    for name, mod in EXTRACTORS.items():
        if only and name not in only:
            continue
        try:
            fresh[name] = mod.extract(ctx)
        except Exception as exc:  # noqa: BLE001 - one extractor failing must not lose the others' data
            report[name] = {"skipped": f"{type(exc).__name__}: {exc}"[:300]}
            continue
        report[name] = {k: len(v) for k, v in fresh[name].items() if isinstance(v, list)}
    old = {name: _read(eng.vault.root / pdir / f"_{name}.json") for name in EXTRACTORS}
    reasons = guard(old, fresh, {f.assembly for f in code + migs if f.assembly})
    if reasons and not force:
        report["refused"] = reasons + ["nothing was written; check --project-root, or pass --force to replace the "
                                       "recorded facts anyway"]
        return report
    if dry_run:
        return report
    changed = False
    for name, data in fresh.items():
        target = eng.vault.root / pdir / f"_{name}.json"
        before = target.read_text(encoding="utf-8") if target.exists() else None
        eng.vault.write_json(f"{pdir}/_{name}.json", {"project": project, "source": SOURCE, "repo_commit": commit, **data})
        changed = changed or target.read_text(encoding="utf-8") != before
    if entities:
        namespaces = _entity_namespaces(ctx)
        rows = [({**e, "full_namespace": namespaces[e["class_name"]]}
                 if isinstance(e, dict) and namespaces.get(e.get("class_name")) else e)
                for e in ent_rows]
        if rows != ent_rows:
            eng.vault.write_json(f"{pdir}/_entities.json", {**ent_data, "entities": rows})
            changed = True
        report["entities_with_namespace"] = len(namespaces)
    if changed:
        report["index"] = eng.index.rebuild()
    return report


def run(args) -> int:
    s = config.load(vault_override=args.vault)
    config.require_vault(settings=s)
    root = Path(args.project_root or Path.cwd())
    if not root.is_dir():
        print(f"Not a folder: {root}", file=sys.stderr)
        return 2
    project = args.project
    if not project:
        ref = project_resolver.resolve(root)
        project = ref.name if ref else root.name.lower()
    only = [x.strip() for x in (args.only or "").split(",") if x.strip()] or None
    unknown = [x for x in only or [] if x not in EXTRACTORS]
    if unknown:
        print(f"Unknown extractor(s): {', '.join(unknown)}. Choose from {', '.join(EXTRACTORS)}.", file=sys.stderr)
        return 2
    with Engine(s.vault_path) as eng:
        eng.vault.init()
        result = refresh(eng, project, root, only=only, dry_run=args.dry_run, force=getattr(args, "force", False),
                         new=getattr(args, "new", False))
    print(json.dumps(result, indent=1, default=str))
    if result.get("refused"):
        print("Refused: " + "; ".join(result["refused"]), file=sys.stderr)
        return 2 if result.get("unknown_project") else 1
    return 0
