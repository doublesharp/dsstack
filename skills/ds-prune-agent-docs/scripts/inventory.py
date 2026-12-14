"""Count working-tree guidance and find likely referring files in a Git checkout."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import posixpath
import re
import subprocess
from urllib.parse import unquote


def guidance(path):
    return (path.suffix.lower() in {".md", ".mdx", ".markdown", ".mdc", ".mdown", ".mkd"}
            or path.name.lower() in {".cursorrules", ".windsurfrules", ".clinerules", ".rules"}
            or ".clinerules" in path.parts
            or any(parent.name == "rules" and parent.parent.name in {".cursor", ".windsurf", ".roo"}
                   for parent in path.parents)
            or ("skills" in path.parts and path.name == "openai.yaml"))


def references(source, line):
    # Include Markdown link targets with encoded spaces and literal paths in code.
    tokens = re.findall(r'\]\(<?([^)>\n]+)>?\)', line)
    tokens.extend(re.findall(r'[\w./%-]+', line))
    for token in tokens:
        if "." not in token and "%" not in token:
            continue
        name = unquote(token.split("#", 1)[0].split("?", 1)[0])
        if "." in name:
            yield posixpath.normpath(posixpath.join(source.parent.as_posix(), name)).lstrip("/")
            if "/" in name and not name.startswith("."):
                yield posixpath.normpath(name).lstrip("/")


def inventory(extras):
    raw = subprocess.check_output(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"])
    paths = sorted({Path(os.fsdecode(name)) for name in raw.split(b"\0") if name})
    files, sources, skipped = {}, [], []
    for path in paths:
        name = path.as_posix()
        selected = guidance(path) or name in extras
        if path.is_symlink() or any(parent.is_symlink() for parent in path.parents) or not path.is_file():
            if selected and (path.is_symlink() or path.exists()):
                skipped.append(name)
            continue
        sources.append(path)
        if selected:
            stat = path.stat()
            files[name] = {"bytes": stat.st_size, "loc": None, "incoming": [],
                           "modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()}

    missing = extras - files.keys()
    if missing:
        raise ValueError("Expected non-ignored regular files: " + ", ".join(sorted(missing)))

    for path in sources:
        source = path.as_posix()
        targets = set()
        with path.open("rb") as stream:
            if b"\x00" in stream.read(8192):
                continue
            stream.seek(0)
            count = 0
            for count, line in enumerate(stream, 1):
                if b"." not in line and b"%" not in line:
                    continue
                for target in references(path, line.decode("utf-8", errors="replace")):
                    if target in files and target != source:
                        targets.add(target)
        if source in files:
            files[source]["loc"] = count
        for target in targets:
            files[target]["incoming"].append(source)

    totals = {"files": len(files), "loc": sum(row["loc"] or 0 for row in files.values()),
              "bytes": sum(row["bytes"] for row in files.values())}
    return {"totals": totals, "files": files, "skipped": skipped}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", type=Path, help="Additional repo-relative rules or PR images")
    args = parser.parse_args()
    if subprocess.check_output(["git", "rev-parse", "--show-prefix"]).strip():
        parser.error("Run from the repository root")
    try:
        print(json.dumps(inventory({path.as_posix() for path in args.paths}), indent=2))
    except ValueError as error:
        parser.error(str(error))
