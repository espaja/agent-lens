"""Answers for the bound checkout. Bounded source references, file states and coverage."""
from __future__ import annotations

from collections import Counter
import os
from pathlib import Path
import re
import subprocess

from .decision_recall import checkout, clean, notes, select
from .workflow import area, scope


def _definition(path, symbol):
    if not symbol or path.suffix not in (".py", ".ts", ".tsx", ".js", ".jsx", ".swift"):
        return None
    anchor = re.compile(rb"^\s*(?:(?:export|declare|default|async|public|private|final)\s+)*"
                        rb"(?:class|def|function|struct|enum|const|let|interface)\s+" +
                        re.escape(symbol.encode("utf-8")) + rb"\b")
    try:
        if path.resolve() != path or not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
            return None
        with path.open("rb") as f:
            for number, line in enumerate(f, 1):
                if anchor.match(line):
                    return number
    except (OSError, RuntimeError):
        return None
    return None


def project_view(root: Path | None, zh: bool, query: str, *, secret_path, impact=False):
    if not root:
        return {"available": False, "reason": "unbound"}
    if len(query) > 240 or (query and not query.isprintable()):
        return {"available": False, "reason": "query"}
    try:
        root = root.resolve()
        if checkout(root) != root:
            return {"available": False, "reason": "unbound"}
        entries = notes(root, zh)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return {"available": False, "reason": "source"}
    changes = {}
    snapshot = scope(changes, cwd=root)
    unavailable = bool(snapshot.get("unavailable"))
    related = select(entries, query, changes) if query else entries
    # Show file names only for documented paths and ordinary tracked sources.
    # Count the rest without leaking arbitrary untracked or sensitive paths.
    owners = {}
    for record in entries:
        for file in record["paths"]:
            if not secret_path(root / file):
                owners.setdefault(file, []).append(record["tags"][0])
    uncovered = Counter(area(os.fsencode(p)) for p in changes if p not in owners)
    unlinked = []
    for path, status in changes.items() if impact else ():
        if path in owners or status == "untracked" or len(unlinked) >= 120:
            continue
        file = root / path
        if (file.suffix.lower() not in {".py", ".ts", ".tsx", ".css", ".js", ".md", ".swift", ".sh"}
                or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,219}", path)
                or any(part.startswith(".") for part in Path(path).parts)
                or secret_path(file) or clean(path, 220) != path):
            continue
        try:
            if file.resolve() != file:
                continue
        except (OSError, RuntimeError):
            continue
        unlinked.append({"name": path, "area": area(os.fsencode(path)), "change": status})
    result = []
    for entry in related:
        files = []
        for name in entry["paths"]:
            if name not in owners:
                continue
            present = name not in entry["missing"]
            symbol = entry["symbols"].get(name)
            line = _definition(root / name, symbol) if present else None
            files.append({
                "name": name, "present": present, "symbol": symbol, "line": line,
                "role": entry["roles"].get(name), "change": changes.get(name),
                "test": name.startswith("tests/"),
                "related": [other for other in owners[name] if other != entry["tags"][0]],
            })
        tags = entry["tags"]
        result.append({
            "id": tags[0], "label": tags[1 if zh and len(tags) > 1 else 0],
            "decision": entry["decision"], "check": entry["check"], "pitfall": entry["pitfall"],
            "source": entry["source"], "files": files,
        })
    return {
        "available": True, "name": clean(root.name, 72), "root": str(root),
        "changeCount": None if unavailable else snapshot["files"],
        "matchedCount": None if unavailable else len(changes.keys() & owners.keys()),
        "uncovered": dict(uncovered.most_common()), "unlinked": unlinked,
        "backread": root == Path(__file__).resolve().parent.parent,
        "count": len(entries), "topics": result,
    }
