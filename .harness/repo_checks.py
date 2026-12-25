"""Shared, read-only checks for local snapshots and the full delivery gate."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys


def git(*args):
    return subprocess.check_output(["git", "--literal-pathspecs", *args])


def policy(raw):
    manifest = json.loads(raw)
    paths = manifest.get("protected_paths") if isinstance(manifest, dict) else None
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p.strip() for p in paths):
        raise ValueError("Manifest protected_paths must be a non-empty list of paths")
    return [p.strip() for p in paths]


def protected_paths(base, allow_staged=False, author=False):
    """A task or noninteractive caller cannot opt out of the protection floor."""
    branch = git("rev-parse", "--abbrev-ref", "HEAD").decode().strip() if has_ref("HEAD") else ""
    automated = os.getenv("BOUNTY_FILE") or os.getenv("AGENT_LENS_NONINTERACTIVE") or branch.startswith("bounty/")
    manifest = ".harness/manifest.json"
    paths = policy(Path(manifest).read_bytes())
    raw = os.getenv("GATE_PROTECTED_PATHS", "").strip()
    if raw:
        extra = json.loads(raw) if raw.startswith("[") else raw.split(
            "\n" if "\n" in raw else ":" if ":" in raw else ","
        )
        if not isinstance(extra, list) or not all(isinstance(p, str) for p in extra):
            raise ValueError("Invalid GATE_PROTECTED_PATHS")
        paths.extend(p.strip() for p in extra if p.strip())
    if author and not automated:
        return
    exists = has_ref(base)
    if exists and git("ls-tree", "-z", base, "--", manifest):
        paths.extend(policy(git("show", base + ":" + manifest)))
    elif not exists and base != "HEAD":
        raise ValueError("Unknown protection base")
    paths = list(dict.fromkeys(paths))
    commands = [
        ["diff", "--name-only", "-z", "--"],
        ["ls-files", "--others", "--exclude-standard", "-z", "--"],
    ]
    if automated or not allow_staged:
        commands.append(["diff", "--cached", "--name-only", "-z", "--"])
        if exists:
            commands.append(["diff", "--name-only", "-z", base, "--"])
    changed = set()
    for args in commands:
        changed.update(filter(None, git(*args, *paths).split(b"\0")))
    if changed:
        print("Tampered protected paths:", file=sys.stderr)
        for name in sorted(changed):
            print("  - " + os.fsdecode(name), file=sys.stderr)
        raise SystemExit(10)


def has_ref(name):
    return subprocess.run(["git", "rev-parse", "--verify", "--quiet", name + "^{commit}"],
                          stdout=subprocess.DEVNULL).returncode == 0


bad_artifact_re = re.compile(
    r"(?:^|/)(?:__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache|\.venv|venv|env|node_modules|\.ui-loop|\.tmp|\.gate_artifacts|\.bounties|IMPOSSIBLE\.md|\.DS_Store)(?:/|$)"
    r"|\.(?:pyc|pyo|tsbuildinfo|db|db-wal|db-shm|sqlite|sqlite3)$"
    r"|^web/(?:dist|\.vite)(?:/|$)"
)
retired_re = re.compile(r"^(?:lens_data/flywheel/|prototype/|scripts/converge\.py$|manifests/|flywheel\.config\.json$)")
personal_home_re = re.compile(r"/(?:Users|home)/(?!example(?:/|$)|alice(?:/|$))[A-Za-z0-9._-]+/")
private_ipv4_re = re.compile(r"\b(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b")

private_artifact = re.compile(
    r"(^|/)(?:\.env(?:\..+)?|Backread\.html|recent-work(?:\.previous)?\.json|"
    r"Backread-(?:sources|plan)\.json)$|\.(?:jsonl(?:\.zst)?|db-shm|db-wal|sqlite3?|pem|p12)$",
    re.I,
)


def hygiene():
    root = Path.cwd().resolve()
    tracked = [os.fsdecode(p) for p in git("ls-files", "-z").split(b"\0") if p]
    if not tracked:
        raise ValueError("git ls-files returned 0 tracked files")
    errors = []
    for rel in tracked:
        path = root / rel
        if bad_artifact_re.search(rel) or private_artifact.search(rel):
            errors.append(f"Tracked cache/artifact/DB file: {rel}")
        if retired_re.search(rel):
            errors.append(f"Retired legacy path still tracked: {rel}")
        if path.is_symlink():
            if os.path.isabs(os.readlink(path)) or not path.resolve().is_relative_to(root):
                errors.append(f"External symlink: {rel}")
            continue
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            if personal_home_re.search(line):
                errors.append(f"Personal host path in {rel}:{lineno}")
            if private_ipv4_re.search(line):
                errors.append(f"Private IPv4 address in {rel}:{lineno}")
    if errors:
        print("\n".join(errors[:30]), file=sys.stderr)
        raise SystemExit(1)
    print(f"Hygiene OK ({len(tracked)} tracked files checked)")


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["hygiene"]:
            hygiene()
        elif len(sys.argv) == 5 and sys.argv[1] == "protect":
            protected_paths(sys.argv[2], sys.argv[3] == "1", sys.argv[4] == "1")
        else:
            raise ValueError("Expected hygiene or protect BASE ALLOW_STAGED AUTHOR")
    except (ValueError, OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"Repository check failed: {exc}", file=sys.stderr)
        sys.exit(2)
