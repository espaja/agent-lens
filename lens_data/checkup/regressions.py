"""Local sampling for optional CI reviews. Commit text never enters the snapshot."""

from __future__ import annotations

import hashlib
import pathlib
import re
from typing import Any, Dict, Sequence

from ..schema import WorkspaceNode, display_path
from .scanners import _run_git_ro

_LIMIT = 200
_FIX = re.compile(
    r"^(?:fix(?:es|ed)?|bugfix|hotfix|revert|rollback|regression)\b|"
    r"修复|修正|回滚|回退|修補|修復|\b(?:fix(?:es|ed)?|prevent) (?:a |the )?(?:bug|crash|regression)\b",
    re.I,
)
_OID = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def scan_regressions(home: pathlib.Path, workspaces: Sequence[WorkspaceNode]) -> Dict[str, Any]:
    roots = sorted({pathlib.Path(w["fullPath"]).resolve() for w in workspaces
                    if w.get("fullPath") and (pathlib.Path(w["fullPath"]) / ".git").exists()})
    repos = []
    unavailable = []
    for root in roots:
        label = display_path(root, home)
        raw, error = _run_git_ro(str(root), [
            "--no-replace-objects", "log", "--no-patch", "--no-notes", "--no-show-signature",
            "--no-decorate", "--no-color", f"--max-count={_LIMIT}", "--format=%H%x09%P%x09%s", "HEAD",
        ])
        if error or not raw:
            unavailable.append(label)
            continue
        rows = [line.split(b"\t", 2) for line in raw.rstrip(b"\n").split(b"\n")]
        if any(len(row) != 3 or not _OID.fullmatch(row[0]) for row in rows):
            unavailable.append(label)
            continue
        pairs = []
        missing_parent = 0
        for commit, parents, subject in rows:
            if b" " in parents or not _FIX.search(subject.decode("utf-8", "replace")):
                continue
            if not _OID.fullmatch(parents):
                missing_parent += 1
                continue
            pairs.append({"before": parents.decode(), "after": commit.decode()})
        repos.append({
            "key": hashlib.sha256(str(root).encode()).hexdigest()[:24],
            "root": str(root), "label": label, "head": rows[0][0].decode(),
            "examined": len(rows), "missingParent": missing_parent, "pairs": pairs,
        })
    return {"limit": _LIMIT, "repos": repos, "unavailable": unavailable}
