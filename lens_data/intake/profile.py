"""Strict read-only loader and stdlib YAML subset parser for target project profiles.

Reads `{repo_root}/.backread.yaml` directly on every evaluation (or falls back to a
YAML block inside `{repo_root}/AGENTS.md`) without ever mutating target repositories.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from ..config_scanner import scan_workspaces
from ..errors import LensApiError

_MAX_PROFILE_BYTES = 256 * 1024
MAX_PROFILE_PROMPT_CHARS = 16_000
_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_FENCED_YAML_RE = re.compile(
    r"```(?:ya?ml|backread-profile)\s*\n(.*?)```",
    re.DOTALL | re.IGNORECASE,
)

_SCALAR_KEYS = ("project_id", "positioning")
_LIST_KEYS = (
    "stack_constraints",
    "architecture_redlines",
    "non_goals",
    "current_baseline",
)
_ALL_PROFILE_KEYS = frozenset((*_SCALAR_KEYS, *_LIST_KEYS, "pain_ledger"))


@dataclass(frozen=True)
class PainEntry:
    id: str
    summary: str

    def to_dict(self) -> Dict[str, str]:
        return {"id": self.id, "summary": self.summary}


@dataclass(frozen=True)
class TargetProfile:
    project_id: str
    repo_root_path: str
    source_file: str
    positioning: str
    stack_constraints: Tuple[str, ...]
    architecture_redlines: Tuple[str, ...]
    non_goals: Tuple[str, ...]
    current_baseline: Tuple[str, ...]
    pain_ledger: Tuple[PainEntry, ...]
    profile_hash: str
    canonical_yaml: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "project_id": self.project_id,
            "repo_root_path": self.repo_root_path,
            "source_file": self.source_file,
            "positioning": self.positioning,
            "stack_constraints": list(self.stack_constraints),
            "architecture_redlines": list(self.architecture_redlines),
            "non_goals": list(self.non_goals),
            "current_baseline": list(self.current_baseline),
            "pain_ledger": [p.to_dict() for p in self.pain_ledger],
            "profile_hash": self.profile_hash,
            "canonical_yaml": self.canonical_yaml,
        }


def _strip_yaml_comment(line: str) -> str:
    """Strip inline `# ...` comments outside single or double quotes."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double and ch == "\\":
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    return line.rstrip()


def _unquote_scalar(raw: str) -> str:
    s = raw.strip()
    if not s:
        return ""
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            decoded = json.loads(s)
            if isinstance(decoded, str):
                return decoded
        except json.JSONDecodeError:
            return s[1:-1]
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    return s


def _split_flow_items(inner: str) -> List[str]:
    items: List[str] = []
    buf: List[str] = []
    in_single = False
    in_double = False
    escaped = False
    depth = 0
    for ch in inner:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if in_double and ch == "\\":
            buf.append(ch)
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
        elif not in_single and not in_double and ch in "[{":
            depth += 1
            buf.append(ch)
        elif not in_single and not in_double and ch in "]}":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == "," and not in_single and not in_double and depth == 0:
            item = "".join(buf).strip()
            if item:
                items.append(item)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _parse_flow_mapping(raw: str) -> Dict[str, str]:
    s = raw.strip()
    if not (s.startswith("{") and s.endswith("}")):
        raise ValueError(f"Expected YAML flow mapping, got: {raw!r}")
    out: Dict[str, str] = {}
    for pair in _split_flow_items(s[1:-1]):
        if ":" not in pair:
            continue
        k, v = pair.split(":", 1)
        key = _unquote_scalar(k)
        if key:
            out[key] = _unquote_scalar(v)
    return out


def _collect_block_scalar(lines: Sequence[str], start_idx: int, parent_indent: int, style: str) -> Tuple[str, int]:
    collected: List[str] = []
    block_indent: Optional[int] = None
    idx = start_idx
    while idx < len(lines):
        raw_line = lines[idx]
        if not raw_line.strip():
            collected.append("")
            idx += 1
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent <= parent_indent:
            break
        if block_indent is None:
            block_indent = indent
        collected.append(raw_line[min(indent, block_indent) :])
        idx += 1
    while collected and collected[-1] == "":
        collected.pop()
    if style.startswith(">"):
        text = " ".join(part.strip() for part in collected if part.strip())
    else:
        text = "\n".join(collected)
    return text.strip(), idx


def parse_backread_yaml(text: str) -> Dict[str, Any]:
    """Parse the `.backread.yaml` target profile schema using Python stdlib only."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    data: Dict[str, Any] = {}
    idx = 0
    n = len(lines)

    while idx < n:
        raw_line = lines[idx]
        if raw_line.strip() in ("---", "..."):
            idx += 1
            continue
        cleaned = _strip_yaml_comment(raw_line)
        if not cleaned.strip():
            idx += 1
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        if indent != 0:
            raise ValueError(f"Unexpected indentation on line {idx + 1}: {raw_line!r}")
        if ":" not in cleaned:
            raise ValueError(f"Expected 'key: value' on line {idx + 1}: {raw_line!r}")
        key_part, val_part = cleaned.split(":", 1)
        key = _unquote_scalar(key_part)
        val = val_part.strip()
        idx += 1

        if key in _SCALAR_KEYS:
            if val in ("|", "|-", "|+", ">", ">-", ">+"):
                block_val, idx = _collect_block_scalar(lines, idx, 0, val)
                data[key] = block_val
            else:
                data[key] = _unquote_scalar(val)
            continue

        if key in _LIST_KEYS:
            if val:
                if val.startswith("[") and val.endswith("]"):
                    data[key] = [_unquote_scalar(it) for it in _split_flow_items(val[1:-1]) if _unquote_scalar(it)]
                    continue
                raise ValueError(
                    f"Field '{key}' must be a YAML list (use '- item' lines or '[...]'), got inline scalar: {val!r}"
                )
            items: List[str] = []
            while idx < n:
                sub_raw = lines[idx]
                sub_clean = _strip_yaml_comment(sub_raw)
                if not sub_clean.strip():
                    idx += 1
                    continue
                sub_indent = len(sub_clean) - len(sub_clean.lstrip(" "))
                stripped = sub_clean.lstrip(" ")
                if sub_indent == 0 and not stripped.startswith("-"):
                    break
                if stripped.startswith("- "):
                    item_val = stripped[2:].strip()
                    idx += 1
                    if item_val in ("|", "|-", "|+", ">", ">-", ">+"):
                        block_val, idx = _collect_block_scalar(lines, idx, sub_indent, item_val)
                        if block_val:
                            items.append(block_val)
                    else:
                        unq = _unquote_scalar(item_val)
                        # Support wrapped continuation lines indented past `- `
                        cont_parts = [unq] if unq else []
                        while idx < n:
                            cont_clean = _strip_yaml_comment(lines[idx])
                            if not cont_clean.strip():
                                idx += 1
                                continue
                            cont_indent = len(cont_clean) - len(cont_clean.lstrip(" "))
                            cont_stripped = cont_clean.lstrip(" ")
                            if cont_indent <= sub_indent or cont_stripped.startswith("- "):
                                break
                            cont_parts.append(_unquote_scalar(cont_stripped))
                            idx += 1
                        joined = " ".join(p for p in cont_parts if p).strip()
                        if joined:
                            items.append(joined)
                elif stripped == "-":
                    idx += 1
                else:
                    break
            data[key] = items
            continue

        if key == "pain_ledger":
            if val:
                if val == "[]":
                    data[key] = []
                    continue
                raise ValueError(
                    f"Field 'pain_ledger' must be a YAML list of {{id, summary}} entries, got inline value: {val!r}"
                )
            pains: List[Dict[str, str]] = []
            while idx < n:
                sub_raw = lines[idx]
                sub_clean = _strip_yaml_comment(sub_raw)
                if not sub_clean.strip():
                    idx += 1
                    continue
                sub_indent = len(sub_clean) - len(sub_clean.lstrip(" "))
                stripped = sub_clean.lstrip(" ")
                if sub_indent == 0 and not stripped.startswith("-"):
                    break
                if not stripped.startswith("-"):
                    break
                after_dash = stripped[1:].strip()
                entry: Dict[str, str] = {}
                idx += 1
                if after_dash.startswith("{") and after_dash.endswith("}"):
                    entry.update(_parse_flow_mapping(after_dash))
                elif ":" in after_dash:
                    ek, ev = after_dash.split(":", 1)
                    ek_clean = _unquote_scalar(ek)
                    ev_raw = ev.strip()
                    if ev_raw in ("|", "|-", "|+", ">", ">-", ">+"):
                        ev_val, idx = _collect_block_scalar(lines, idx, sub_indent + 2, ev_raw)
                    else:
                        ev_val = _unquote_scalar(ev_raw)
                    if ek_clean:
                        entry[ek_clean] = ev_val
                while idx < n:
                    f_raw = lines[idx]
                    f_clean = _strip_yaml_comment(f_raw)
                    if not f_clean.strip():
                        idx += 1
                        continue
                    f_indent = len(f_clean) - len(f_clean.lstrip(" "))
                    f_stripped = f_clean.lstrip(" ")
                    if f_indent <= sub_indent or f_stripped.startswith("- "):
                        break
                    if ":" in f_stripped:
                        fk, fv = f_stripped.split(":", 1)
                        fk_clean = _unquote_scalar(fk)
                        fv_raw = fv.strip()
                        idx += 1
                        if fv_raw in ("|", "|-", "|+", ">", ">-", ">+"):
                            fv_val, idx = _collect_block_scalar(lines, idx, f_indent, fv_raw)
                        else:
                            fv_val = _unquote_scalar(fv_raw)
                        if fk_clean:
                            entry[fk_clean] = fv_val
                    else:
                        idx += 1
                if entry:
                    pains.append(entry)
            data[key] = pains
            continue

        # Ignore unknown top-level keys cleanly, skipping any indented children
        while idx < n:
            sub_clean = _strip_yaml_comment(lines[idx])
            if not sub_clean.strip():
                idx += 1
                continue
            if len(sub_clean) - len(sub_clean.lstrip(" ")) == 0:
                break
            idx += 1

    return data


def _yaml_quote(value: str) -> str:
    s = str(value or "").strip()
    if not s:
        return '""'
    needs_quote = (
        "\n" in s
        or s[0] in ("-", "?", ":", "[", "]", "{", "}", "#", "&", "*", "!", "|", ">", "'", '"', "%", "@", "`")
        or ": " in s
        or " #" in s
        or s.lower() in ("true", "false", "null", "yes", "no", "on", "off")
    )
    return json.dumps(s, ensure_ascii=False) if needs_quote else s


def render_profile_yaml(profile_data: Mapping[str, Any]) -> str:
    lines: List[str] = [
        f"project_id: {_yaml_quote(str(profile_data.get('project_id') or ''))}",
        f"positioning: {_yaml_quote(str(profile_data.get('positioning') or ''))}",
    ]
    for key in _LIST_KEYS:
        vals = [str(v).strip() for v in (profile_data.get(key) or []) if str(v).strip()]
        if not vals:
            lines.append(f"{key}: []")
        else:
            lines.append(f"{key}:")
            for item in vals:
                lines.append(f"  - {_yaml_quote(item)}")
    pains = profile_data.get("pain_ledger") or []
    if not pains:
        lines.append("pain_ledger: []")
    else:
        lines.append("pain_ledger:")
        for p in pains:
            pid = str(p.get("id") if isinstance(p, Mapping) else getattr(p, "id", "")).strip()
            summary = str(p.get("summary") if isinstance(p, Mapping) else getattr(p, "summary", "")).strip()
            lines.append(f"  - id: {_yaml_quote(pid)}")
            lines.append(f"    summary: {_yaml_quote(summary)}")
    return "\n".join(lines) + "\n"


def _compute_profile_hash(canonical_dict: Mapping[str, Any]) -> str:
    encoded = json.dumps(canonical_dict, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _build_target_profile(raw: Mapping[str, Any], *, repo_root_path: str, source_file: str) -> TargetProfile:
    project_id = str(raw.get("project_id") or "").strip()
    if not project_id or not _PROJECT_ID_RE.match(project_id):
        raise LensApiError(
            "invalid_project_profile",
            f"Profile in {source_file} must define a valid 'project_id' (alphanumeric, '.', '_', '-').",
            status_code=400,
        )
    positioning = str(raw.get("positioning") or "").strip()
    if not positioning:
        raise LensApiError(
            "invalid_project_profile",
            f"Profile in {source_file} must define a non-empty 'positioning'.",
            status_code=400,
        )

    def _clean_list(key: str) -> Tuple[str, ...]:
        val = raw.get(key)
        if val is None:
            return ()
        if not isinstance(val, list):
            raise LensApiError(
                "invalid_project_profile",
                f"Profile field '{key}' in {source_file} must be a list of strings.",
                status_code=400,
            )
        return tuple(str(x).strip() for x in val if isinstance(x, str) and x.strip())

    stack_constraints = _clean_list("stack_constraints")
    architecture_redlines = _clean_list("architecture_redlines")
    non_goals = _clean_list("non_goals")
    current_baseline = _clean_list("current_baseline")

    raw_pains = raw.get("pain_ledger")
    pains: List[PainEntry] = []
    if raw_pains is not None:
        if not isinstance(raw_pains, list):
            raise LensApiError(
                "invalid_project_profile",
                f"Profile field 'pain_ledger' in {source_file} must be a list of {{id, summary}} objects.",
                status_code=400,
            )
        seen_ids = set()
        for item in raw_pains:
            if not isinstance(item, Mapping):
                continue
            pid = str(item.get("id") or "").strip()
            summary = str(item.get("summary") or "").strip()
            if not pid or not summary:
                continue
            if pid in seen_ids:
                continue
            seen_ids.add(pid)
            pains.append(PainEntry(id=pid, summary=summary))

    canonical_dict: Dict[str, Any] = {
        "project_id": project_id,
        "positioning": positioning,
        "stack_constraints": list(stack_constraints),
        "architecture_redlines": list(architecture_redlines),
        "non_goals": list(non_goals),
        "current_baseline": list(current_baseline),
        "pain_ledger": [p.to_dict() for p in pains],
    }
    canonical_yaml = render_profile_yaml(canonical_dict)
    if len(canonical_yaml) > MAX_PROFILE_PROMPT_CHARS:
        raise LensApiError(
            "profile_exceeds_prompt_budget",
            f"Profile in {source_file} renders to {len(canonical_yaml)} chars (max {MAX_PROFILE_PROMPT_CHARS}); "
            "shorten the profile so architecture_redlines and pain_ledger are never silently truncated.",
            status_code=400,
        )
    return TargetProfile(
        project_id=project_id,
        repo_root_path=repo_root_path,
        source_file=source_file,
        positioning=positioning,
        stack_constraints=stack_constraints,
        architecture_redlines=architecture_redlines,
        non_goals=non_goals,
        current_baseline=current_baseline,
        pain_ledger=tuple(pains),
        profile_hash=_compute_profile_hash(canonical_dict),
        canonical_yaml=canonical_yaml,
    )


def _extract_profile_from_agents_md(text: str) -> Optional[str]:
    """Find a fenced YAML block inside AGENTS.md containing `project_id:` and `positioning:`."""
    for match in _FENCED_YAML_RE.finditer(text):
        block = match.group(1)
        if re.search(r"^\s*project_id\s*:", block, re.MULTILINE) and re.search(
            r"^\s*positioning\s*:", block, re.MULTILINE
        ):
            return block
    return None


def _read_bounded_file(path: pathlib.Path) -> str:
    try:
        st = path.stat()
    except OSError as exc:
        raise LensApiError("profile_read_error", f"Cannot stat profile file {path}: {exc}", status_code=400) from exc
    if st.st_size > _MAX_PROFILE_BYTES:
        raise LensApiError(
            "profile_too_large",
            f"Profile file {path.name} exceeds {_MAX_PROFILE_BYTES} bytes.",
            status_code=400,
        )
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise LensApiError("profile_read_error", f"Cannot read profile file {path}: {exc}", status_code=400) from exc


def load_target_profile(repo_root: Union[str, pathlib.Path]) -> TargetProfile:
    """Live read-only load of `{repo_root}/.backread.yaml` (or `AGENTS.md` YAML section)."""
    raw_root = pathlib.Path(str(repo_root)).expanduser()
    if not raw_root.exists() or not raw_root.is_dir():
        raise LensApiError(
            "repo_not_found",
            f"Target project directory does not exist: {repo_root}",
            status_code=400,
        )
    real_root = pathlib.Path(os.path.realpath(str(raw_root)))

    yaml_path = real_root / ".backread.yaml"
    if yaml_path.is_file():
        text = _read_bounded_file(yaml_path)
        try:
            parsed = parse_backread_yaml(text)
        except ValueError as exc:
            raise LensApiError(
                "invalid_project_profile",
                f"Failed to parse {yaml_path.name}: {exc}",
                status_code=400,
            ) from exc
        return _build_target_profile(parsed, repo_root_path=str(real_root), source_file=".backread.yaml")

    agents_path = real_root / "AGENTS.md"
    if agents_path.is_file():
        text = _read_bounded_file(agents_path)
        yaml_block = _extract_profile_from_agents_md(text)
        if yaml_block is not None:
            try:
                parsed = parse_backread_yaml(yaml_block)
            except ValueError as exc:
                raise LensApiError(
                    "invalid_project_profile",
                    f"Failed to parse backread profile block in AGENTS.md: {exc}",
                    status_code=400,
                ) from exc
            return _build_target_profile(parsed, repo_root_path=str(real_root), source_file="AGENTS.md")

    raise LensApiError(
        "profile_not_found",
        f"No .backread.yaml or AGENTS.md profile block found in {real_root}.",
        status_code=404,
    )


def discover_workspace_profiles(
    home_dir: pathlib.Path,
    code_root: pathlib.Path,
    gemini_dir: pathlib.Path,
    extra_paths: Optional[Sequence[pathlib.Path]] = None,
) -> List[Dict[str, Any]]:
    """Scan local workspaces read-only and report which repos carry a live target profile."""
    workspaces = scan_workspaces(home_dir, code_root, gemini_dir, extra_paths=extra_paths)
    results: List[Dict[str, Any]] = []
    seen_roots = set()
    for ws in workspaces:
        full_path = str(ws.get("fullPath") or "").strip()
        if not full_path:
            continue
        real_root = os.path.realpath(full_path)
        if real_root in seen_roots:
            continue
        seen_roots.add(real_root)
        entry: Dict[str, Any] = {
            "workspaceName": str(ws.get("label") or ws.get("id") or pathlib.Path(real_root).name),
            "repoRootPath": real_root,
            "hasProfile": False,
            "sourceFile": None,
            "projectId": None,
            "positioning": None,
            "profileHash": None,
            "painCount": 0,
            "profileError": None,
        }
        try:
            prof = load_target_profile(real_root)
            entry.update({
                "hasProfile": True,
                "sourceFile": prof.source_file,
                "projectId": prof.project_id,
                "positioning": prof.positioning,
                "profileHash": prof.profile_hash,
                "painCount": len(prof.pain_ledger),
            })
        except LensApiError as exc:
            if exc.code != "profile_not_found":
                entry["profileError"] = exc.message
        results.append(entry)
    return results
