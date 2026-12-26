"""Data models, stdlib YAML frontmatter parser, manifest loader, and host path helpers."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import secrets
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Union

VALID_MODES: Tuple[str, ...] = ("explore", "deliver")
VALID_EXECUTION_BACKENDS: Tuple[str, ...] = ("auto", "desktop_native", "headless_cli")
CONCRETE_EXECUTION_BACKENDS: Tuple[str, ...] = ("desktop_native", "headless_cli")
VALID_EXECUTION_POLICIES: Tuple[str, ...] = ("turbo", "auto", "review")
DEFAULT_EXECUTION_POLICY = "turbo"
VALID_ISOLATION_MODES: Tuple[str, ...] = ("best_effort", "os_enforced", "off")
VALID_DEPENDENCY_POLICIES: Tuple[str, ...] = ("merged", "gate_passed")
MAX_BOUNTY_STRIKES = 10
DEFAULT_IDLE_TIMEOUT_SEC = 900
DEFAULT_MAX_TIMEOUT_SEC = 7200
DEFAULT_GATE_TIMEOUT_SEC = 600
MAX_ALLOWED_TIMEOUT_SEC = 86400
VALID_STATUSES: Tuple[str, ...] = (
    "PENDING", "RUNNING", "PAUSED", "READY_TO_MERGE", "AWAITING_TRIAGE",
    "GATE_BLOCKED", "MERGED", "PURGED", "REVERTED",
)
ALLOWED_STATUS_TRANSITIONS: Mapping[str, FrozenSet[str]] = {
    "PENDING": frozenset({"RUNNING", "PAUSED", "GATE_BLOCKED", "PURGED"}),
    "RUNNING": frozenset({"READY_TO_MERGE", "AWAITING_TRIAGE", "GATE_BLOCKED", "PAUSED", "PURGED"}),
    "PAUSED": frozenset({"RUNNING", "READY_TO_MERGE", "AWAITING_TRIAGE", "GATE_BLOCKED", "PURGED"}),
    "READY_TO_MERGE": frozenset({"MERGED", "PURGED", "RUNNING"}),
    "AWAITING_TRIAGE": frozenset({"PURGED", "RUNNING"}),
    "GATE_BLOCKED": frozenset({"RUNNING", "PURGED"}),
    "MERGED": frozenset({"REVERTED"}),
    "PURGED": frozenset(),
    "REVERTED": frozenset(),
}
FORBIDDEN_CARD_FIELDS: FrozenSet[str] = frozenset({"raw_stdout", "raw_stderr", "transcript", "full_worktree_path", "stack_trace"})

_BOUNTY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")
_LEADING_DIRECTIVE_RE = re.compile(
    r"^(?:please\s+)?(?:use|invoke|run|activate|with)\s+(?:the\s+)?/[A-Za-z0-9_-]+"
    r"(?:\s+(?:skill|workflow|command|mode|tool))?\s*(?:to\s+|for\s+|and\s+|[:\-–—]\s*)?",
    re.IGNORECASE,
)
_LEADING_SLASH_CMD_RE = re.compile(r"^/[A-Za-z0-9_-]+\s*(?:[:\-–—]\s*)?", re.IGNORECASE)
_GIT_SCRUB_VARS = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_PREFIX", "GIT_SUPER_PREFIX"}


class BountyError(Exception):
    def __init__(self, code: str, message: str, *, status_code: int = 400, extra: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code, self.message, self.status_code = code, message, int(status_code)
        self.extra: Dict[str, Any] = dict(extra) if extra else {}


class ManifestError(BountyError):
    def __init__(self, message: str, *, extra: Optional[Dict[str, Any]] = None) -> None:
        super().__init__("manifest_error", message, status_code=400, extra=extra)


class BountyParseError(BountyError):
    def __init__(self, message: str, *, extra: Optional[Dict[str, Any]] = None) -> None:
        super().__init__("bounty_parse_error", message, status_code=400, extra=extra)


class ExploreMergeForbiddenError(BountyError):
    def __init__(self, bounty_id: str) -> None:
        super().__init__("explore_merge_forbidden", f"Explore bounty '{bounty_id}' cannot be merged; use Purge instead.", status_code=403, extra={"id": bounty_id})


class RevertRateLockedError(BountyError):
    def __init__(self, revert_rate: float) -> None:
        pct = round(revert_rate * 100.0, 1)
        super().__init__("revert_rate_locked", f"New bounty creation is locked because Revert Rate is {pct}% (> 10%).", status_code=423, extra={"revertRate": revert_rate, "revertRatePct": pct})


class BountyNotFoundError(BountyError):
    def __init__(self, bounty_id: str) -> None:
        super().__init__("bounty_not_found", f"Bounty '{bounty_id}' not found.", status_code=404, extra={"id": bounty_id})


class InvalidStateError(BountyError):
    def __init__(self, code: str, message: str, *, extra: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(code, message, status_code=409, extra=extra)


class LeaseContentionError(BountyError):
    def __init__(self, bounty_id: str, message: str = "", *, extra: Optional[Dict[str, Any]] = None) -> None:
        super().__init__("lease_held", message or f"Bounty '{bounty_id}' is currently locked by an active worker lease.", status_code=409, extra={"id": bounty_id, **(extra or {})})


class LeaseFencedError(BountyError):
    def __init__(self, bounty_id: str, message: str = "", *, extra: Optional[Dict[str, Any]] = None) -> None:
        super().__init__("lease_fenced", message or f"Worker lease for bounty '{bounty_id}' was fenced by a newer epoch.", status_code=409, extra={"id": bounty_id, **(extra or {})})


class DependencyCycleError(BountyError):
    def __init__(self, message: str, *, cycle: Sequence[str] = (), extra: Optional[Dict[str, Any]] = None) -> None:
        payload = {**(extra or {}), **({"cycle": list(cycle)} if cycle else {})}
        super().__init__("dependency_cycle", message, status_code=409, extra=payload)


class CircuitBreakerTrippedError(BountyError):
    def __init__(self, rule_id: str, message: str, *, extra: Optional[Dict[str, Any]] = None) -> None:
        super().__init__("circuit_breaker_tripped", message, status_code=409, extra={"ruleId": rule_id, **(extra or {})})


def is_valid_status_transition(current: str, target: str, *, allow_same: bool = True) -> bool:
    if current not in ALLOWED_STATUS_TRANSITIONS or target not in ALLOWED_STATUS_TRANSITIONS:
        return False
    return bool(allow_same) if current == target else (target in ALLOWED_STATUS_TRANSITIONS[current])


def validate_status_transition(current: str, target: str, *, allow_same: bool = True) -> None:
    for st in (current, target):
        if st not in ALLOWED_STATUS_TRANSITIONS:
            raise InvalidStateError("invalid_bounty_status", f"Unknown bounty status: {st!r}.", extra={"status": st})
    if current == target:
        if not allow_same:
            raise InvalidStateError("invalid_status_transition", f"Self-transition '{current}' -> '{target}' is not allowed.", extra={"fromStatus": current, "toStatus": target})
        return
    if target not in ALLOWED_STATUS_TRANSITIONS[current]:
        raise InvalidStateError("invalid_status_transition", f"Invalid bounty status transition: '{current}' -> '{target}'.", extra={"fromStatus": current, "toStatus": target})


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_iso_ts(raw: Optional[str]) -> Optional[float]:
    if not raw or not isinstance(raw, str) or not (text := raw.strip()):
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).timestamp()


def resolve_agent_lens_home(agent_lens_home: Optional[Union[str, pathlib.Path]] = None) -> pathlib.Path:
    if agent_lens_home is not None and str(agent_lens_home).strip():
        return pathlib.Path(agent_lens_home).expanduser().resolve()
    if (env_home := os.environ.get("AGENT_LENS_HOME", "").strip()):
        return pathlib.Path(env_home).expanduser().resolve()
    return (pathlib.Path.home() / ".agent-lens").resolve()


def resolve_repo_root(repo: Optional[Union[str, pathlib.Path]] = None) -> pathlib.Path:
    start = pathlib.Path(repo).expanduser() if repo is not None and str(repo).strip() else pathlib.Path.cwd()
    if not start.exists():
        raise BountyError("repo_not_found", f"Repository path does not exist: {start}", status_code=400)
    probe_dir = start if start.is_dir() else start.parent
    try:
        proc = subprocess.run(
            ["git", "-C", str(probe_dir), "rev-parse", "--show-toplevel"],
            env={k: v for k, v in os.environ.items() if k not in _GIT_SCRUB_VARS},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10.0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BountyError("git_error", f"Failed to run git rev-parse: {exc}", status_code=500) from exc
    if proc.returncode != 0 or not proc.stdout.strip():
        raise BountyError("not_a_git_repo", proc.stderr.strip() or f"{probe_dir} is not inside a Git repository", status_code=400)
    return pathlib.Path(os.path.realpath(proc.stdout.strip()))


def compute_repo_hash(repo_root: Union[str, pathlib.Path]) -> str:
    return hashlib.sha256(os.path.realpath(str(repo_root)).encode("utf-8")).hexdigest()[:12]


def sanitize_bounty_id(raw_id: str) -> str:
    if not isinstance(raw_id, str):
        raise BountyParseError("Bounty id must be a string.")
    cleaned = raw_id.strip()
    if not cleaned or ".." in cleaned or "/" in cleaned or "\\" in cleaned or not _BOUNTY_ID_RE.match(cleaned):
        raise BountyParseError(f"Invalid bounty id {raw_id!r}: must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}$")
    return cleaned


def sanitize_matter_code(raw: Any) -> str:
    if raw is None or raw == "":
        return ""
    if not isinstance(raw, str):
        raise BountyParseError("Field 'matter_code' must be a string.")
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if ".." in cleaned or "/" in cleaned or "\\" in cleaned or "\x00" in cleaned or not _BOUNTY_ID_RE.match(cleaned):
        raise BountyParseError(f"Invalid matter_code {raw!r}: must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}$")
    return cleaned.lower() if cleaned.lower().startswith("m-") else cleaned


def generate_bounty_id(mode: str, objective: str = "") -> str:
    prefix = "exp" if mode == "explore" else "dlv"
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    slug = _SLUG_CLEAN_RE.sub("-", objective.lower().strip()).strip("-")[:16].rstrip("-")
    cand = f"{prefix}-{ts}-{slug}-{secrets.token_hex(2)}" if slug else f"{prefix}-{ts}-{secrets.token_hex(2)}"
    return sanitize_bounty_id(cand[:64].rstrip("-"))


def _validate_rel_paths(raw_paths: Any, *, field_name: str) -> Tuple[str, ...]:
    if not isinstance(raw_paths, (list, tuple)):
        raise ManifestError(f"'{field_name}' must be a list of relative paths.")
    out: List[str] = []
    for entry in raw_paths:
        if not isinstance(entry, str) or not entry.strip():
            raise ManifestError(f"'{field_name}' entries must be non-empty strings.")
        norm = entry.strip().replace("\\", "/")
        parts = [p for p in norm.split("/") if p]
        if norm.startswith("/") or "\x00" in norm or not parts or ".." in parts:
            raise ManifestError(f"'{field_name}' entry must be a safe relative path: {entry!r}")
        out.append(norm)
    return tuple(dict.fromkeys(out))


def merge_protected_paths(base_paths: Sequence[str], extra_paths: Optional[Sequence[str]] = None) -> Tuple[str, ...]:
    base = _validate_rel_paths(list(base_paths), field_name="protected_paths")
    return tuple(dict.fromkeys([*base, *_validate_rel_paths(list(extra_paths), field_name="protected_paths")])) if extra_paths else base


@dataclass(frozen=True)
class HarnessManifest:
    protected_paths: Tuple[str, ...]
    spike_smoke_cmd: str
    fast_gate_cmd: str
    merge_gate_cmd: str
    manifest_path: Optional[pathlib.Path] = None

    def to_dict(self) -> Dict[str, Any]:
        return {"protected_paths": list(self.protected_paths), "spike_smoke_cmd": self.spike_smoke_cmd, "fast_gate_cmd": self.fast_gate_cmd, "merge_gate_cmd": self.merge_gate_cmd}


def load_manifest(repo_root: pathlib.Path) -> HarnessManifest:
    mp = repo_root / ".harness" / "manifest.json"
    if not mp.is_file():
        raise ManifestError(f"Missing harness manifest at {mp}")
    try:
        raw = json.loads(mp.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise ManifestError(f"Failed to parse {mp}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ManifestError("Manifest root must be a JSON object.")
    protected = _validate_rel_paths(raw.get("protected_paths"), field_name="protected_paths")
    if not protected:
        raise ManifestError("Manifest field 'protected_paths' must be a non-empty list of relative paths.")
    cmds: Dict[str, str] = {}
    for key in ("spike_smoke_cmd", "fast_gate_cmd", "merge_gate_cmd"):
        if not isinstance(val := raw.get(key), str) or not val.strip():
            raise ManifestError(f"Manifest field '{key}' must be a non-empty command string.")
        cmds[key] = val.strip()
    return HarnessManifest(protected, cmds["spike_smoke_cmd"], cmds["fast_gate_cmd"], cmds["merge_gate_cmd"], mp)


def _derive_title(objective: str, fallback_id: str) -> str:
    for line in str(objective or "").splitlines():
        if not (cleaned := re.sub(r"^(?:[-*+]\s+|\d+[.)]\s+|#+\s+)", "", line.strip()).strip()):
            continue
        before, prev = cleaned, None
        while cleaned and cleaned != prev:
            prev = cleaned
            cleaned = _LEADING_SLASH_CMD_RE.sub("", _LEADING_DIRECTIVE_RE.sub("", cleaned).strip()).strip()
        if cleaned:
            return (cleaned[0].upper() + cleaned[1:] if cleaned != before and "a" <= cleaned[0] <= "z" else cleaned)[:80]
    return str(fallback_id or "")[:80]


@dataclass(frozen=True)
class BountySpec:
    id: str
    mode: str
    max_strikes: int
    objective: str
    hard_invariants: Tuple[str, ...]
    oracle_cmd: Optional[str] = None
    protected_paths: Optional[Tuple[str, ...]] = None
    idle_timeout_sec: Optional[int] = None
    max_timeout_sec: Optional[int] = None
    execution_backend: str = "auto"
    execution_policy: str = DEFAULT_EXECUTION_POLICY
    title: str = ""
    file_path: Optional[pathlib.Path] = None
    raw_markdown: str = ""
    parent_id: str = ""
    dag_id: str = ""
    depends_on: Tuple[str, ...] = ()
    dependency_policy: str = "merged"
    auto_merge: bool = False
    allowed_sensitive_paths: Tuple[str, ...] = ()
    isolation_mode: str = "best_effort"
    repo: str = ""
    touch_scope: Tuple[str, ...] = ()
    sensitive_paths: Tuple[str, ...] = ()
    matter_code: str = ""

    def __post_init__(self) -> None:
        if not self.title:
            object.__setattr__(self, "title", _derive_title(self.objective, self.id))


def _unquote_yaml_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            return val[1:-1]
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")
    if (cidx := val.find(" #")) != -1:
        val = val[:cidx].strip()
    low = val.lower()
    if low in ("null", "~"):
        return None
    if low in ("true", "false"):
        return low == "true"
    if re.fullmatch(r"-?\d+", val):
        return int(val)
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        try:
            if isinstance(parsed := json.loads(val), list):
                return parsed
        except json.JSONDecodeError:
            inner = inner
        items, buf, in_q = [], [], None
        for ch in inner:
            if in_q:
                buf.append(ch)
                if ch == in_q:
                    in_q = None
            elif ch in ("'", '"'):
                in_q = ch
                buf.append(ch)
            elif ch == ",":
                if (tok := "".join(buf).strip()):
                    items.append(_unquote_yaml_scalar(tok))
                buf = []
            else:
                buf.append(ch)
        if (tail := "".join(buf).strip()):
            items.append(_unquote_yaml_scalar(tail))
        return items
    return val


def _parse_simple_yaml_frontmatter(yaml_block: str) -> Dict[str, Any]:
    data: Dict[str, Any] = {}
    cur_list_key: Optional[str] = None
    for line_no, raw_line in enumerate(yaml_block.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if raw_line.startswith((" ", "\t")) or stripped.startswith("- "):
            if not stripped.startswith("- "):
                raise BountyParseError(f"Frontmatter line {line_no}: unsupported nested syntax: {raw_line!r}")
            if cur_list_key is None:
                raise BountyParseError(f"Frontmatter line {line_no}: list item without key.")
            if not isinstance(data.get(cur_list_key), list):
                data[cur_list_key] = []
            data[cur_list_key].append(_unquote_yaml_scalar(stripped[2:]))
            continue
        if ":" not in raw_line:
            raise BountyParseError(f"Frontmatter line {line_no}: expected 'key: value', got {raw_line!r}")
        key, val_raw = (p.strip() for p in raw_line.split(":", 1))
        if not key:
            raise BountyParseError(f"Frontmatter line {line_no}: empty key.")
        if val_raw == "":
            data[key], cur_list_key = [], key
        else:
            parsed = _unquote_yaml_scalar(val_raw)
            data[key], cur_list_key = parsed, (key if isinstance(parsed, list) else None)
    return data


def _extract_markdown_sections(body: str) -> Tuple[str, Tuple[str, ...]]:
    sections: Dict[str, List[str]] = {}
    cur_key: Optional[str] = None
    preamble: List[str] = []
    for line in body.splitlines():
        if (m := _HEADING_RE.match(line)):
            h = m.group(1).strip().lower()
            cur_key = "objective" if "objective" in h else ("hard_invariants" if "invariant" in h else f"other:{h}")
            sections.setdefault(cur_key, [])
        elif cur_key is None:
            preamble.append(line)
        else:
            sections[cur_key].append(line)
    objective = "\n".join(sections["objective"] if "objective" in sections else preamble).strip()
    invariants = [
        item for raw_ln in (sections.get("hard_invariants") or ())
        if raw_ln.strip() and (item := ((bm.group(1).strip() if (bm := _BULLET_RE.match(raw_ln)) else raw_ln.strip())))
    ]
    return objective, tuple(invariants)


def _fm_enum(fm: Dict[str, Any], key: str, valid: Sequence[str], default: str, *, require_str: bool = True) -> str:
    raw = fm.get(key)
    if raw is None or raw == "":
        return default
    if (require_str and not isinstance(raw, str)) or str(raw).strip() not in valid:
        raise BountyParseError(f"Frontmatter '{key}' must be one of {tuple(valid)}, got {raw!r}.")
    return str(raw).strip()


def _fm_int_opt(fm: Dict[str, Any], key: str, lo: int, hi: int, default: Optional[int] = None) -> Optional[int]:
    raw = fm.get(key)
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < lo or raw > hi:
        raise BountyParseError(f"Frontmatter '{key}' must be an integer between {lo} and {hi}, got {raw!r}.")
    return raw


def _fm_rel_paths(fm: Dict[str, Any], key: str, *, strip_dot_slash: bool = False, optional: bool = False) -> Optional[Tuple[str, ...]]:
    if key not in fm or fm[key] is None:
        return None if optional else ()
    raw = fm[key]
    if isinstance(raw, str):
        raw = [raw] if raw.strip() else []
    if not isinstance(raw, (list, tuple)):
        raise BountyParseError(f"Frontmatter '{key}' must be a list of relative path patterns.")
    cleaned = [re.sub(r"^\./+", "", x.strip()) if strip_dot_slash else x for x in raw if (not strip_dot_slash or (isinstance(x, str) and x.strip()))]
    try:
        return _validate_rel_paths(cleaned, field_name=key)
    except ManifestError as exc:
        raise BountyParseError(exc.message) from exc


def parse_bounty_markdown(text: str, file_path: Optional[pathlib.Path] = None) -> BountySpec:
    if not isinstance(text, str) or not text.strip():
        raise BountyParseError("Bounty markdown content is empty.")
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].strip() != "---":
        raise BountyParseError("Bounty markdown must begin with YAML frontmatter delimited by '---'.")
    end_idx = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end_idx is None:
        raise BountyParseError("Unterminated YAML frontmatter (missing closing '---').")

    fm = _parse_simple_yaml_frontmatter("\n".join(lines[1:end_idx]))
    if not isinstance(raw_id := fm.get("id"), str) or not raw_id.strip():
        raise BountyParseError("Frontmatter requires non-empty string 'id'.")
    bounty_id = sanitize_bounty_id(raw_id)
    if not isinstance(raw_mode := fm.get("mode"), str) or raw_mode.strip() not in VALID_MODES:
        raise BountyParseError(f"Frontmatter 'mode' must be one of {VALID_MODES}, got {raw_mode!r}.")
    mode = raw_mode.strip()
    max_strikes = _fm_int_opt(fm, "max_strikes", 1, MAX_BOUNTY_STRIKES, default=2)
    assert max_strikes is not None

    oracle_cmd: Optional[str] = None
    if (raw_o := fm.get("oracle_cmd")) is not None:
        if isinstance(raw_o, str) and raw_o.strip():
            oracle_cmd = raw_o.strip()
        elif raw_o != "":
            raise BountyParseError("Frontmatter 'oracle_cmd' must be a string.")

    depends_on: Tuple[str, ...] = ()
    if (raw_deps := fm.get("depends_on")) is not None:
        if isinstance(raw_deps, str):
            raw_deps = [raw_deps] if raw_deps.strip() else []
        if not isinstance(raw_deps, list):
            raise BountyParseError("Frontmatter 'depends_on' must be a list of bounty IDs.")
        clean_deps = []
        for dep in raw_deps:
            if not isinstance(dep, str) or not dep.strip():
                raise BountyParseError(f"Frontmatter 'depends_on' entries must be non-empty strings: {dep!r}")
            clean_deps.append(sanitize_bounty_id(dep))
        depends_on = tuple(dict.fromkeys(clean_deps))

    repo = ""
    if (raw_repo := fm.get("repo")) is not None:
        if not isinstance(raw_repo, str) or "\x00" in raw_repo:
            raise BountyParseError("Frontmatter 'repo' must be a valid string.")
        repo = raw_repo.strip()

    explicit_title = raw_t.strip()[:80] if isinstance(raw_t := fm.get("title"), str) and raw_t.strip() else ""
    objective, hard_invariants = _extract_markdown_sections("\n".join(lines[end_idx + 1 :]))
    if not objective:
        raise BountyParseError("Bounty markdown must contain a non-empty '## Objective' section.")

    raw_am = fm.get("auto_merge", False)
    if raw_am is None:
        raw_am = False
    if not isinstance(raw_am, bool):
        raise BountyError("invalid_boolean_field", f"Frontmatter 'auto_merge' must be a boolean (true or false), got {raw_am!r}.", status_code=400)

    raw_matter_code = fm["matter_code"] if "matter_code" in fm else fm.get("matterCode")
    matter_code = sanitize_matter_code(raw_matter_code)

    return BountySpec(
        id=bounty_id, mode=mode, max_strikes=max_strikes, objective=objective, hard_invariants=hard_invariants,
        oracle_cmd=oracle_cmd, protected_paths=_fm_rel_paths(fm, "protected_paths", optional=True),
        idle_timeout_sec=_fm_int_opt(fm, "idle_timeout_sec", 1, MAX_ALLOWED_TIMEOUT_SEC),
        max_timeout_sec=_fm_int_opt(fm, "max_timeout_sec", 1, MAX_ALLOWED_TIMEOUT_SEC),
        execution_backend=_fm_enum(fm, "execution_backend", VALID_EXECUTION_BACKENDS, "auto"),
        execution_policy=_fm_enum(fm, "execution_policy", VALID_EXECUTION_POLICIES, DEFAULT_EXECUTION_POLICY),
        title=explicit_title or _derive_title(objective, bounty_id), file_path=file_path, raw_markdown=normalized,
        parent_id=sanitize_bounty_id(str(fm["parent_id"])) if fm.get("parent_id") is not None and str(fm["parent_id"]).strip() else "",
        dag_id=sanitize_bounty_id(str(fm["dag_id"])) if fm.get("dag_id") is not None and str(fm["dag_id"]).strip() else "",
        depends_on=depends_on, dependency_policy=_fm_enum(fm, "dependency_policy", VALID_DEPENDENCY_POLICIES, "merged", require_str=False),
        auto_merge=raw_am,
        allowed_sensitive_paths=_fm_rel_paths(fm, "allowed_sensitive_paths") or (),
        isolation_mode=_fm_enum(fm, "isolation_mode", VALID_ISOLATION_MODES, "best_effort", require_str=False),
        repo=repo, touch_scope=_fm_rel_paths(fm, "touch_scope", strip_dot_slash=True) or (),
        sensitive_paths=_fm_rel_paths(fm, "sensitive_paths", strip_dot_slash=True) or (),
        matter_code=matter_code,
    )


def parse_bounty_file(path: Union[str, pathlib.Path]) -> BountySpec:
    p = pathlib.Path(path).expanduser().resolve()
    if not p.is_file():
        raise BountyParseError(f"Bounty file not found: {p}")
    try:
        return parse_bounty_markdown(p.read_text(encoding="utf-8"), file_path=p)
    except OSError as exc:
        raise BountyParseError(f"Unable to read bounty file {p}: {exc}") from exc


def render_bounty_markdown(spec: BountySpec) -> str:
    q = lambda s: json.dumps(s, ensure_ascii=False)
    fm = ["---", f"id: {spec.id}", f"mode: {spec.mode}", f"max_strikes: {spec.max_strikes}"]
    for cond, line in (
        (bool(spec.oracle_cmd), f"oracle_cmd: {q(spec.oracle_cmd or '')}"),
        (bool(spec.execution_backend and spec.execution_backend != "auto"), f"execution_backend: {spec.execution_backend}"),
        (bool(spec.execution_policy and spec.execution_policy != DEFAULT_EXECUTION_POLICY), f"execution_policy: {spec.execution_policy}"),
        (spec.idle_timeout_sec is not None, f"idle_timeout_sec: {spec.idle_timeout_sec}"),
        (spec.max_timeout_sec is not None, f"max_timeout_sec: {spec.max_timeout_sec}"),
        (bool(spec.parent_id), f"parent_id: {spec.parent_id}"),
        (bool(spec.dag_id), f"dag_id: {spec.dag_id}"),
        (bool(spec.dependency_policy and spec.dependency_policy != "merged"), f"dependency_policy: {spec.dependency_policy}"),
        (bool(spec.auto_merge), "auto_merge: true"),
        (bool(spec.repo), f"repo: {q(spec.repo)}"),
        (bool(spec.matter_code), f"matter_code: {spec.matter_code}"),
        (bool(spec.isolation_mode and spec.isolation_mode != "best_effort"), f"isolation_mode: {spec.isolation_mode}"),
    ):
        if cond:
            fm.append(line)
    if spec.protected_paths is not None:
        fm.extend(["protected_paths:", *(f"  - {q(r)}" for r in spec.protected_paths)] if spec.protected_paths else ["protected_paths: []"])
    for key, vals in (("depends_on", spec.depends_on), ("allowed_sensitive_paths", spec.allowed_sensitive_paths), ("touch_scope", spec.touch_scope), ("sensitive_paths", spec.sensitive_paths)):
        if vals:
            fm.extend([f"{key}:", *(f"  - {q(v)}" for v in vals)])
    fm.append("---")
    invs = [f"- {inv.strip()}" for inv in spec.hard_invariants] or ["- Preserve all protected paths and existing tests."]
    return "\n".join([*fm, "", "## Objective", spec.objective.strip(), "", "## Hard Invariants", *invs, ""])


def write_bounty_file(repo_root: pathlib.Path, spec: BountySpec) -> pathlib.Path:
    bdir = repo_root / ".bounties"
    bdir.mkdir(parents=True, exist_ok=True)
    target = bdir / f"{spec.id}.bounty.md"
    tmp = bdir / f".{spec.id}.bounty.md.tmp.{os.getpid()}"
    tmp.write_text(render_bounty_markdown(spec), encoding="utf-8")
    os.replace(str(tmp), str(target))
    return target.resolve()


@dataclass(frozen=True)
class GateReport:
    bounty_id: str
    strike: int
    stage: str
    passed: bool
    exit_code: int
    reason: str
    command: str
    duration_ms: int
    diagnostics: str
    created_at: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bountyId": self.bounty_id, "strike": self.strike, "stage": self.stage, "passed": self.passed,
            "exitCode": self.exit_code, "reason": self.reason, "command": self.command,
            "durationMs": self.duration_ms, "diagnostics": self.diagnostics, "createdAt": self.created_at,
        }
