"""Replay a static Python check against Git objects. Never check out or import the target."""
from __future__ import annotations

import ast
import os
import re
import subprocess
import time
from pathlib import Path

from .scanners import _clean_git_env, _run_git_ro

_RULE = "optional-boolean-coercion"
_MAX_SOURCE = 64 * 1024 * 1024


def _presence(test):
    """Presence checks say nothing about the value type of a patch field."""
    if (not isinstance(test, ast.Compare) or len(test.ops) != 1
            or not isinstance(test.ops[0], (ast.In, ast.NotIn))
            or not isinstance(test.comparators[0], ast.Name)
            or not isinstance(test.left, ast.Constant) or not isinstance(test.left.value, str)):
        return None
    return test.comparators[0].id, test.left.value


def _cast(value):
    if (not isinstance(value, ast.Call) or not isinstance(value.func, ast.Name)
            or value.func.id != "bool" or len(value.args) != 1):
        return None
    read = value.args[0]
    if isinstance(read, ast.Subscript):
        obj, key = read.value, read.slice
    elif (isinstance(read, ast.Call) and isinstance(read.func, ast.Attribute)
          and read.func.attr == "get" and read.args):
        obj, key = read.func.value, read.args[0]
    else:
        return None
    if isinstance(obj, ast.Name) and isinstance(key, ast.Constant):
        return obj.id, key.value
    return None


def check_python(source: bytes):
    """Only flag direct assignments to an explicitly nullable bool in the present branch."""
    findings = set()
    tree = ast.parse(source)
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        optional = set()
        assignments = []
        pending = list(fn.body)
        while pending:
            node = pending.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                ann = ast.unparse(node.annotation).replace(" ", "").removeprefix("typing.")
                if ann in ("Optional[bool]", "bool|None", "None|bool"):
                    optional.add(node.target.id)
            if isinstance(node, ast.If) and (pair := _presence(node.test)):
                branch = node.body if isinstance(node.test.ops[0], ast.In) else node.orelse
                for stmt in branch:
                    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                        target = stmt.targets[0]
                    elif isinstance(stmt, ast.AnnAssign):
                        target = stmt.target
                    else:
                        continue
                    if isinstance(target, ast.Name) and _cast(stmt.value) == pair:
                        assignments.append((target.id, stmt.lineno))
            pending.extend(ast.iter_child_nodes(node))
        findings.update(line for name, line in assignments if name in optional)
    return sorted(findings)


def _git(root, *args):
    data, err = _run_git_ro(str(root), ["--no-replace-objects", *args])
    if err or data is None:
        raise ValueError("Cannot read Git history")
    return data


def _tree(root, commit, checked):
    raw = _git(root, "ls-tree", "-rlz", "--full-tree", commit)
    files = []
    sizes = {}
    for record in raw.split(b"\0"):
        if not record:
            continue
        head, name = record.split(b"\t", 1)
        mode, kind, oid, length = head.split()
        if not name.endswith(b".py") or kind != b"blob" or mode == b"120000":
            continue
        files.append((name.decode("utf-8", "replace"), oid))
        if oid not in checked:
            sizes[oid] = int(length)
    if not files or sum(sizes.values()) > _MAX_SOURCE:
        raise ValueError("No Python sources or source limit exceeded")
    if sizes:
        # Request raw blobs by object ID. Do not run filters, textconv or target code.
        proc = subprocess.run(
            ["git", "--no-optional-locks", "--no-replace-objects", "-C", str(root), "cat-file", "--batch"],
            input=b"".join(oid + b"\n" for oid in sizes), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=_clean_git_env(), timeout=8, check=True,
        )
        offset = 0
        for oid, size in sizes.items():
            header = oid + b" blob " + str(size).encode() + b"\n"
            if not proc.stdout.startswith(header, offset):
                raise ValueError("Missing or unexpected blob")
            offset += len(header)
            data = proc.stdout[offset:offset+size]
            if len(data) != size or proc.stdout[offset+size:offset+size+1] != b"\n":
                raise ValueError("Incomplete blob")
            offset += size + 1
            checked[oid] = check_python(data)
    hits = [{"file": p, "line": n} for p, oid in files for n in checked[oid]]
    return {"commit": commit, "files": len(files), "findings": hits}


def run_guard(repo, fix=None, expect_head=None):
    started = time.monotonic()
    root = Path(repo or os.getcwd()).resolve()
    if fix is not None and not re.fullmatch("[a-fA-F0-9]{7,64}", fix):
        raise ValueError("Supply a hexadecimal fix commit")
    head = _git(root, "rev-parse", "--verify", "HEAD^{commit}").strip().decode("ascii")
    if expect_head is not None and expect_head != head:
        raise ValueError("HEAD changed since Checkup")
    targets = {}
    if fix:
        revisions = _git(root, "rev-list", "-1", "--parents", fix, "--").decode("ascii").split()
        if len(revisions) != 2:
            raise ValueError("A fix with one available parent is required")
        _git(root, "merge-base", "--is-ancestor", revisions[0], head)
        targets.update(before=revisions[1], after=revisions[0])
    targets["head"] = head
    checked = {}
    states = {key: _tree(root, rev, checked) for key, rev in targets.items()}
    if _git(root, "rev-parse", "--verify", "HEAD^{commit}").strip().decode("ascii") != head:
        raise ValueError("HEAD changed during the check")
    elapsed = round(time.monotonic()-started, 3)
    passed = not states["head"]["findings"] and elapsed <= 15
    if fix:
        passed = passed and bool(states["before"]["findings"]) and not states["after"]["findings"]
    return {"ok": passed, "rule": _RULE, "states": states, "seconds": elapsed, "budgetSeconds": 15}


def guard_main(args):
    import json
    try:
        data = run_guard(args.repo, args.fix, args.expect_head)
    except (ValueError, SyntaxError, OSError, RecursionError, subprocess.SubprocessError) as exc:
        # Never treat a parser, Git, resource or environment failure as an interception.
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        data = {"ok": False, "error": "unverified", "reason": reason}
    if args.as_json:
        print(json.dumps(data, ensure_ascii=False))
    elif "error" in data:
        print("Unverified. Check the commit, its parent and the Python sources.", data["reason"])
    else:
        print(data["rule"], "· tracked Python files in committed trees only")
        for label, row in data["states"].items():
            print(label, row["commit"][:12], "·", row["files"], "files ·", len(row["findings"]), "findings")
            for hit in row["findings"][:8]:
                print(" ", ascii(hit["file"]), hit["line"], "· validate a nullable flag before assigning it")
        print(data["seconds"], "s / 15 s ·", "matched" if data["ok"] else "not accepted")
        if args.fix:
            print("Confirm that the diagnostic describes the original defect before counting it.")
    return 0 if data["ok"] else (2 if "error" in data else 1)
