#!/usr/bin/env python3
"""Build, inspect, and install portable skill bundles."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

VERSION = "0.3.0"
ROOT = Path(__file__).resolve().parents[1]
NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
_resource_spec = importlib.util.spec_from_file_location(
    "dsstack_resources", ROOT / "skills/ds-resources/scripts/preflight.py")
_resources = importlib.util.module_from_spec(_resource_spec)
_write_bytecode = sys.dont_write_bytecode
try:
    sys.dont_write_bytecode = True
    _resource_spec.loader.exec_module(_resources)
finally:
    sys.dont_write_bytecode = _write_bytecode
StackError = _resources.StackError


def _scalar(value):
    value = value.strip()
    if value.startswith('"'):
        try:
            return json.loads(value)
        except json.JSONDecodeError as exc:
            raise StackError(f"Invalid quoted metadata: {exc.msg}") from exc
    if value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''", "'")
    return value


def _read_skill(path):
    text = (path / "SKILL.md").read_text(encoding="utf-8")
    match = re.match(r"\A---\n(.*?)\n---(?:\n|\Z)", text, re.S)
    if not match:
        raise StackError(f"{path.name}: missing YAML frontmatter")
    metadata = {}
    for line in match.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, separator, value = line.partition(":")
        if not separator or key not in ("name", "description", "license"):
            raise StackError(f"{path.name}: unsupported metadata line {line!r}")
        if key in metadata:
            raise StackError(f"{path.name}: duplicate {key}")
        metadata[key] = _scalar(value)
    name, description = metadata.get("name"), metadata.get("description")
    if not isinstance(name, str) or not NAME.fullmatch(name) or len(name) > 64 or name != path.name:
        raise StackError(f"{path.name}: metadata name must match its skill folder")
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        raise StackError(f"{path.name}: provide a concise description")
    if any(marker in text for marker in ("[TODO:", "[INSERT", "[REPLACE")):
        raise StackError(f"{name}: unfinished scaffold")
    return {"name": name, "description": description, "path": str(path.resolve()), "text": text}


def _available_skills(root):
    root = Path(root).resolve()
    skills = []
    names = set()
    for directory in ("skills", "optional-skills"):
        base = root / directory
        if directory == "optional-skills" and not base.exists() and not base.is_symlink():
            continue
        if base.is_symlink() or not base.is_dir():
            raise StackError(f"Expected a skills directory: {base}")
        for path in sorted(base.iterdir()):
            if path.name.startswith("."):
                continue
            if not path.is_dir() or not path.resolve().is_relative_to(base):
                raise StackError(f"Unexpected skill path: {path}")
            skill = _read_skill(path)
            if skill["name"] in names:
                raise StackError(f"Duplicate skill name: {skill['name']}")
            names.add(skill["name"])
            skill["optional"] = directory == "optional-skills"
            skills.append(skill)
    if not skills:
        raise StackError("No skills found")
    return skills


def catalog(root, include_optional=()):
    skills = _available_skills(root)
    requested = set(include_optional)
    optional = {skill["name"] for skill in skills if skill["optional"]}
    unknown = requested - optional
    if unknown:
        raise StackError("Unknown optional skills: " + ", ".join(sorted(unknown)))
    return [skill for skill in skills if not skill["optional"] or skill["name"] in requested]


def _owned_link(path, source):
    return path.is_symlink() and path.resolve() == source.resolve()


def _stale_links(root, destination, names):
    """Links into this stack for skills it no longer ships."""
    bases = {Path(root).resolve() / name for name in ("skills", "optional-skills")}
    if not destination.is_dir():
        return []
    stale = []
    for path in sorted(destination.iterdir()):
        if path.name in names or not path.is_symlink():
            continue
        target = path.resolve()
        if target.parent in bases and target.name not in names:
            stale.append({"name": path.name, "action": "prune", "path": str(path), "source": str(target)})
    return stale


def plan_install(root, destination, include_optional=()):
    destination = Path(destination).expanduser().absolute()
    plan = []
    skills = catalog(root, include_optional)
    available = _available_skills(root)
    selected = {skill["name"] for skill in skills}
    skills += [skill for skill in available if skill["name"] not in selected
               and _owned_link(destination / skill["name"], Path(skill["path"]))]
    for skill in skills:
        source = Path(skill["path"])
        path = destination / skill["name"]
        if _owned_link(path, source):
            action = "keep"
        elif path.exists() or path.is_symlink():
            action = "conflict"
        else:
            action = "add"
        plan.append({"name": skill["name"], "action": action, "path": str(path), "source": str(source)})
    return plan + _stale_links(root, destination, {skill["name"] for skill in available})


def _reject_conflicts(plan):
    conflicts = [item["path"] for item in plan if item["action"] == "conflict"]
    if conflicts:
        raise StackError("Existing skills were preserved; resolve these conflicts first: " + ", ".join(conflicts))


def install(root, destination, include_optional=()):
    plan = plan_install(root, destination, include_optional)
    _reject_conflicts(plan)
    created = []
    try:
        for item in plan:
            if item["action"] == "add":
                path = Path(item["path"])
                path.parent.mkdir(parents=True, exist_ok=True)
                path.symlink_to(item["source"], target_is_directory=True)
                created.append(item)
    except OSError:
        for item in reversed(created):
            path = Path(item["path"])
            if _owned_link(path, Path(item["source"])):
                path.unlink()
        raise
    _remove_owned(plan, "prune")
    return plan


def _remove_owned(plan, action):
    for item in plan:
        if item["action"] == action:
            path = Path(item["path"])
            if not _owned_link(path, Path(item["source"])):
                raise StackError(f"Installation changed; preserved {path}")
            path.unlink()


def plan_uninstall(root, destination):
    plan = plan_install(root, destination)
    for item in plan:
        item["action"] = {"keep": "remove", "add": "absent", "conflict": "conflict", "prune": "remove"}[item["action"]]
    return plan


def uninstall(root, destination):
    plan = plan_uninstall(root, destination)
    _reject_conflicts(plan)
    _remove_owned(plan, "remove")
    return plan


def _scenario_errors(root, names):
    path = Path(root) / "evals/scenarios.md"
    if not path.exists():
        return []
    errors = []
    for section in re.split(r"(?m)^##[ \t]+", path.read_text(encoding="utf-8")):
        if not re.search(r"(?m)^Request:", section):
            continue
        title = section.splitlines()[0]
        declarations = re.findall(r"(?m)^Skills:[ \t]*(.*)$", section)
        if len(declarations) != 1 or not declarations[0].strip():
            errors.append(f"scenarios: {title}: provide one nonempty Skills: declaration")
            continue
        for name in re.split(r"[, \t]+", declarations[0].strip()):
            if name not in names:
                errors.append(f"scenarios: {title}: unknown skill {name}")
    return errors


def _runtime_files(path):
    """Compare instructions and supporting files without traversing links out of a skill."""
    files = {}
    for base in ("SKILL.md", "agents", "scripts", "references", "assets"):
        start = path / base
        candidates = start.rglob("*") if start.is_dir() and not start.is_symlink() else [start]
        for child in candidates:
            rel = child.relative_to(path)
            if "__pycache__" in rel.parts or child.suffix in (".pyc", ".pyo") or child.name == ".DS_Store":
                continue
            if child.is_symlink():
                files[str(rel)] = ("link", str(child.readlink()))
            elif child.is_file():
                digest = hashlib.sha256()
                with child.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(65536), b""):
                        digest.update(chunk)
                files[str(rel)] = digest.digest()
    return files


def _provider_errors(roots):
    """Scan explicit provider roots, including skills outside this bundle's ownership."""
    errors, sources, fingerprints = [], {}, {}
    for root in dict.fromkeys(Path(r).expanduser().resolve() for r in roots):
        if not root.is_dir():
            errors.append(f"Missing provider directory: {root}")
            continue
        seen = {}
        for path in sorted(root.iterdir()):
            if path.name.startswith("."):
                continue
            entry = path / "SKILL.md"
            try:
                if path.is_symlink() and not path.exists():
                    errors.append(f"Broken provider link: {path}")
                    continue
                if not entry.is_file():
                    continue
                # Third-party skills can have additional YAML fields and multiline descriptions.
                header = entry.read_text(encoding="utf-8").split("\n---", 1)[0]
                match = re.search(r"""(?m)^name:[ \t]*['"]?([\w-]+)['"]?[ \t]*(?:#.*)?$""", header)
                name = match[1] if match else path.name
                if name in seen:
                    errors.append(f"{name}: duplicate entry at {seen[name]} and {path}")
                seen[name] = path
                previous = sources.setdefault(name, path)
                if previous.resolve() == path.resolve():
                    continue
                for item in (previous, path):
                    if item not in fingerprints:
                        fingerprints[item] = _runtime_files(item)
                a, b = fingerprints[previous], fingerprints[path]
                changed = sorted(f for f in a.keys() | b.keys() if a.get(f) != b.get(f))
                if changed:
                    errors.append(f"{name}: {previous} and {path} differ in {', '.join(changed)}")
            except (OSError, UnicodeError, RuntimeError) as exc:
                errors.append(f"Cannot compare {path}: {exc}")
    return errors


def doctor(root, destination=None, scan=()):
    errors, warnings = [], []
    try:
        skills = _available_skills(root)
    except (StackError, OSError) as exc:
        return {"ok": False, "skills": 0, "errors": [str(exc)], "warnings": []}
    for skill in skills:
        path = Path(skill["path"])
        for target in re.findall(r"(?<!!)\[[^\]]*\]\(([^)]+)\)", skill["text"]):
            target = target.strip("<>").split("#", 1)[0]
            if not target or re.match(r"[a-z][a-z0-9+.-]*:", target, re.I):
                continue
            if not (path / target).exists():
                errors.append(f"{skill['name']}: missing reference {target}")
        if len(skill["text"].split()) > 600:
            warnings.append(f"{skill['name']}: long entrypoint; consider moving conditional detail to a reference")
        ui = path / "agents/openai.yaml"
        if ui.exists():
            ui_text = ui.read_text(encoding="utf-8")
            if "$" + skill["name"] not in ui_text:
                errors.append(f"{skill['name']}: UI prompt must name the skill")
    errors.extend(_scenario_errors(root, {skill["name"] for skill in skills}))
    resources = Path(root) / "skills/ds-resources"
    profile = resources / "profiles/default.json"
    if profile.is_file():
        try:
            if "compute" in _resources.load_profile(resources, profile):
                _check_compute_profile(resources, profile)
        except (StackError, OSError, ValueError) as exc:
            errors.append(str(exc))
    if destination is not None:
        for item in plan_install(root, destination):
            if item["action"] != "keep":
                errors.append(f"{item['name']}: {item['action']} at {item['path']}")
        if (Path(destination).expanduser() / "using-superpowers").exists():
            warnings.append("Superpowers bootstrap is present; review active configuration for competing workflow instructions")
    if scan:
        errors.extend(_provider_errors(([destination] if destination else []) + list(scan)))
    return {"ok": not errors, "skills": len(skills), "errors": errors, "warnings": warnings}


def _copy_inputs(root, skills):
    """Only runtime instructions, tooling, and attribution belong in a bundle."""
    inputs = ["skills", "scripts/dsstack.py", "VERSION", "LICENSE", "NOTICE"]
    inputs += [name for name in ("licenses", "upstreams.lock.json")
               if (root / name).exists()]
    inputs += [str(Path("optional-skills") / skill["name"]) for skill in skills if skill["optional"]]
    for name in inputs:
        path = root / name
        if not path.exists():
            raise StackError(f"Missing bundle input: {path}")
        paths = [path, *path.rglob("*")] if path.is_dir() else [path]
        for child in paths:
            if child.is_symlink() or not (child.is_file() or child.is_dir()):
                raise StackError(f"Bundle inputs must be regular files or directories: {child}")
    return inputs


def _check_compute_profile(resources, profile):
    broker = resources / "scripts/compute.py"
    if not broker.is_file():
        raise StackError("A compute profile requires ds-resources/scripts/compute.py")
    checked = subprocess.run([sys.executable, "-B", str(broker), "check-profile", str(profile)],
                             capture_output=True, text=True)
    if checked.returncode:
        raise StackError(f"Invalid compute profile {profile}: {checked.stderr.strip() or checked.stdout.strip()}")


def _bundle_target(name):
    path = Path(name)
    if path.parts[0] == "optional-skills":
        return Path("skills") / path.name
    return path


def _removed_skill_files(root, inputs, profile, compare):
    previous = Path(compare).expanduser().resolve() / "skills"
    if not previous.is_dir():
        raise StackError(f"Expected a bundle skills directory: {previous}")
    candidate = set()
    for name in inputs:
        target = _bundle_target(name)
        if target.parts[0] != "skills":
            continue
        source = root / name
        candidate.update(target / path.relative_to(source) for path in source.rglob("*") if path.is_file())
    if profile is not None:
        candidate.add(Path("skills/ds-resources/profiles/default.json"))
    previous_files = {path.relative_to(previous.parent) for path in previous.rglob("*") if path.is_file()}
    return sorted(path.as_posix() for path in previous_files - candidate)


def _source_provenance(root):
    revision = subprocess.run(["git", "rev-parse", "--show-toplevel", "HEAD"], cwd=root,
                              capture_output=True, text=True)
    if revision.returncode:
        return {"revision": None, "dirty": None}
    toplevel, commit = revision.stdout.splitlines()
    if Path(toplevel).resolve() != root:
        return {"revision": None, "dirty": None}
    status = subprocess.run(["git", "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"],
                            cwd=root, capture_output=True, text=True)
    if status.returncode:
        raise StackError(f"Unable to check source status: {status.stderr.strip()}")
    return {"revision": commit, "dirty": bool(status.stdout)}


def _local_policy(local, names):
    if local is None:
        return {}, None
    local = Path(local).expanduser().resolve()
    if not local.is_dir():
        raise StackError(f"No local policy directory: {local}")
    allowed = {"policy.md", "skills", "shared.json", "resource-profile.json"}
    for path in local.iterdir():
        if path.name not in allowed or path.is_symlink():
            raise StackError(f"Unexpected local policy entry: {path}")
    additions = {}
    common = (local / "policy.md").read_text(encoding="utf-8").strip() if (local / "policy.md").exists() else ""
    fragments = local / "skills"
    if fragments.exists():
        if not fragments.is_dir():
            raise StackError(f"Expected a directory: {fragments}")
        for path in fragments.iterdir():
            if path.suffix != ".md" or path.stem not in names or not path.is_file() or path.is_symlink():
                raise StackError(f"Unknown skill or invalid local addition: {path}")
            additions[path.stem] = path.read_text(encoding="utf-8").strip()
    shared = local / "shared.json"
    groups = json.loads(shared.read_text(encoding="utf-8")) if shared.exists() else []
    if not isinstance(groups, list):
        raise StackError("Expected a list of rules in shared.json")
    for rule in groups:
        if not isinstance(rule, dict) or set(rule) != {"skills", "text"}:
            raise StackError("Each shared rule needs skills and text")
        targets, text = rule["skills"], rule["text"]
        if (not isinstance(targets, list) or not targets
                or any(not isinstance(n, str) or n not in names for n in targets)
                or len(set(targets)) != len(targets) or not isinstance(text, str) or not text.strip()):
            raise StackError("Shared rules need distinct bundled skill names and nonempty text")
    for name in names:
        parts = [common, *(r["text"].strip() for r in groups if name in r["skills"]), additions.get(name, "")]
        text = "\n\n".join(part for part in parts if part)
        if text:
            additions[name] = text
    profile = _resources.load_profile(local, local / "resource-profile.json") if (local / "resource-profile.json").exists() else None
    return additions, profile


def _check_bundle_destination(root, destination):
    resolved = destination.resolve()
    if not (destination.is_relative_to(root) or resolved.is_relative_to(root)):
        return
    private = root / ".local"
    if private.is_symlink() or not destination.is_relative_to(private) or not resolved.is_relative_to(private):
        raise StackError("Within the source checkout, put private bundles under ignored .local/")
    try:
        ignored = subprocess.run(["git", "check-ignore", "--quiet", "--no-index", "--", str(destination)],
                                 cwd=root, capture_output=True)
        tracked = subprocess.run(["git", "ls-files", "-z", "--", ".local"], cwd=root, capture_output=True)
    except OSError as exc:
        raise StackError("Git must confirm .local/ is ignored and untracked before bundling inside the checkout") from exc
    if ignored.returncode != 0 or tracked.returncode != 0 or tracked.stdout:
        raise StackError("Add /.local/ to .gitignore and untrack any .local/ files before bundling there")


def bundle(root, destination, local=None, apply=False, include_optional=(), compare=None):
    """Preview or create a new frozen stack, without touching installed skills."""
    root = Path(root).resolve()
    destination = Path(destination).expanduser().absolute()
    if destination.exists() or destination.is_symlink():
        raise StackError(f"Bundle destination already exists: {destination}")
    _check_bundle_destination(root, destination)
    skills = catalog(root, include_optional)
    inputs = _copy_inputs(root, skills)
    names = {skill["name"] for skill in skills}
    additions, profile = _local_policy(local, names)
    if profile is not None and "ds-resources" not in names:
        raise StackError("Private resource profile requires ds-resources in the bundle")
    if profile is not None and "compute" in profile:
        _check_compute_profile(root / "skills/ds-resources", Path(local).expanduser() / "resource-profile.json")
    check = doctor(root)
    if not check["ok"]:
        raise StackError("; ".join(check["errors"]))
    result = {"ok": True, "destination": str(destination), "skills": len(skills),
              "customized_skills": sorted(additions), "resource_profile": profile is not None,
              "applied": apply}
    if compare is not None:
        result["removed_skill_files"] = _removed_skill_files(root, inputs, profile, compare)
    manifest = {"source": _source_provenance(root), "optional_skills": sorted(include_optional)}
    result["source"] = manifest["source"]
    if not apply:
        return result
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.mkdir(mode=0o700)  # Exclusive creation; never replace an existing bundle.
    try:
        for name in inputs:
            source, target = root / name, destination / _bundle_target(name)
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(source, target)
            else:
                shutil.copy2(source, target)
        for name, text in additions.items():
            path = destination / "skills" / name / "SKILL.md"
            with path.open("a", encoding="utf-8") as stream:
                stream.write("\n## Local policy\n\n" + text + "\n")
        if profile is not None:
            path = destination / "skills/ds-resources/profiles/default.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")
        (destination / "BUNDLE.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        check = doctor(destination)
        if not check["ok"]:
            raise StackError("; ".join(check["errors"]))
    except Exception:
        shutil.rmtree(destination)
        raise
    result["warnings"] = check["warnings"]
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--stack-root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="List available skills")
    check = sub.add_parser("doctor", help="Check metadata, references, and optional installed links")
    check.add_argument("--dest", type=Path)
    check.add_argument("--scan", type=Path, action="append", default=[], metavar="DIR",
                       help="Compare installed skill names and files across provider roots (repeatable)")
    for name in ("install", "uninstall"):
        command = sub.add_parser(name, help="Preview owned skill links; add --apply to change them")
        command.add_argument("--dest", type=Path, required=True)
        command.add_argument("--apply", action="store_true")
        if name == "install":
            command.add_argument("--include-optional", action="append", default=[], metavar="NAME",
                                 help="Include an optional skill; repeat for several")
    frozen = sub.add_parser("bundle", help="Preview a frozen stack with optional private additions")
    frozen.add_argument("--dest", type=Path, required=True)
    frozen.add_argument("--local", type=Path)
    frozen.add_argument("--compare", type=Path, metavar="OLD_BUNDLE",
                        help="Report skill files present in the old bundle that the candidate would drop")
    frozen.add_argument("--apply", action="store_true")
    frozen.add_argument("--include-optional", action="append", default=[], metavar="NAME",
                        help="Include an optional skill in this bundle; repeat for several")
    args = parser.parse_args(argv)
    try:
        root = args.stack_root.resolve()
        if args.command == "list":
            result = [{k: v for k, v in item.items() if k != "text"} for item in _available_skills(root)]
        elif args.command == "doctor":
            result = doctor(root, args.dest, args.scan)
        elif args.command == "bundle":
            result = bundle(root, args.dest, args.local, args.apply, args.include_optional, args.compare)
        elif args.command == "install":
            result = (install(root, args.dest, args.include_optional) if args.apply
                      else plan_install(root, args.dest, args.include_optional))
        elif args.command == "uninstall":
            result = uninstall(root, args.dest) if args.apply else plan_uninstall(root, args.dest)
        print(json.dumps(result, indent=2))
        if isinstance(result, dict) and not result.get("ok", True):
            return 1
        if isinstance(result, list) and any(item.get("action") == "conflict" for item in result):
            return 1
        return 0
    except (StackError, OSError, ValueError, KeyError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
