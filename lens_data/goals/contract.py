"""Goal Contract authority, safe file binding, and bounded Markdown parsing.

Authority (matter ownership, allowed repos, mode, budget, status) lives exclusively
in `goals.db` (`goal_bindings`). Markdown expresses human execution intent only and
never grants local execution permissions or modifies reviewed Matter records.
"""

from __future__ import annotations

import errno
import fnmatch
import hashlib
import json
import math
import os
import pathlib
import re
import secrets
import sqlite3
import stat
from contextlib import closing
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from ..config_scanner import scan_workspaces
from ..errors import LensApiError
from ..matter_ledger.discovery import parse_repos_json
from ..matter_ledger.policy import load_policy_overlay, resolve_xdg_paths
from ..matter_ledger.store import LedgerError, SqliteLedgerStore
from ..runtime_paths import cached_resolve_repo_root, resolve_repo_root
from ..schema import scrub_sensitive_text
from .adapters import (
    VALID_GOAL_AGENTS,
    VALID_GOAL_TIERS,
    build_adapters_for_goal,
    get_goal_prefs,
    save_goal_prefs,
)
from .db import compute_ledger_id, open_goals_db, open_goals_db_ro, utc_now_iso

MAX_GOAL_MD_BYTES = 256 * 1024
VALID_BINDING_MODES = ("managed", "bound_readonly")
VALID_BINDING_STATUSES = ("active", "paused", "closed")
_SAFE_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_FRONTMATTER_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$")
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?(.*)$")
_SESSION_REF_RE = re.compile(r"session://([A-Za-z0-9_.:@-]+)")
_SECRET_NAME_PATTERNS = (
    ".env", ".env.*", ".netrc", ".npmrc", ".pypirc", "id_rsa", "id_rsa.*",
    "id_ed25519", "id_ed25519.*", "*.pem", "*.key", "*.p12", "*.pfx",
    "*secret*", "*credential*", "oauth_creds.json", "token.json", "auth.json",
)
_BLOCKED_DIR_PARTS = frozenset({".ssh", ".aws", ".gnupg", ".kube", ".git"})


def _effective_env(
    home_dir: Optional[Union[str, os.PathLike[str]]] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    env = dict(os.environ if environ is None else environ)
    if home_dir is not None:
        h_str = os.fspath(home_dir).strip()
        if h_str:
            env["HOME"] = h_str
    return env


def _is_within_root(target_real: str, root_real: str) -> bool:
    if not target_real or not root_real:
        return False
    norm = root_real.rstrip(os.sep)
    return target_real == norm or target_real.startswith(norm + os.sep)


def _is_secret_or_blocked_path(path_obj: pathlib.Path) -> bool:
    if any(part.lower() in _BLOCKED_DIR_PARTS for part in path_obj.parts):
        return True
    low = path_obj.name.lower()
    return any(fnmatch.fnmatch(low, pat) for pat in _SECRET_NAME_PATTERNS)


def _safe_code_segment(matter_code: str) -> str:
    cleaned = str(matter_code or "").strip()
    if not cleaned or ".." in cleaned or "/" in cleaned or "\\" in cleaned or "\x00" in cleaned:
        raise LensApiError("invalid_matter_code", f"Invalid matter code: {matter_code!r}", status_code=400)
    if not _SAFE_CODE_RE.fullmatch(cleaned):
        raise LensApiError("invalid_matter_code", f"Invalid matter code: {matter_code!r}", status_code=400)
    return cleaned


def _validate_soft_budget(raw: Any) -> Optional[float]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise LensApiError("invalid_budget", "softBudgetUsd must be a positive number or null.", status_code=400)
    val = float(raw)
    if not math.isfinite(val) or val < 0.0 or val > 100_000.0:
        raise LensApiError("invalid_budget", "softBudgetUsd must be between 0 and 100000.", status_code=400)
    return round(val, 4)


def load_matter_readonly(
    code_or_id: str,
    *,
    home_dir: Optional[Union[str, os.PathLike[str]]] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Read-only lookup of a Matter from the XDG Matter Ledger (never creates or writes)."""
    env = _effective_env(home_dir, environ)
    policy = load_policy_overlay(environ=env)
    xdg = resolve_xdg_paths(env, db_path_override=policy.custom_db_path)
    if not os.path.isfile(xdg.db_path):
        raise LensApiError("matter_not_found", f"Matter ledger not found for '{code_or_id}'.", status_code=404)
    store = SqliteLedgerStore(xdg.db_path, auto_init=False)
    try:
        profs = store.query_profile(str(code_or_id or "").strip())
    except LedgerError as exc:
        st = 404 if exc.code == "ERR_MATTER_NOT_FOUND" else 400
        raise LensApiError(exc.code.lower(), exc.message, status_code=st) from exc
    if not profs:
        raise LensApiError("matter_not_found", f"Matter not found: {code_or_id}", status_code=404)
    prof = profs[0]
    traces = store.list_traces(matter_id=prof.id, limit=None)
    dead_ends: List[str] = []
    linked_session_ids: List[str] = []
    for tr in traces:
        if tr.kind == "dead_end" and tr.summary:
            dead_ends.append(scrub_sensitive_text(str(tr.summary)).strip())
        if tr.raw_ref:
            for match in _SESSION_REF_RE.findall(str(tr.raw_ref)):
                if match not in linked_session_ids:
                    linked_session_ids.append(match)
    if prof.resume_point:
        for match in _SESSION_REF_RE.findall(str(prof.resume_point)):
            if match not in linked_session_ids:
                linked_session_ids.append(match)

    repos = parse_repos_json(prof.repos_json, scope_hint=prof.scope_hint)
    return {
        "ledgerId": compute_ledger_id(xdg.db_path),
        "dbPath": xdg.db_path,
        "dataDir": xdg.data_dir,
        "matterId": prof.id,
        "matterCode": prof.code,
        "displayTitle": prof.display_title,
        "currentBrief": prof.current_brief or "",
        "nextAction": prof.next_action or "",
        "doneWhen": prof.done_when or "",
        "resumePoint": prof.resume_point or "",
        "statusGate": prof.status_gate,
        "outcome": prof.outcome,
        "visibility": prof.visibility,
        "scopeHint": prof.scope_hint or "",
        "repos": repos,
        "deadEnds": dead_ends[-5:],
        "linkedSessionIds": linked_session_ids,
        "createdAt": int(prof.created_at),
        "updatedAt": int(prof.updated_at),
    }


def resolve_managed_goal_path(
    matter_code: str,
    *,
    home_dir: Optional[Union[str, os.PathLike[str]]] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> pathlib.Path:
    """Compute default managed Goal Markdown path without creating any directories or files."""
    safe_code = _safe_code_segment(matter_code)
    env = _effective_env(home_dir, environ)
    xdg = resolve_xdg_paths(env)
    return pathlib.Path(xdg.data_dir) / "goals" / f"{safe_code}.md"


def render_initial_goal_markdown(matter: Mapping[str, Any]) -> str:
    """Prefill a minimal managed Goal Markdown file once from read-only Matter metadata."""
    title = str(matter.get("displayTitle") or matter.get("matterCode") or "Goal").strip()
    brief = str(matter.get("currentBrief") or matter.get("nextAction") or title).strip()
    done_when = str(matter.get("doneWhen") or "").strip()
    done_lines = (
        [f"- {ln.lstrip('-* ').strip()}" for ln in done_when.splitlines() if ln.strip()]
        if done_when
        else ["- Define clear, observable completion evidence for this matter."]
    )
    parts = [
        f"# {title}",
        "",
        "## Goal",
        brief,
        "",
        "## Done When",
        *done_lines,
        "",
        "## Guardrails",
        "- Keep edits strictly scoped to this matter.",
        "- Do not modify reviewed Matter records or protected paths without explicit approval.",
        "",
    ]
    return "\n".join(parts)


def parse_goal_markdown(
    content: str,
    *,
    expected_matter_code: Optional[str] = None,
) -> Dict[str, Any]:
    """Bounded, safe parser for Goal Markdown + optional flat frontmatter.

    Rejects oversized payloads, NUL bytes, duplicate frontmatter keys, illegal
    frontmatter budgets, and conflicting frontmatter matter_code declarations.
    Frontmatter never grants permissions; suggestedVerifyCmd is purely descriptive.
    """
    if not isinstance(content, str):
        raise LensApiError("invalid_goal_content", "Goal Markdown content must be a string.", status_code=400)
    raw_bytes = content.encode("utf-8")
    if len(raw_bytes) > MAX_GOAL_MD_BYTES:
        raise LensApiError(
            "goal_markdown_too_large",
            f"Goal Markdown exceeds {MAX_GOAL_MD_BYTES} bytes limit.",
            status_code=400,
        )
    if "\x00" in content:
        raise LensApiError("invalid_goal_content", "Goal Markdown must not contain NUL bytes.", status_code=400)

    lines = content.splitlines()
    body_start = 0
    fm_data: Dict[str, str] = {}
    if lines and lines[0].strip() == "---":
        end_idx = None
        for idx in range(1, min(len(lines), 120)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is None:
            raise LensApiError("invalid_frontmatter", "Unclosed YAML frontmatter block.", status_code=400)
        for ln in lines[1:end_idx]:
            stripped = ln.strip()
            if not stripped or stripped.startswith("#"):
                continue
            m = _FRONTMATTER_KEY_RE.match(stripped)
            if not m:
                raise LensApiError(
                    "invalid_frontmatter",
                    f"Unsupported frontmatter syntax: {stripped[:60]!r}",
                    status_code=400,
                )
            k = m.group(1).strip().lower()
            v = m.group(2).strip().strip("'\"")
            if k in fm_data:
                raise LensApiError(
                    "duplicate_frontmatter_key",
                    f"Duplicate frontmatter key: {k!r}",
                    status_code=400,
                )
            fm_data[k] = v
        body_start = end_idx + 1

    # Validate optional informational frontmatter fields defensively
    if "soft_budget_usd" in fm_data or "budget_usd" in fm_data:
        raw_b = fm_data.get("soft_budget_usd", fm_data.get("budget_usd", ""))
        if raw_b:
            try:
                bval = float(raw_b)
            except ValueError as exc:
                raise LensApiError("invalid_frontmatter_budget", f"Invalid budget value: {raw_b!r}", status_code=400) from exc
            if not math.isfinite(bval) or bval < 0.0:
                raise LensApiError("invalid_frontmatter_budget", "Frontmatter budget must be non-negative.", status_code=400)

    declared_code = (fm_data.get("matter_code") or fm_data.get("matter") or "").strip().lower()
    if declared_code and expected_matter_code and declared_code != expected_matter_code.strip().lower():
        raise LensApiError(
            "matter_identity_conflict",
            f"Frontmatter declares matter '{declared_code}' which conflicts with bound matter '{expected_matter_code}'.",
            status_code=400,
        )

    title = fm_data.get("title", "").strip()
    section = ""
    goal_lines: List[str] = []
    done_when: List[str] = []
    guardrails: List[str] = []
    verify_candidates: List[str] = []
    in_code_fence = False
    code_fence_lines: List[str] = []

    for ln in lines[body_start:]:
        s = ln.strip()
        if s.startswith("```"):
            if in_code_fence:
                in_code_fence = False
                if section == "verify" and code_fence_lines:
                    verify_candidates.append(" && ".join(c for c in code_fence_lines if c))
                code_fence_lines = []
            else:
                in_code_fence = True
                code_fence_lines = []
            continue
        if in_code_fence:
            if s:
                code_fence_lines.append(s)
            continue

        hm = _HEADING_RE.match(ln)
        if hm:
            lvl = len(hm.group(1))
            htxt = hm.group(2).strip()
            hlow = htxt.lower()
            if lvl == 1 and not title:
                title = htxt
                section = ""
                continue
            if any(k in hlow for k in ("done when", "acceptance", "definition of done", "验收", "完成标准")):
                section = "done_when"
            elif any(k in hlow for k in ("guardrail", "constraint", "boundary", "护栏", "约束", "禁止")):
                section = "guardrails"
            elif any(k in hlow for k in ("verify", "verification", "check command", "验证命令", "验收命令")):
                section = "verify"
            elif any(k in hlow for k in ("goal", "objective", "summary", "目标")):
                section = "goal"
            else:
                section = "other"
            continue

        if not s:
            continue
        bm = _BULLET_RE.match(ln)
        item_txt = bm.group(1).strip() if bm else s
        if section == "done_when":
            done_when.append(item_txt[:240])
        elif section == "guardrails":
            guardrails.append(item_txt[:240])
        elif section == "verify":
            cleaned_v = item_txt.strip("`").strip()
            if cleaned_v:
                verify_candidates.append(cleaned_v)
        elif section in ("goal", ""):
            goal_lines.append(item_txt[:400])

    suggested_verify: Optional[str] = None
    raw_fm_verify = (fm_data.get("verify_cmd") or fm_data.get("suggested_verify_cmd") or "").strip()
    if raw_fm_verify:
        suggested_verify = scrub_sensitive_text(raw_fm_verify)[:512]
    elif verify_candidates:
        suggested_verify = scrub_sensitive_text(verify_candidates[0])[:512]

    goal_text = " ".join(goal_lines[:8]).strip()[:1200]
    return {
        "title": title[:160],
        "goal": goal_text,
        "doneWhen": done_when[:16],
        "guardrails": guardrails[:16],
        "suggestedVerifyCmd": suggested_verify,
    }


def _discover_allowed_git_repos(
    matter: Mapping[str, Any],
    *,
    explicit_repos: Optional[Sequence[str]] = None,
    home_dir: Optional[pathlib.Path] = None,
    code_root: Optional[pathlib.Path] = None,
    gemini_dir: Optional[pathlib.Path] = None,
    default_repo: Optional[pathlib.Path] = None,
) -> List[str]:
    """Resolve realpath git repo roots permitted for observation/binding."""
    discovered: List[str] = []
    seen: set[str] = set()

    def _try_add(raw: Any) -> None:
        s = str(raw or "").strip()
        if not s:
            return
        try:
            root = cached_resolve_repo_root(pathlib.Path(s).expanduser())
        except LensApiError:
            return
        real = os.path.realpath(str(root))
        if real not in seen:
            seen.add(real)
            discovered.append(real)

    for rp in matter.get("repos") or ():
        _try_add(rp)
    if matter.get("scopeHint"):
        _try_add(matter["scopeHint"])
    if default_repo is not None:
        _try_add(default_repo)
    if home_dir is not None:
        eff_code = code_root or (home_dir / "code")
        eff_gem = gemini_dir or (home_dir / ".gemini")
        extra = [pathlib.Path(default_repo).expanduser()] if default_repo is not None else None
        for ws in scan_workspaces(home_dir, eff_code, eff_gem, extra_paths=extra):
            _try_add(ws.get("fullPath"))

    if explicit_repos is not None:
        out: List[str] = []
        seen_exp: set[str] = set()
        for raw_r in explicit_repos:
            s = str(raw_r or "").strip()
            if not s:
                continue
            try:
                resolved = resolve_repo_root(pathlib.Path(s).expanduser())
            except LensApiError as exc:
                raise LensApiError(
                    "invalid_allowed_repo",
                    f"Allowed repository must be an existing git repository: {s}",
                    status_code=400,
                ) from exc
            real = os.path.realpath(str(resolved))
            # If workspaces/matter repos were discovered, ensure explicit repo is real git repo.
            if real not in seen_exp:
                seen_exp.add(real)
                out.append(real)
        return out

    return discovered


def _validate_no_symlink_components(path_obj: pathlib.Path, *, stop_at: Optional[pathlib.Path] = None) -> None:
    """Verify the target path itself (and newly created parent under stop_at) is not a symlink."""
    try:
        st = os.lstat(str(path_obj))
        if stat.S_ISLNK(st.st_mode):
            raise LensApiError("symlink_not_allowed", f"Symlink path is not allowed: {path_obj}", status_code=400)
    except FileNotFoundError:
        st = None
    if stop_at is not None:
        cur = path_obj.parent
        stop_real = os.path.realpath(str(stop_at))
        while True:
            try:
                pst = os.lstat(str(cur))
                if stat.S_ISLNK(pst.st_mode):
                    raise LensApiError(
                        "symlink_not_allowed",
                        f"Symlink directory component is not allowed: {cur}",
                        status_code=400,
                    )
            except FileNotFoundError:
                pst = None
            try:
                if os.path.realpath(str(cur)) == stop_real:
                    break
            except OSError:
                break
            if cur.parent == cur:
                break
            cur = cur.parent


def _ensure_safe_dir(dir_path: pathlib.Path) -> None:
    """Create directory safely refusing symlinks on the directory itself."""
    try:
        st = os.lstat(str(dir_path))
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise LensApiError("symlink_not_allowed", f"Goal directory must be a regular directory: {dir_path}", status_code=400)
        return
    except FileNotFoundError:
        dir_path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st2 = os.lstat(str(dir_path))
    if stat.S_ISLNK(st2.st_mode) or not stat.S_ISDIR(st2.st_mode):
        raise LensApiError("symlink_not_allowed", f"Goal directory must be a regular directory: {dir_path}", status_code=400)


def _create_managed_file_exclusive(path_obj: pathlib.Path, initial_content: str) -> bool:
    """Create managed Goal Markdown via O_CREAT|O_EXCL|O_NOFOLLOW. Returns True if newly created."""
    _ensure_safe_dir(path_obj.parent)
    _validate_no_symlink_components(path_obj, stop_at=path_obj.parent)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(path_obj), flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.EEXIST:
            st = os.lstat(str(path_obj))
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise LensApiError(
                    "symlink_not_allowed",
                    f"Managed goal path must be a regular non-symlink file: {path_obj}",
                    status_code=400,
                ) from exc
            return False
        if exc.errno == errno.ELOOP:
            raise LensApiError(
                "symlink_not_allowed",
                f"Refusing symlink at managed goal path: {path_obj}",
                status_code=400,
            ) from exc
        raise LensApiError("goal_file_create_failed", f"Failed to create goal file: {exc}", status_code=500) from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(initial_content)
        return True
    except OSError as exc:
        raise LensApiError("goal_file_write_failed", f"Failed to write goal file: {exc}", status_code=500) from exc


def _read_regular_md_file(
    path_obj: pathlib.Path,
    *,
    allowed_repos: Optional[Sequence[str]] = None,
    require_within_repos: bool = False,
) -> str:
    """Safely read a regular non-symlink .md file bounded to MAX_GOAL_MD_BYTES."""
    if "\x00" in str(path_obj):
        raise LensApiError("invalid_goal_path", "Goal path must not contain NUL bytes.", status_code=400)
    if _is_secret_or_blocked_path(path_obj):
        raise LensApiError("secret_path_blocked", "Secret or VCS metadata paths cannot be bound as Goal files.", status_code=403)
    try:
        st = os.lstat(str(path_obj))
    except FileNotFoundError as exc:
        raise LensApiError("goal_file_not_found", f"Goal Markdown file not found: {path_obj}", status_code=404) from exc
    except OSError as exc:
        raise LensApiError("goal_file_unreadable", f"Cannot access Goal file: {exc}", status_code=400) from exc

    if stat.S_ISLNK(st.st_mode):
        raise LensApiError("symlink_not_allowed", f"Symlink Goal files are forbidden: {path_obj}", status_code=400)
    if not stat.S_ISREG(st.st_mode):
        raise LensApiError("invalid_goal_path", f"Goal path must be a regular file: {path_obj}", status_code=400)
    if st.st_size > MAX_GOAL_MD_BYTES:
        raise LensApiError("goal_markdown_too_large", f"Goal Markdown exceeds {MAX_GOAL_MD_BYTES} bytes.", status_code=400)

    real_file = os.path.realpath(str(path_obj))
    if _is_secret_or_blocked_path(pathlib.Path(real_file)):
        raise LensApiError("secret_path_blocked", "Resolved Goal path points to a blocked path.", status_code=403)
    if require_within_repos:
        norm_repos = [os.path.realpath(r) for r in (allowed_repos or ()) if r]
        if not norm_repos or not any(_is_within_root(real_file, r) for r in norm_repos):
            raise LensApiError(
                "goal_path_outside_repo",
                "Bound Goal Markdown must reside inside an allowed discovered git repository.",
                status_code=403,
            )

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(path_obj), flags)
    except OSError as exc:
        raise LensApiError("goal_file_unreadable", f"Failed to open Goal file safely: {exc}", status_code=400) from exc
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_size > MAX_GOAL_MD_BYTES:
            raise LensApiError("goal_markdown_too_large", "Goal file is invalid or exceeds size limit.", status_code=400)
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(MAX_GOAL_MD_BYTES + 1)
    except LensApiError:
        raise
    except OSError as exc:
        raise LensApiError("goal_file_read_failed", f"Failed to read Goal file: {exc}", status_code=500) from exc

    if len(raw) > MAX_GOAL_MD_BYTES:
        raise LensApiError("goal_markdown_too_large", f"Goal Markdown exceeds {MAX_GOAL_MD_BYTES} bytes.", status_code=400)
    if b"\x00" in raw:
        raise LensApiError("invalid_goal_content", "Binary file cannot be used as Goal Markdown.", status_code=400)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LensApiError("invalid_goal_content", "Goal Markdown must be valid UTF-8 text.", status_code=400) from exc


def _write_managed_file_atomic(path_obj: pathlib.Path, content: str) -> None:
    """Safely overwrite a managed non-symlink Goal Markdown file via temp + os.replace."""
    _ensure_safe_dir(path_obj.parent)
    _validate_no_symlink_components(path_obj, stop_at=path_obj.parent)
    tmp_path = path_obj.parent / f".{path_obj.name}.{secrets.token_hex(6)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(tmp_path), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(path_obj))
    except OSError as exc:
        try:
            tmp_path.unlink()
        except OSError:
            _ = tmp_path
        raise LensApiError("goal_file_write_failed", f"Failed to save Goal Markdown: {exc}", status_code=500) from exc


def _record_revision_if_changed(
    conn: sqlite3.Connection,
    binding_id: str,
    content: str,
    parsed: Mapping[str, Any],
) -> Tuple[str, str]:
    """Insert a new contract_revisions row when SHA-256 changes without touching historical attributions."""
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    short_rev = digest[:6]
    latest = conn.execute(
        "SELECT revision_id, sha256 FROM contract_revisions WHERE binding_id = ? ORDER BY observed_at DESC, rowid DESC LIMIT 1",
        (binding_id,),
    ).fetchone()
    if latest is not None and str(latest["sha256"]) == digest:
        return str(latest["revision_id"]), short_rev
    rev_id = f"rev-{digest[:12]}-{secrets.token_hex(3)}"
    now_iso = utc_now_iso()
    summary_json = json.dumps(
        {
            "title": parsed.get("title") or "",
            "goal": parsed.get("goal") or "",
            "doneWhen": list(parsed.get("doneWhen") or ()),
            "guardrails": list(parsed.get("guardrails") or ()),
            "suggestedVerifyCmd": parsed.get("suggestedVerifyCmd"),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    conn.execute(
        """
        INSERT INTO contract_revisions(revision_id, binding_id, sha256, observed_at, summary_json)
        VALUES (?, ?, ?, ?, ?)
        """,
        (rev_id, binding_id, digest, now_iso, summary_json),
    )
    conn.execute(
        "UPDATE goal_bindings SET updated_at = ? WHERE binding_id = ?",
        (now_iso, binding_id),
    )
    conn.commit()
    return rev_id, short_rev


def _load_binding_row(
    conn: sqlite3.Connection,
    ledger_id: str,
    matter_id: str,
) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM goal_bindings WHERE ledger_id = ? AND matter_id = ?",
        (ledger_id, matter_id),
    ).fetchone()


def _build_goal_dto(
    binding_row: sqlite3.Row,
    *,
    content: str,
    parsed: Mapping[str, Any],
    revision_id: Optional[str],
    revision_short: Optional[str],
) -> Dict[str, Any]:
    try:
        allowed_repos = json.loads(str(binding_row["allowed_repos_json"] or "[]"))
        if not isinstance(allowed_repos, list):
            allowed_repos = []
    except (ValueError, TypeError):
        allowed_repos = []
    return {
        "bindingId": str(binding_row["binding_id"]),
        "matterId": str(binding_row["matter_id"]),
        "matterCode": str(binding_row["matter_code"]),
        "mdPath": str(binding_row["md_path"]),
        "mode": str(binding_row["mode"]),
        "status": str(binding_row["status"]),
        "allowedRepos": [str(r) for r in allowed_repos if str(r).strip()],
        "softBudgetUsd": (
            float(binding_row["soft_budget_usd"])
            if binding_row["soft_budget_usd"] is not None
            else None
        ),
        "revisionId": revision_id,
        "revisionShort": revision_short,
        "content": content,
        "parsed": {
            "title": str(parsed.get("title") or ""),
            "goal": str(parsed.get("goal") or ""),
            "doneWhen": list(parsed.get("doneWhen") or ()),
            "guardrails": list(parsed.get("guardrails") or ()),
            "suggestedVerifyCmd": parsed.get("suggestedVerifyCmd"),
        },
        "updatedAt": str(binding_row["updated_at"]),
    }


def _sync_revision_and_read(
    binding_row: sqlite3.Row,
    matter: Mapping[str, Any],
    *,
    agent_lens_home: Optional[pathlib.Path] = None,
    read_only_db: bool = False,
) -> Tuple[str, Dict[str, Any], Optional[str], Optional[str]]:
    md_path = pathlib.Path(str(binding_row["md_path"]))
    mode = str(binding_row["mode"])
    try:
        allowed_repos = json.loads(str(binding_row["allowed_repos_json"] or "[]"))
    except (ValueError, TypeError):
        allowed_repos = []
    content = _read_regular_md_file(
        md_path,
        allowed_repos=allowed_repos,
        require_within_repos=(mode == "bound_readonly"),
    )
    parsed = parse_goal_markdown(content, expected_matter_code=str(matter["matterCode"]))
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    short_rev = digest[:6]

    if read_only_db:
        with closing(open_goals_db_ro(agent_lens_home)) as ro_conn:
            if ro_conn is not None:
                latest = ro_conn.execute(
                    "SELECT revision_id, sha256 FROM contract_revisions WHERE binding_id = ? ORDER BY observed_at DESC, rowid DESC LIMIT 1",
                    (str(binding_row["binding_id"]),),
                ).fetchone()
                if latest is not None and str(latest["sha256"]) == digest:
                    return content, parsed, str(latest["revision_id"]), short_rev
        # If file changed on disk since last recorded revision, persist new revision on next writable sync
        with closing(open_goals_db(agent_lens_home)) as rw_conn:
            rev_id, rev_short = _record_revision_if_changed(rw_conn, str(binding_row["binding_id"]), content, parsed)
            return content, parsed, rev_id, rev_short

    with closing(open_goals_db(agent_lens_home)) as rw_conn:
        rev_id, rev_short = _record_revision_if_changed(rw_conn, str(binding_row["binding_id"]), content, parsed)
        return content, parsed, rev_id, rev_short


def get_matter_goal_payload(
    code_or_id: str,
    *,
    home_dir: Optional[pathlib.Path] = None,
    agent_lens_home: Optional[pathlib.Path] = None,
    agent: Optional[str] = None,
    tier: Optional[str] = None,
    inline: bool = False,
    allow_local_only: bool = False,
) -> Dict[str, Any]:
    """Read-only GET /api/matters/<code>/goal payload (creates zero files when unbound)."""
    matter = load_matter_readonly(code_or_id, home_dir=home_dir)
    pref_agent, pref_tier = get_goal_prefs(agent_lens_home=agent_lens_home)
    eff_agent = (agent or pref_agent).strip().lower()
    eff_tier = (tier or pref_tier).strip().lower()
    if eff_agent not in VALID_GOAL_AGENTS:
        eff_agent = pref_agent
    if eff_tier not in VALID_GOAL_TIERS:
        eff_tier = pref_tier

    ro_conn = open_goals_db_ro(agent_lens_home)
    binding_row: Optional[sqlite3.Row] = None
    if ro_conn is not None:
        with closing(ro_conn):
            binding_row = _load_binding_row(ro_conn, matter["ledgerId"], matter["matterId"])

    if binding_row is None:
        return {
            "ok": True,
            "bound": False,
            "matterCode": matter["matterCode"],
            "matterId": matter["matterId"],
            "visibility": matter["visibility"],
            "goal": None,
            "adapters": None,
            "preferredAgent": pref_agent,
            "preferredTier": pref_tier,
            "mockState": None,
        }

    content, parsed, rev_id, rev_short = _sync_revision_and_read(
        binding_row,
        matter,
        agent_lens_home=agent_lens_home,
        read_only_db=True,
    )
    goal_dto = _build_goal_dto(
        binding_row,
        content=content,
        parsed=parsed,
        revision_id=rev_id,
        revision_short=rev_short,
    )
    adapters = build_adapters_for_goal(
        matter=matter,
        goal_dto=goal_dto,
        agent=eff_agent,
        tier=eff_tier,
        inline=inline,
        allow_local_only=allow_local_only,
    )
    return {
        "ok": True,
        "bound": True,
        "matterCode": matter["matterCode"],
        "matterId": matter["matterId"],
        "visibility": matter["visibility"],
        "goal": goal_dto,
        "adapters": adapters,
        "preferredAgent": pref_agent,
        "preferredTier": pref_tier,
        "mockState": None,
    }


def enable_managed_goal(
    code_or_id: str,
    *,
    allow_local_only: bool = False,
    allowed_repos: Optional[Sequence[str]] = None,
    soft_budget_usd: Any = None,
    home_dir: Optional[pathlib.Path] = None,
    code_root: Optional[pathlib.Path] = None,
    gemini_dir: Optional[pathlib.Path] = None,
    default_repo: Optional[pathlib.Path] = None,
    agent_lens_home: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """Create or idempotently return a managed Goal contract for a Matter."""
    matter = load_matter_readonly(code_or_id, home_dir=home_dir)
    if matter["visibility"] == "local_only" and not allow_local_only:
        raise LensApiError(
            "local_only_confirmation_required",
            "This matter is marked local_only. Pass allowLocalOnly=true to explicitly confirm enabling a Goal contract.",
            status_code=403,
        )
    budget = _validate_soft_budget(soft_budget_usd)
    repos = _discover_allowed_git_repos(
        matter,
        explicit_repos=allowed_repos,
        home_dir=home_dir,
        code_root=code_root,
        gemini_dir=gemini_dir,
        default_repo=default_repo,
    )
    md_path = resolve_managed_goal_path(matter["matterCode"], home_dir=home_dir)

    with closing(open_goals_db(agent_lens_home)) as conn:
        existing = _load_binding_row(conn, matter["ledgerId"], matter["matterId"])
        if existing is not None:
            # Idempotent retry: preserve existing binding and file without clobbering!
            payload = get_matter_goal_payload(
                code_or_id,
                home_dir=home_dir,
                agent_lens_home=agent_lens_home,
                allow_local_only=allow_local_only,
            )
            payload["created"] = False
            return payload

        initial_md = render_initial_goal_markdown(matter)
        created_file = _create_managed_file_exclusive(md_path, initial_md)
        content = _read_regular_md_file(md_path)
        parsed = parse_goal_markdown(content, expected_matter_code=matter["matterCode"])

        binding_id = f"gb-{secrets.token_hex(8)}"
        now_iso = utc_now_iso()
        try:
            conn.execute(
                """
                INSERT INTO goal_bindings(
                    binding_id, ledger_id, matter_id, matter_code, md_path, mode,
                    allowed_repos_json, soft_budget_usd, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'managed', ?, ?, 'active', ?, ?)
                """,
                (
                    binding_id,
                    matter["ledgerId"],
                    matter["matterId"],
                    matter["matterCode"],
                    str(md_path),
                    json.dumps(repos, ensure_ascii=False, separators=(",", ":")),
                    budget,
                    now_iso,
                    now_iso,
                ),
            )
            conn.commit()
        except sqlite3.IntegrityError:
            # Concurrent enable race: return the winning binding idempotently
            payload = get_matter_goal_payload(
                code_or_id,
                home_dir=home_dir,
                agent_lens_home=agent_lens_home,
                allow_local_only=allow_local_only,
            )
            payload["created"] = False
            return payload

        _record_revision_if_changed(conn, binding_id, content, parsed)
        # Snapshot initial git worktree observation windows immediately
        from .worktrees import ensure_initial_observation_windows

        ensure_initial_observation_windows(conn, binding_id, repos)

    payload = get_matter_goal_payload(
        code_or_id,
        home_dir=home_dir,
        agent_lens_home=agent_lens_home,
        allow_local_only=allow_local_only,
    )
    payload["created"] = created_file
    return payload


def bind_readonly_goal(
    code_or_id: str,
    raw_path: str,
    *,
    allow_local_only: bool = False,
    allowed_repos: Optional[Sequence[str]] = None,
    soft_budget_usd: Any = None,
    home_dir: Optional[pathlib.Path] = None,
    code_root: Optional[pathlib.Path] = None,
    gemini_dir: Optional[pathlib.Path] = None,
    default_repo: Optional[pathlib.Path] = None,
    agent_lens_home: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """Bind an existing repository Markdown file strictly read-only to a Matter."""
    matter = load_matter_readonly(code_or_id, home_dir=home_dir)
    if matter["visibility"] == "local_only" and not allow_local_only:
        raise LensApiError(
            "local_only_confirmation_required",
            "This matter is marked local_only. Pass allowLocalOnly=true to confirm binding a repository Markdown file.",
            status_code=403,
        )
    cleaned_path = str(raw_path or "").strip()
    if not cleaned_path or "\x00" in cleaned_path:
        raise LensApiError("invalid_goal_path", "A valid absolute Markdown file path is required.", status_code=400)

    target_path = pathlib.Path(cleaned_path).expanduser()
    if not target_path.is_absolute():
        raise LensApiError("absolute_path_required", "Bound Goal Markdown path must be absolute.", status_code=400)
    if target_path.suffix.lower() not in (".md", ".markdown"):
        raise LensApiError("invalid_goal_path", "Bound Goal file must have a .md or .markdown extension.", status_code=400)

    budget = _validate_soft_budget(soft_budget_usd)
    repos = _discover_allowed_git_repos(
        matter,
        explicit_repos=allowed_repos,
        home_dir=home_dir,
        code_root=code_root,
        gemini_dir=gemini_dir,
        default_repo=default_repo,
    )
    # Enforce symlink rejection, regular file, size <= 256 KiB, and repo boundary containment
    content = _read_regular_md_file(target_path, allowed_repos=repos, require_within_repos=True)
    real_md = os.path.realpath(str(target_path))
    parsed = parse_goal_markdown(content, expected_matter_code=matter["matterCode"])

    with closing(open_goals_db(agent_lens_home)) as conn:
        existing = _load_binding_row(conn, matter["ledgerId"], matter["matterId"])
        if existing is not None:
            raise LensApiError(
                "goal_already_bound",
                f"Matter '{matter['matterCode']}' already has an active Goal binding; unbind it first.",
                status_code=409,
            )
        binding_id = f"gb-{secrets.token_hex(8)}"
        now_iso = utc_now_iso()
        conn.execute(
            """
            INSERT INTO goal_bindings(
                binding_id, ledger_id, matter_id, matter_code, md_path, mode,
                allowed_repos_json, soft_budget_usd, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'bound_readonly', ?, ?, 'active', ?, ?)
            """,
            (
                binding_id,
                matter["ledgerId"],
                matter["matterId"],
                matter["matterCode"],
                real_md,
                json.dumps(repos, ensure_ascii=False, separators=(",", ":")),
                budget,
                now_iso,
                now_iso,
            ),
        )
        conn.commit()
        _record_revision_if_changed(conn, binding_id, content, parsed)
        from .worktrees import ensure_initial_observation_windows

        ensure_initial_observation_windows(conn, binding_id, repos)

    return get_matter_goal_payload(
        code_or_id,
        home_dir=home_dir,
        agent_lens_home=agent_lens_home,
        allow_local_only=allow_local_only,
    )


def save_goal_contract(
    code_or_id: str,
    *,
    content: Optional[str] = None,
    has_soft_budget: bool = False,
    soft_budget_usd: Any = None,
    allowed_repos: Optional[Sequence[str]] = None,
    status: Optional[str] = None,
    preferred_agent: Optional[str] = None,
    preferred_tier: Optional[str] = None,
    home_dir: Optional[pathlib.Path] = None,
    code_root: Optional[pathlib.Path] = None,
    gemini_dir: Optional[pathlib.Path] = None,
    default_repo: Optional[pathlib.Path] = None,
    agent_lens_home: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """Update Goal Markdown (managed only), binding metadata, and/or adapter preferences."""
    matter = load_matter_readonly(code_or_id, home_dir=home_dir)

    if preferred_agent is not None or preferred_tier is not None:
        save_goal_prefs(
            preferred_agent=preferred_agent,
            preferred_tier=preferred_tier,
            agent_lens_home=agent_lens_home,
        )

    with closing(open_goals_db(agent_lens_home)) as conn:
        binding = _load_binding_row(conn, matter["ledgerId"], matter["matterId"])
        if binding is None:
            if content is not None or has_soft_budget or allowed_repos is not None or status is not None:
                raise LensApiError("goal_not_bound", f"Matter '{matter['matterCode']}' has no bound Goal.", status_code=404)
            return get_matter_goal_payload(code_or_id, home_dir=home_dir, agent_lens_home=agent_lens_home)

        binding_id = str(binding["binding_id"])
        mode = str(binding["mode"])
        md_path = pathlib.Path(str(binding["md_path"]))

        if content is not None:
            if mode == "bound_readonly":
                raise LensApiError(
                    "goal_readonly",
                    "Bound repository Markdown files are strictly read-only in Backread.",
                    status_code=403,
                )
            parsed_new = parse_goal_markdown(content, expected_matter_code=matter["matterCode"])
            _write_managed_file_atomic(md_path, content)
            _record_revision_if_changed(conn, binding_id, content, parsed_new)

        updates: List[str] = []
        params: List[Any] = []
        if has_soft_budget:
            updates.append("soft_budget_usd = ?")
            params.append(_validate_soft_budget(soft_budget_usd))
        if allowed_repos is not None:
            validated_repos = _discover_allowed_git_repos(
                matter,
                explicit_repos=allowed_repos,
                home_dir=home_dir,
                code_root=code_root,
                gemini_dir=gemini_dir,
                default_repo=default_repo,
            )
            if mode == "bound_readonly":
                real_md = os.path.realpath(str(md_path))
                if not any(_is_within_root(real_md, r) for r in validated_repos):
                    raise LensApiError(
                        "goal_path_outside_repo",
                        "allowedRepos must continue to contain the bound Goal Markdown file.",
                        status_code=400,
                    )
            updates.append("allowed_repos_json = ?")
            params.append(json.dumps(validated_repos, ensure_ascii=False, separators=(",", ":")))
        if status is not None:
            st_clean = str(status).strip().lower()
            if st_clean not in VALID_BINDING_STATUSES:
                raise LensApiError(
                    "invalid_goal_status",
                    f"status must be one of {VALID_BINDING_STATUSES}.",
                    status_code=400,
                )
            updates.append("status = ?")
            params.append(st_clean)

        if updates:
            updates.append("updated_at = ?")
            params.append(utc_now_iso())
            params.append(binding_id)
            conn.execute(f"UPDATE goal_bindings SET {', '.join(updates)} WHERE binding_id = ?", params)
            conn.commit()

    return get_matter_goal_payload(
        code_or_id,
        home_dir=home_dir,
        agent_lens_home=agent_lens_home,
        allow_local_only=(matter["visibility"] == "local_only"),
    )


def unbind_goal(
    code_or_id: str,
    *,
    home_dir: Optional[pathlib.Path] = None,
    agent_lens_home: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """Remove Goal binding from goals.db. NEVER deletes any Markdown file on disk."""
    matter = load_matter_readonly(code_or_id, home_dir=home_dir)
    ro_conn = open_goals_db_ro(agent_lens_home)
    has_binding = False
    if ro_conn is not None:
        with closing(ro_conn):
            has_binding = _load_binding_row(ro_conn, matter["ledgerId"], matter["matterId"]) is not None
    if has_binding:
        with closing(open_goals_db(agent_lens_home)) as conn:
            conn.execute(
                "DELETE FROM goal_bindings WHERE ledger_id = ? AND matter_id = ?",
                (matter["ledgerId"], matter["matterId"]),
            )
            conn.commit()
    return {
        "ok": True,
        "unbound": has_binding,
        "matterCode": matter["matterCode"],
        "matterId": matter["matterId"],
    }
