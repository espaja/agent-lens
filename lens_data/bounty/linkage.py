"""Bidirectional Code <-> Gate <-> Session evidence linkage and line-level review annotations."""

from __future__ import annotations

import copy
import json
import os
import pathlib
import re
import secrets
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .models import BountyError, utc_now_iso

_LINKAGE_CACHE_LOCK = threading.Lock()
_LINKAGE_CACHE: Dict[Tuple[str, str, str], Tuple[Any, Dict[str, Any]]] = {}
_MAX_LINKAGE_CACHE_ENTRIES = 256

_PY_TRACEBACK_FILE_RE = re.compile(r'File\s+"([^"]+)",\s+line\s+(\d+)')
_TS_ERROR_FILE_RE = re.compile(r"([A-Za-z0-9_./-]+\.(?:tsx?|jsx?|py|css|json|sh))\((\d+),(\d+)\):\s*error\s+(.*)")
_COLON_LINE_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z0-9_./-]+\.(?:tsx?|jsx?|py|css|json|sh|yml|yaml)):(\d+)(?::(\d+))?")
_WRITE_TOOL_NAMES = frozenset({"write_to_file", "write_file", "edit_file", "replace_file_content", "multi_replace_file_content", "apply_patch"})


def invalidate_linkage_cache(repo_hash: Optional[str] = None, bounty_id: Optional[str] = None) -> None:
    with _LINKAGE_CACHE_LOCK:
        if repo_hash is None and bounty_id is None:
            _LINKAGE_CACHE.clear()
            return
        for k in [k for k in _LINKAGE_CACHE if (repo_hash is None or k[1] == repo_hash) and (bounty_id is None or k[2] == bounty_id)]:
            _LINKAGE_CACHE.pop(k, None)


def _normalize_rel_path(raw_path: str, worktree_path: Optional[pathlib.Path] = None) -> Optional[str]:
    if not raw_path or not isinstance(raw_path, str):
        return None
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned or "\x00" in cleaned:
        return None
    if cleaned.startswith("file://"):
        cleaned = cleaned[7:]
    if worktree_path is not None and cleaned.startswith("/"):
        for pre in (os.path.realpath(str(worktree_path)).rstrip("/"), str(worktree_path).rstrip("/")):
            if pre and cleaned.startswith(pre + "/"):
                cleaned = cleaned[len(pre) + 1 :]
                break
    if cleaned.startswith("/"):
        for anchor in ("lens_data/", "web/src/", "tests/", "scripts/", ".harness/", "human/"):
            if (idx := cleaned.find("/" + anchor)) != -1:
                cleaned = cleaned[idx + 1 :]
                break
    cleaned = cleaned.lstrip("./")
    return None if (not cleaned or cleaned.startswith("/") or ".." in cleaned.split("/")) else cleaned


def extract_diagnostic_refs(text: str, *, worktree_path: Optional[pathlib.Path] = None, max_refs: int = 40) -> List[Dict[str, Any]]:
    if not text:
        return []
    refs: List[Dict[str, Any]] = []
    seen: set[Tuple[str, int]] = set()
    for raw_line in str(text).splitlines():
        if not (line := raw_line.strip()):
            continue
        matched = [(m.group(1), int(m.group(2))) for rx in (_PY_TRACEBACK_FILE_RE, _TS_ERROR_FILE_RE) for m in rx.finditer(line)]
        if not matched:
            matched = [(m.group(1), int(m.group(2))) for m in _COLON_LINE_RE.finditer(line)]
        for raw_p, lineno in matched:
            rel = _normalize_rel_path(raw_p, worktree_path)
            if not rel or lineno <= 0 or (rel, lineno) in seen:
                continue
            seen.add((rel, lineno))
            refs.append({"filePath": rel, "lineStart": lineno, "lineEnd": lineno, "snippet": line[:200]})
            if len(refs) >= max_refs:
                return refs
    return refs


def extract_session_file_steps(session_id: str, *, worktree_path: Optional[pathlib.Path] = None, brain_root: Optional[pathlib.Path] = None, max_steps: int = 80) -> List[Dict[str, Any]]:
    if not session_id or not isinstance(session_id, str):
        return []
    base = brain_root if brain_root is not None else (pathlib.Path.home() / ".gemini" / "antigravity" / "brain")
    tp = base / session_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not tp.is_file():
        return []
    steps_out: List[Dict[str, Any]] = []
    seen: set[Tuple[int, str]] = set()
    try:
        with tp.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(item, dict) or not isinstance(step_idx := item.get("step_index"), int) or not isinstance(tcs := item.get("tool_calls"), list):
                    continue
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    tname = str(tc.get("name") or tc.get("tool_name") or "").split(":")[-1].strip()
                    if tname not in _WRITE_TOOL_NAMES:
                        continue
                    args = tc.get("arguments") or tc.get("args") or {}
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except ValueError:
                            args = {}
                    if not isinstance(args, dict):
                        continue
                    raw_t = args.get("Path") or args.get("TargetFile") or args.get("path") or args.get("file_path") or ""
                    rel = _normalize_rel_path(str(raw_t), worktree_path)
                    if not rel or (step_idx, rel) in seen:
                        continue
                    seen.add((step_idx, rel))
                    sl, el = args.get("StartLine"), args.get("EndLine")
                    steps_out.append({
                        "stepIndex": step_idx, "filePath": rel,
                        "lineStart": int(sl) if isinstance(sl, int) and sl > 0 else None,
                        "lineEnd": int(el) if isinstance(el, int) and el > 0 else None,
                        "snippet": f"{tname} -> {rel}",
                    })
                    if len(steps_out) >= max_steps:
                        return steps_out
    except OSError:
        return steps_out
    return steps_out


def record_evidence_links(
    ledger: Any, repo_hash: str, bounty_id: str, *, run_id: int, strike: int, attempt_id: str,
    session_id: str = "", gate_stage: str = "", diagnostics: str = "", gate_stdout: str = "",
    gate_stderr: str = "", changed_files: Sequence[str] = (),
    worktree_path: Optional[pathlib.Path] = None, brain_root: Optional[pathlib.Path] = None,
) -> int:
    if run_id <= 0:
        return 0
    now = utc_now_iso()
    rows: List[Tuple[Any, ...]] = []
    sid, stg = str(session_id or ""), str(gate_stage or "")

    for ref in extract_diagnostic_refs("\n".join(p for p in (diagnostics, gate_stderr, gate_stdout) if p), worktree_path=worktree_path):
        rows.append((repo_hash, bounty_id, int(run_id), int(strike), str(attempt_id), sid, None, stg, ref["filePath"], ref["lineStart"], ref["lineEnd"], "gate_diagnostic_ref", ref["snippet"], now))

    linked_files: set[str] = set()
    for st in extract_session_file_steps(session_id, worktree_path=worktree_path, brain_root=brain_root):
        linked_files.add(st["filePath"])
        rows.append((repo_hash, bounty_id, int(run_id), int(strike), str(attempt_id), sid, st["stepIndex"], stg, st["filePath"], st["lineStart"], st["lineEnd"], "modified_by_step", st["snippet"], now))

    for rel in changed_files:
        if (norm := _normalize_rel_path(str(rel), worktree_path)) and norm not in linked_files:
            rows.append((repo_hash, bounty_id, int(run_id), int(strike), str(attempt_id), sid, None, stg, norm, None, None, "modified_by_step", f"Modified during {attempt_id}", now))

    if not rows:
        return 0
    with ledger._tx_immediate() as conn:
        conn.executemany(
            """INSERT INTO bounty_evidence_links (
                repo_hash, bounty_id, run_id, strike, attempt_id, session_id,
                step_index, gate_stage, file_path, line_start, line_end,
                relation_kind, snippet, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )
    invalidate_linkage_cache(repo_hash, bounty_id)
    return len(rows)


def _format_annotation(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "annotationId": str(row["annotation_id"]), "bountyId": str(row["bounty_id"]),
        "filePath": str(row["file_path"]), "lineNumber": int(row["line_number"]), "side": str(row["side"]),
        "hunkHeader": str(row.get("hunk_header") or ""), "codeAnchor": str(row.get("code_anchor") or ""),
        "comment": str(row["comment"]), "author": str(row.get("author") or "human"), "status": str(row["status"]),
        "createdAt": str(row["created_at"]), "updatedAt": str(row["updated_at"]),
        "injectedInStrike": row.get("injected_in_strike"), "resolvedInStrike": row.get("resolved_in_strike"),
        "resolvedRunId": row.get("resolved_run_id"),
    }


def add_review_annotation(
    ledger: Any, repo_hash: str, bounty_id: str, *, file_path: str, line_number: int,
    side: str = "new", comment: str, hunk_header: str = "", code_anchor: str = "", author: str = "human",
) -> Dict[str, Any]:
    rel = _normalize_rel_path(file_path)
    if not rel:
        raise BountyError("invalid_annotation_path", f"Invalid relative file path: {file_path!r}", status_code=400)
    if isinstance(line_number, bool) or not isinstance(line_number, int) or line_number < 1:
        raise BountyError("invalid_line_number", "lineNumber must be an integer >= 1.", status_code=400)
    clean_side = str(side or "new").strip().lower()
    if clean_side not in ("old", "new"):
        raise BountyError("invalid_side", "side must be 'old' or 'new'.", status_code=400)
    clean_comment = str(comment or "").strip()
    if not clean_comment:
        raise BountyError("empty_comment", "Annotation comment cannot be empty.", status_code=400)

    ann_id, now = f"ann-{secrets.token_hex(6)}", utc_now_iso()
    hunk_s, anchor_s, comment_s, author_s = str(hunk_header or "")[:200], str(code_anchor or "")[:240], clean_comment[:2000], str(author or "human")[:64]
    with ledger._tx_immediate() as conn:
        if conn.execute("SELECT id FROM bounties WHERE repo_hash = ? AND id = ?", (repo_hash, bounty_id)).fetchone() is None:
            raise BountyError("bounty_not_found", f"Bounty '{bounty_id}' not found.", status_code=404)
        conn.execute(
            """INSERT INTO review_annotations (
                annotation_id, repo_hash, bounty_id, file_path, line_number, side,
                hunk_header, code_anchor, comment, author, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)""",
            (ann_id, repo_hash, bounty_id, rel, int(line_number), clean_side, hunk_s, anchor_s, comment_s, author_s, now, now),
        )
    invalidate_linkage_cache(repo_hash, bounty_id)
    return _format_annotation({
        "annotation_id": ann_id, "bounty_id": bounty_id, "file_path": rel, "line_number": int(line_number),
        "side": clean_side, "hunk_header": hunk_s, "code_anchor": anchor_s, "comment": comment_s,
        "author": author_s, "status": "open", "created_at": now, "updated_at": now,
    })


def list_review_annotations(ledger: Any, repo_hash: str, bounty_id: str, *, statuses: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    with ledger._connect() as conn:
        if statuses:
            ph = ", ".join("?" for _ in statuses)
            rows = conn.execute(f"SELECT * FROM review_annotations WHERE repo_hash = ? AND bounty_id = ? AND status IN ({ph}) ORDER BY file_path ASC, line_number ASC, created_at ASC", (repo_hash, bounty_id, *statuses)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM review_annotations WHERE repo_hash = ? AND bounty_id = ? ORDER BY file_path ASC, line_number ASC, created_at ASC", (repo_hash, bounty_id)).fetchall()
    return [_format_annotation(dict(r)) for r in rows]


def dismiss_review_annotation(ledger: Any, repo_hash: str, bounty_id: str, annotation_id: str) -> Dict[str, Any]:
    with ledger._tx_immediate() as conn:
        if conn.execute("UPDATE review_annotations SET status = 'dismissed', updated_at = ? WHERE repo_hash = ? AND bounty_id = ? AND annotation_id = ?", (utc_now_iso(), repo_hash, bounty_id, annotation_id)).rowcount <= 0:
            raise BountyError("annotation_not_found", f"Annotation '{annotation_id}' not found.", status_code=404)
        row = conn.execute("SELECT * FROM review_annotations WHERE repo_hash = ? AND bounty_id = ? AND annotation_id = ?", (repo_hash, bounty_id, annotation_id)).fetchone()
    assert row is not None
    invalidate_linkage_cache(repo_hash, bounty_id)
    return _format_annotation(dict(row))


def collect_and_inject_annotations(
    ledger: Any, repo_hash: str, bounty_id: str, *, next_strike: int,
    annotation_ids: Optional[Sequence[str]] = None, worktree_path: Optional[pathlib.Path] = None,
) -> Tuple[List[Dict[str, Any]], str]:
    now = utc_now_iso()
    with ledger._tx_immediate() as conn:
        if annotation_ids:
            ph = ", ".join("?" for _ in annotation_ids)
            raw_rows = conn.execute(f"SELECT * FROM review_annotations WHERE repo_hash = ? AND bounty_id = ? AND annotation_id IN ({ph}) AND status IN ('open', 'injected') ORDER BY file_path ASC, line_number ASC, created_at ASC", (repo_hash, bounty_id, *annotation_ids)).fetchall()
        else:
            raw_rows = conn.execute("SELECT * FROM review_annotations WHERE repo_hash = ? AND bounty_id = ? AND status IN ('open', 'injected') ORDER BY file_path ASC, line_number ASC, created_at ASC", (repo_hash, bounty_id)).fetchall()
        selected = [dict(r) for r in raw_rows]
        if selected:
            ids = [str(r["annotation_id"]) for r in selected]
            ph = ", ".join("?" for _ in ids)
            conn.execute(f"UPDATE review_annotations SET status = 'injected', injected_in_strike = ?, updated_at = ? WHERE repo_hash = ? AND bounty_id = ? AND annotation_id IN ({ph})", (int(next_strike), now, repo_hash, bounty_id, *ids))
            for r in selected:
                r.update({"status": "injected", "injected_in_strike": int(next_strike), "updated_at": now})
    if not selected:
        return [], ""

    lines = ["## Targeted Line-Level Review Feedback (Must Address Every Item)", ""]
    for idx, r in enumerate(selected, start=1):
        lines.append(f"{idx}. `{r['file_path']}:{r['line_number']} ({r['side']})` [{r['annotation_id']}]")
        if r.get("code_anchor"):
            lines.append(f"   Code: `{str(r['code_anchor']).strip()}`")
        lines.append(f"   Requested Fix: {r['comment']}")
    feedback_md = "\n".join(lines).strip() + "\n"
    if worktree_path is not None and worktree_path.is_dir():
        art_dir = worktree_path / ".gate_artifacts"
        art_dir.mkdir(parents=True, exist_ok=True)
        try:
            (art_dir / "review_feedback.md").write_text(feedback_md, encoding="utf-8")
        except OSError:
            art_dir = art_dir
    invalidate_linkage_cache(repo_hash, bounty_id)
    return [_format_annotation(r) for r in selected], feedback_md


def resolve_injected_annotations(ledger: Any, repo_hash: str, bounty_id: str, *, strike: int, run_id: int, attempt_id: str = "") -> List[str]:
    now = utc_now_iso()
    with ledger._tx_immediate() as conn:
        rows = conn.execute("SELECT annotation_id, file_path, line_number, comment FROM review_annotations WHERE repo_hash = ? AND bounty_id = ? AND status = 'injected'", (repo_hash, bounty_id)).fetchall()
        if not rows:
            return []
        resolved_ids = [str(r["annotation_id"]) for r in rows]
        ph = ", ".join("?" for _ in resolved_ids)
        conn.execute(f"UPDATE review_annotations SET status = 'resolved', resolved_in_strike = ?, resolved_run_id = ?, updated_at = ? WHERE repo_hash = ? AND bounty_id = ? AND annotation_id IN ({ph})", (int(strike), int(run_id), now, repo_hash, bounty_id, *resolved_ids))
        if run_id > 0:
            conn.executemany(
                """INSERT INTO bounty_evidence_links (
                    repo_hash, bounty_id, run_id, strike, attempt_id, session_id,
                    step_index, gate_stage, file_path, line_start, line_end,
                    relation_kind, snippet, created_at
                ) VALUES (?, ?, ?, ?, ?, '', NULL, 'resolved', ?, ?, ?, 'annotation_resolved', ?, ?)""",
                [(repo_hash, bounty_id, int(run_id), int(strike), attempt_id or f"strike-{strike}", str(r["file_path"]), int(r["line_number"]), int(r["line_number"]), f"Resolved {r['annotation_id']}: {str(r['comment'])[:140]}", now) for r in rows],
            )
    invalidate_linkage_cache(repo_hash, bounty_id)
    return resolved_ids


def build_linkage_payload(ledger: Any, repo_hash: str, bounty_id: str) -> Dict[str, Any]:
    db_path_obj = getattr(ledger, "db_path", None)
    db_key = os.path.realpath(str(db_path_obj)) if db_path_obj is not None else ""
    ver_fn = getattr(ledger, "db_version_token", None)
    db_ver = ver_fn() if callable(ver_fn) else None
    cache_key = (db_key, repo_hash, bounty_id)
    if db_key and db_ver is not None:
        with _LINKAGE_CACHE_LOCK:
            if (cached := _LINKAGE_CACHE.get(cache_key)) is not None and cached[0] == db_ver:
                return copy.deepcopy(cached[1])

    with ledger._connect() as conn:
        bounty_row = conn.execute("SELECT id, session_id FROM bounties WHERE repo_hash = ? AND id = ?", (repo_hash, bounty_id)).fetchone()
        if bounty_row is None:
            raise BountyError("bounty_not_found", f"Bounty '{bounty_id}' not found.", status_code=404)
        links = [dict(r) for r in conn.execute("SELECT * FROM bounty_evidence_links WHERE repo_hash = ? AND bounty_id = ? ORDER BY link_id ASC", (repo_hash, bounty_id)).fetchall()]
        runs = [dict(r) for r in conn.execute("SELECT run_id, strike, stage, passed, session_id, step_range, created_at FROM gate_runs WHERE repo_hash = ? AND bounty_id = ? ORDER BY run_id ASC", (repo_hash, bounty_id)).fetchall()]
        annotations = [_format_annotation(dict(r)) for r in conn.execute("SELECT * FROM review_annotations WHERE repo_hash = ? AND bounty_id = ? ORDER BY file_path ASC, line_number ASC, created_at ASC", (repo_hash, bounty_id)).fetchall()]

    by_file: Dict[str, Dict[str, Any]] = {}
    by_attempt: Dict[str, Dict[str, Any]] = {}
    by_session: Dict[str, Dict[str, Any]] = {}

    def ensure_file(fp: str) -> Dict[str, Any]:
        return by_file.setdefault(fp, {"filePath": fp, "attempts": [], "gateRefs": [], "sessionSteps": [], "annotations": []})

    def ensure_attempt(att: str, strike: int = 0, sid: str = "") -> Dict[str, Any]:
        return by_attempt.setdefault(att, {"attemptId": att, "strike": strike, "sessionId": sid, "filesTouched": [], "gateRefs": [], "resolvedAnnotations": []})

    def ensure_session(sid: str) -> Dict[str, Any]:
        return by_session.setdefault(sid, {"sessionId": sid, "attempts": [], "filesTouched": [], "steps": []})

    for r in runs:
        att, sid = f"strike-{int(r['strike'])}", str(r.get("session_id") or bounty_row["session_id"] or "")
        entry = ensure_attempt(att, int(r["strike"]), sid)
        if sid and not entry["sessionId"]:
            entry["sessionId"] = sid
        if sid and att not in (se := ensure_session(sid))["attempts"]:
            se["attempts"].append(att)

    for lk in links:
        fp, att, sid, kind = str(lk.get("file_path") or ""), str(lk.get("attempt_id") or f"strike-{int(lk.get('strike') or 0)}"), str(lk.get("session_id") or ""), str(lk.get("relation_kind") or "")
        a_entry = ensure_attempt(att, int(lk.get("strike") or 0), sid)
        if not fp:
            continue
        f_entry = ensure_file(fp)
        if att not in f_entry["attempts"]:
            f_entry["attempts"].append(att)
        if kind == "gate_diagnostic_ref":
            ref_obj = {"attemptId": att, "strike": int(lk.get("strike") or 0), "gateStage": str(lk.get("gate_stage") or ""), "filePath": fp, "lineStart": lk.get("line_start"), "lineEnd": lk.get("line_end"), "snippet": str(lk.get("snippet") or "")}
            f_entry["gateRefs"].append(ref_obj)
            a_entry["gateRefs"].append(ref_obj)
        elif kind == "modified_by_step":
            if fp not in a_entry["filesTouched"]:
                a_entry["filesTouched"].append(fp)
            step_obj = {"attemptId": att, "sessionId": sid, "stepIndex": lk.get("step_index"), "filePath": fp, "lineStart": lk.get("line_start"), "lineEnd": lk.get("line_end"), "snippet": str(lk.get("snippet") or "")}
            f_entry["sessionSteps"].append(step_obj)
            if sid:
                s_entry = ensure_session(sid)
                if fp not in s_entry["filesTouched"]:
                    s_entry["filesTouched"].append(fp)
                s_entry["steps"].append(step_obj)
        elif kind == "annotation_resolved":
            a_entry["resolvedAnnotations"].append({"filePath": fp, "lineStart": lk.get("line_start"), "snippet": str(lk.get("snippet") or "")})

    for ann in annotations:
        ensure_file(ann["filePath"])["annotations"].append(ann)

    payload = {"ok": True, "bountyId": bounty_id, "byFile": by_file, "byAttempt": by_attempt, "bySession": by_session, "annotations": annotations}
    if db_key and db_ver is not None:
        with _LINKAGE_CACHE_LOCK:
            if len(_LINKAGE_CACHE) >= _MAX_LINKAGE_CACHE_ENTRIES:
                _LINKAGE_CACHE.clear()
            _LINKAGE_CACHE[cache_key] = (db_ver, copy.deepcopy(payload))
    return payload
