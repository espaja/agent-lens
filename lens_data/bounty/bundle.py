"""Bounty Bundle / Plan protocol parser, pre-flight risk & conflict analyzer, and multi-repo batch importer."""

from __future__ import annotations

import json
import os
import pathlib
import re
from collections import defaultdict, deque
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

from .circuit_breaker import _CONTEXTUAL_SENSITIVE_RULES, _CRITICAL_SENSITIVE_PATTERNS, _path_matches_pattern, _strip_negated_clauses
from .dag import _detect_cycle, topological_order
from .ledger import BountyLedger
from .models import (
    BountyError,
    BountyParseError,
    BountySpec,
    DEFAULT_EXECUTION_POLICY,
    DependencyCycleError,
    ManifestError,
    MAX_BOUNTY_STRIKES,
    VALID_DEPENDENCY_POLICIES,
    VALID_EXECUTION_BACKENDS,
    VALID_EXECUTION_POLICIES,
    VALID_ISOLATION_MODES,
    VALID_MODES,
    _derive_title,
    _validate_rel_paths,
    compute_repo_hash,
    generate_bounty_id,
    load_manifest,
    parse_bounty_file,
    parse_bounty_markdown,
    resolve_agent_lens_home,
    resolve_repo_root,
    sanitize_bounty_id,
    sanitize_matter_code,
)

BUNDLE_PROTOCOL_VERSION = 1

_FENCE_BLOCK_RE = re.compile(r"```(?:bounty|bounty-md|markdown|md)?\s*\n(---\n.*?)```", re.DOTALL | re.IGNORECASE)
_BOUNTY_LINK_RE = re.compile(r"(?:\]\(([^)\s]+\.bounty\.md)\)|`([^`\s]+\.bounty\.md)`|(?<![A-Za-z0-9._/-])([A-Za-z0-9._/-]+\.bounty\.md))")
_EXPLICIT_SEPARATOR_RE = re.compile(r"^\s*(?:={3,}|<!--\s*bounty\s*-->)\s*$", re.IGNORECASE)
_YAML_KEY_LINE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*\s*:")
_OBJECTIVE_BACKTICK_PATH_RE = re.compile(r"`([A-Za-z0-9._*/-]+(?:/[A-Za-z0-9._*/-]+)+|\.[Ee][Nn][Vv](?:\.[A-Za-z0-9_-]+)*|[A-Za-z0-9._-]+\.(?:md|py|ts|tsx|json|yml|yaml|sh|env|sql|pem|key))`")
_OBJECTIVE_BARE_PATH_RE = re.compile(r"(?<![A-Za-z0-9._/:-])((?:\.harness|\.agents|\.github|tests|migrations|scripts|lens_data|web)/[A-Za-z0-9._*/-]+)")
_OBJECTIVE_SENSITIVE_FILE_RE = re.compile(r"(?<![A-Za-z0-9._/:-])(\.env(?:\.[A-Za-z0-9_-]+)*|credentials\.json|id_rsa(?:\.pub)?|id_ed25519(?:\.pub)?)(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_-])", re.IGNORECASE)
_NEGATED_PATH_CLAUSE_RE = re.compile(
    r"\b(?:do\s+not|don['’]t|does\s+not|doesn['’]t|never|avoid|must\s+not|mustn['’]t|"
    r"should\s+not|shouldn['’]t|cannot|can['’]t|without\s+(?:modifying|touching|changing|editing|altering)|"
    r"no\s+(?:changes?|modifications?|edits?)\s+to)\b(?:(?!(?:\.(?:\s|$)|[;!\n]|,\s*(?:but|instead|only|however)\b)).)*",
    re.IGNORECASE,
)
_WILDCARD_CHARS = ("*", "?", "[")
_HARNESS_GUARD_PREFIXES = (".harness", ".agents/hooks.json")


def _norm_rel_pattern(raw: str) -> str:
    return re.sub(r"/{2,}", "/", re.sub(r"^\./+", "", str(raw or "").strip().replace("\\", "/")))


def _split_wildcard_prefix(pattern: str) -> Tuple[str, str]:
    parts = [p for p in pattern.strip("/").split("/") if p]
    lit: List[str] = []
    for idx, seg in enumerate(parts):
        if any(ch in seg for ch in _WILDCARD_CHARS):
            return "/".join(lit), "/".join(parts[idx:])
        lit.append(seg)
    return "/".join(lit), ""


def _is_dir_like(raw_pattern: str, norm_pattern: str) -> bool:
    if raw_pattern.endswith("/") or norm_pattern.endswith("/**"):
        return True
    base = norm_pattern.rsplit("/", 1)[-1]
    return not any(ch in base for ch in _WILDCARD_CHARS) and "." not in base.lstrip(".")


def _leaf_extension(leaf: str) -> Optional[str]:
    if not leaf or leaf in (".", "..", "*", "**") or (leaf.startswith(".") and "." not in leaf[1:]):
        return None
    m = re.search(r"\.([A-Za-z0-9_-]+)$", leaf)
    return m.group(1).lower() if m and not any(ch in m.group(1) for ch in _WILDCARD_CHARS) else None


def _segment_glob_to_regex(seg: str) -> str:
    out, i, n = [], 0, len(seg)
    while i < n:
        ch = seg[i]
        if ch == "*":
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        elif ch == "[" and (j := seg.find("]", i + 1)) != -1:
            inner = seg[i + 1 : j]
            out.append(f"[^{inner[1:]}]" if inner.startswith("!") else f"[{inner}]")
            i = j
        else:
            out.append(re.escape(ch))
        i += 1
    return "".join(out)


def _glob_matches_path(path: str, pattern: str) -> bool:
    if any(ch in path for ch in _WILDCARD_CHARS):
        return False
    parts = [p for p in pattern.strip("/").split("/") if p]
    if not parts:
        return not path
    rx = ["^"]
    for idx, seg in enumerate(parts):
        if seg == "**":
            if idx + 1 < len(parts):
                rx.append("(?:[^/]+/)*")
            elif rx[-1] == "/":
                rx.pop()
                rx.append("(?:/.*)?")
            else:
                rx.append(".*")
        else:
            rx.append(_segment_glob_to_regex(seg))
            if idx + 1 < len(parts):
                rx.append("/")
    rx.append("$")
    return bool(re.match("".join(rx), path))


def _segment_patterns_overlap(a: str, b: str) -> bool:
    sa_list, sb_list = [s for s in a.split("/") if s], [s for s in b.split("/") if s]
    if len(sa_list) != len(sb_list):
        return False
    for sa, sb in zip(sa_list, sb_list):
        if sa == sb or sa == "*" or sb == "*":
            continue
        wa, wb = any(c in sa for c in _WILDCARD_CHARS), any(c in sb for c in _WILDCARD_CHARS)
        if not wa and not wb:
            return False
        if wa and not wb:
            if not re.match(f"^{_segment_glob_to_regex(sa)}$", sb):
                return False
        elif wb and not wa:
            if not re.match(f"^{_segment_glob_to_regex(sb)}$", sa):
                return False
        else:
            ea, eb = _leaf_extension(sa), _leaf_extension(sb)
            if ea and eb and ea != eb:
                return False
    return True


def paths_overlap(pat_a: str, pat_b: str) -> bool:
    raw_a, raw_b = str(pat_a or "").strip().replace("\\", "/"), str(pat_b or "").strip().replace("\\", "/")
    a, b = _norm_rel_pattern(raw_a).rstrip("/"), _norm_rel_pattern(raw_b).rstrip("/")
    if not a or not b:
        return False
    if a == b:
        return True
    wa, wb = any(ch in a for ch in _WILDCARD_CHARS), any(ch in b for ch in _WILDCARD_CHARS)
    if (wa and not wb and _glob_matches_path(b, a)) or (wb and not wa and _glob_matches_path(a, b)):
        return True
    if (not wa and _is_dir_like(raw_a, a) and (b == a or b.startswith(a + "/"))) or (not wb and _is_dir_like(raw_b, b) and (a == b or a.startswith(b + "/"))):
        return True
    if not wa and not wb:
        return False

    pref_a, rem_a = _split_wildcard_prefix(a)
    pref_b, rem_b = _split_wildcard_prefix(b)

    def _ext_conflict() -> bool:
        if a.endswith("/**") or b.endswith("/**") or (not wa and _is_dir_like(raw_a, a)) or (not wb and _is_dir_like(raw_b, b)):
            return False
        ea, eb = _leaf_extension(a.rsplit("/", 1)[-1]), _leaf_extension(b.rsplit("/", 1)[-1])
        return bool(ea and eb and ea != eb)

    if pref_a and pref_b and pref_a != pref_b:
        if pref_a.startswith(pref_b + "/"):
            if not rem_b:
                return _is_dir_like(raw_b, b)
            if "**" in rem_b:
                return _glob_matches_path(a, b) if (not wa and not _is_dir_like(raw_a, a)) else not _ext_conflict()
            return _glob_matches_path(a, b) if not wa else _segment_patterns_overlap(a, b)
        if pref_b.startswith(pref_a + "/"):
            if not rem_a:
                return _is_dir_like(raw_a, a)
            if "**" in rem_a:
                return _glob_matches_path(b, a) if (not wb and not _is_dir_like(raw_b, b)) else not _ext_conflict()
            return _glob_matches_path(b, a) if not wb else _segment_patterns_overlap(a, b)
        return False

    if "**" in rem_a or "**" in rem_b:
        if "**" in rem_a and not wb and not _is_dir_like(raw_b, b):
            return _glob_matches_path(b, a)
        if "**" in rem_b and not wa and not _is_dir_like(raw_a, a):
            return _glob_matches_path(a, b)
        return not _ext_conflict()
    return _segment_patterns_overlap(a, b)


def _clean_rel_list(raw: Any, *, field_name: str) -> Tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        items = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    elif isinstance(raw, (list, tuple)):
        items = [str(x).strip() for x in raw if isinstance(x, str) and str(x).strip()]
    else:
        raise BountyParseError(f"Field '{field_name}' must be a list of relative paths.")
    cleaned = [re.sub(r"^\./+", "", item) for item in items if item]
    if not cleaned:
        return ()
    try:
        return _validate_rel_paths(cleaned, field_name=field_name)
    except ManifestError as exc:
        raise BountyParseError(exc.message) from exc


def _pick(m: Mapping[str, Any], camel: str, snake: str, default: Any = None) -> Any:
    return m[camel] if camel in m else m.get(snake, default)


def _parse_json_task(raw_task: Mapping[str, Any], *, default_repo: str = "", idx: int = 1) -> BountySpec:
    if not isinstance(raw_task, Mapping):
        raise BountyParseError(f"Bundle task #{idx} must be a JSON object.")
    raw_mode = str(raw_task.get("mode") or "deliver").strip().lower()
    if raw_mode not in VALID_MODES:
        raise BountyParseError(f"Bundle task #{idx}: 'mode' must be one of {VALID_MODES}, got {raw_mode!r}.")
    objective = str(raw_task.get("objective") or "").strip()
    if not objective:
        raise BountyParseError(f"Bundle task #{idx}: 'objective' is required and cannot be empty.")
    bounty_id = sanitize_bounty_id(raw_id) if (raw_id := str(raw_task.get("id") or "").strip()) else generate_bounty_id(raw_mode, objective)
    raw_ms = _pick(raw_task, "maxStrikes", "max_strikes", 2)
    if isinstance(raw_ms, bool) or not isinstance(raw_ms, int) or raw_ms < 1 or raw_ms > MAX_BOUNTY_STRIKES:
        raise BountyParseError(f"Bundle task '{bounty_id}': 'max_strikes' must be an integer between 1 and {MAX_BOUNTY_STRIKES}.")

    raw_inv = _pick(raw_task, "hardInvariants", "hard_invariants", [])
    if isinstance(raw_inv, str):
        hard_invariants = tuple(ln.strip() for ln in raw_inv.splitlines() if ln.strip())
    elif isinstance(raw_inv, (list, tuple)):
        hard_invariants = tuple(str(x).strip() for x in raw_inv if str(x).strip())
    else:
        raise BountyParseError(f"Bundle task '{bounty_id}': 'hard_invariants' must be a list of strings.")

    raw_deps = _pick(raw_task, "dependsOn", "depends_on", []) or []
    if isinstance(raw_deps, str):
        raw_deps = [raw_deps] if raw_deps.strip() else []
    if not isinstance(raw_deps, (list, tuple)):
        raise BountyParseError(f"Bundle task '{bounty_id}': 'depends_on' must be a list of bounty IDs.")
    depends_on = tuple(dict.fromkeys(sanitize_bounty_id(str(d)) for d in raw_deps if str(d).strip()))

    raw_repo = str(raw_task.get("repo") or raw_task.get("repoPath") or default_repo or "").strip()
    if "\x00" in raw_repo:
        raise BountyParseError(f"Bundle task '{bounty_id}': 'repo' cannot contain null bytes.")

    def _enum(camel: str, snake: str, valid: Sequence[str], default: str) -> str:
        val = str(_pick(raw_task, camel, snake, default) or default).strip() or default
        if val not in valid:
            raise BountyParseError(f"Bundle task '{bounty_id}': '{snake}' must be one of {tuple(valid)}.")
        return val

    raw_pp = _pick(raw_task, "protectedPaths", "protected_paths")
    raw_oracle = _pick(raw_task, "oracleCmd", "oracle_cmd")
    raw_am = _pick(raw_task, "autoMerge", "auto_merge", False)
    if raw_am is None:
        raw_am = False
    if not isinstance(raw_am, bool):
        raise BountyError(
            "invalid_boolean_field",
            f"Bundle task '{bounty_id}': 'autoMerge' must be a JSON boolean (true or false).",
            status_code=400,
        )
    matter_code = sanitize_matter_code(_pick(raw_task, "matterCode", "matter_code", ""))
    return BountySpec(
        id=bounty_id, mode=raw_mode, max_strikes=raw_ms, objective=objective, hard_invariants=hard_invariants,
        oracle_cmd=raw_oracle.strip() if isinstance(raw_oracle, str) and raw_oracle.strip() else None,
        protected_paths=_clean_rel_list(raw_pp, field_name="protected_paths") if raw_pp is not None else None,
        execution_backend=_enum("executionBackend", "execution_backend", VALID_EXECUTION_BACKENDS, "auto"),
        execution_policy=_enum("executionPolicy", "execution_policy", VALID_EXECUTION_POLICIES, DEFAULT_EXECUTION_POLICY),
        title=(str(raw_task.get("title") or "").strip()[:80] or _derive_title(objective, bounty_id)),
        depends_on=depends_on, dependency_policy=_enum("dependencyPolicy", "dependency_policy", VALID_DEPENDENCY_POLICIES, "merged"),
        auto_merge=raw_am,
        allowed_sensitive_paths=_clean_rel_list(_pick(raw_task, "allowedSensitivePaths", "allowed_sensitive_paths"), field_name="allowed_sensitive_paths"),
        isolation_mode=_enum("isolationMode", "isolation_mode", VALID_ISOLATION_MODES, "best_effort"),
        repo=raw_repo,
        touch_scope=_clean_rel_list(_pick(raw_task, "touchScope", "touch_scope"), field_name="touch_scope"),
        sensitive_paths=_clean_rel_list(_pick(raw_task, "sensitivePaths", "sensitive_paths"), field_name="sensitive_paths"),
        matter_code=matter_code,
    )


def _looks_like_frontmatter_start(lines: Sequence[str], start_idx: int) -> bool:
    if start_idx >= len(lines) or lines[start_idx].strip() != "---":
        return False
    saw_kv = False
    for idx in range(start_idx + 1, min(len(lines), start_idx + 80)):
        ln = lines[idx].strip()
        if ln == "---":
            return saw_kv
        if not ln or ln.startswith(("#", "- ")):
            continue
        if _YAML_KEY_LINE_RE.match(ln):
            saw_kv = True
        else:
            return False
    return False


def _split_markdown_bounty_blocks(text: str) -> Tuple[str, List[str]]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    bundle_title = ""
    for line in normalized.splitlines():
        if (st := line.strip()).startswith("# "):
            bundle_title = st[2:].strip()[:80]
            break
        if st == "---":
            break
    if (fenced := [m.group(1).strip() for m in _FENCE_BLOCK_RE.finditer(normalized) if _looks_like_frontmatter_start(m.group(1).strip().splitlines(), 0)]):
        return bundle_title, fenced

    lines = normalized.split("\n")
    if any(_EXPLICIT_SEPARATOR_RE.match(ln) for ln in lines):
        chunks: List[List[str]] = [[]]
        for ln in lines:
            chunks.append([]) if _EXPLICIT_SEPARATOR_RE.match(ln) else chunks[-1].append(ln)
        blocks = [
            blk for ch in chunks
            if (si := next((i for i in range(len(ch)) if _looks_like_frontmatter_start(ch, i)), None)) is not None
            and (blk := "\n".join(ch[si:]).strip())
        ]
        if blocks:
            return bundle_title, blocks

    starts, idx = [], 0
    while idx < len(lines):
        if _looks_like_frontmatter_start(lines, idx):
            starts.append(idx)
            idx += 1
            while idx < len(lines) and lines[idx].strip() != "---":
                idx += 1
        idx += 1
    blocks = []
    for pos, st_idx in enumerate(starts):
        sl = list(lines[st_idx : (starts[pos + 1] if pos + 1 < len(starts) else len(lines))])
        while sl and not sl[-1].strip():
            sl.pop()
        if pos + 1 < len(starts) and sl and re.match(r"^\s*#{1,3}\s+", sl[-1]):
            sl.pop()
        if (blk := "\n".join(sl).strip()):
            blocks.append(blk)
    return bundle_title, blocks


def _resolve_index_bounty_links(text: str, source_dir: Optional[pathlib.Path]) -> List[pathlib.Path]:
    if source_dir is None:
        return []
    try:
        repo_root: Optional[pathlib.Path] = resolve_repo_root(source_dir)
    except BountyError:
        repo_root = None
    found, seen = [], set()
    for m in _BOUNTY_LINK_RE.finditer(text):
        rel = next((g for g in m.groups() if g), "").strip()
        if not rel or rel.startswith(("http://", "https://")):
            continue
        cands = [source_dir / rel] + ([repo_root / rel, repo_root / ".bounties" / pathlib.Path(rel).name] if repo_root else [])
        for cand in cands:
            try:
                res = cand.expanduser().resolve()
            except OSError:
                continue
            if res.is_file():
                if str(res) not in seen:
                    seen.add(str(res))
                    found.append(res)
                break
    return found


def parse_bounty_bundle(content: str, *, format_hint: str = "auto", source_dir: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    if not isinstance(content, str) or not (stripped := content.strip()):
        raise BountyParseError("Bundle content is empty. Paste a Markdown Bounty Bundle or JSON plan.")
    fmt = (format_hint or "auto").strip().lower()
    if fmt == "auto":
        fmt = "json" if stripped[0] in ("{", "[") else "markdown"

    if fmt == "json":
        try:
            raw = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise BountyParseError(f"Invalid JSON bundle: {exc}") from exc
        bundle_id, bundle_title, default_repo = "", "", ""
        if isinstance(raw, list):
            raw_tasks = raw
        elif isinstance(raw, dict):
            bundle_id = str(raw.get("bundleId") or raw.get("bundle_id") or raw.get("dagId") or raw.get("dag_id") or "").strip()
            bundle_title = str(raw.get("title") or "").strip()[:80]
            default_repo = str(raw.get("defaultRepo") or raw.get("default_repo") or raw.get("repo") or "").strip()
            raw_tasks = next((raw[k] for k in ("tasks", "bounties", "nodes") if k in raw and raw[k] is not None), None)
            if not isinstance(raw_tasks, list):
                raise BountyParseError("JSON bundle object must contain a 'tasks' (or 'bounties' / 'nodes') list.")
        else:
            raise BountyParseError("JSON bundle root must be an object or array of tasks.")
        if not raw_tasks:
            raise BountyParseError("JSON bundle contains zero tasks.")
        specs = [_parse_json_task(item, default_repo=default_repo, idx=i) for i, item in enumerate(raw_tasks, start=1)]
        return {
            "format": "json", "version": BUNDLE_PROTOCOL_VERSION,
            "bundleId": sanitize_bounty_id(bundle_id) if bundle_id else "",
            "title": bundle_title or (specs[0].title if len(specs) == 1 else f"Plan ({len(specs)} tasks)"),
            "defaultRepo": default_repo, "specs": specs,
        }

    bundle_title, blocks = _split_markdown_bounty_blocks(content)
    if blocks:
        specs_md = []
        for idx, blk in enumerate(blocks, start=1):
            try:
                specs_md.append(parse_bounty_markdown(blk))
            except BountyParseError as exc:
                raise BountyParseError(f"Task block #{idx}: {exc.message}") from exc
        return {
            "format": "markdown", "version": BUNDLE_PROTOCOL_VERSION, "bundleId": "",
            "title": bundle_title or (specs_md[0].title if len(specs_md) == 1 else f"Plan ({len(specs_md)} tasks)"),
            "defaultRepo": "", "specs": specs_md,
        }
    if (linked := _resolve_index_bounty_links(content, source_dir)):
        specs_md = [parse_bounty_file(fp) for fp in linked]
        return {"format": "index_markdown", "version": BUNDLE_PROTOCOL_VERSION, "bundleId": "", "title": bundle_title or f"Index Plan ({len(specs_md)} tasks)", "defaultRepo": "", "specs": specs_md}
    raise BountyParseError("No valid Bounty blocks found. Provide YAML frontmatter blocks (`---` ... `---` + `## Objective`), a JSON plan (`{\"tasks\": [...]}`), or an INDEX.md referencing `.bounty.md` files.")


def load_bounty_bundle_from_path(target_path: Union[str, pathlib.Path]) -> Dict[str, Any]:
    p = pathlib.Path(target_path).expanduser().resolve()
    if not p.exists():
        raise BountyParseError(f"Bundle path does not exist: {p}")
    if p.is_dir():
        files = sorted(f for f in p.iterdir() if f.is_file() and f.name.endswith(".bounty.md"))
        if not files:
            raise BountyParseError(f"No '*.bounty.md' files found in directory: {p}")
        specs = [parse_bounty_file(fp) for fp in files]
        return {"format": "directory", "version": BUNDLE_PROTOCOL_VERSION, "bundleId": "", "title": f"{p.name} ({len(specs)} tasks)", "defaultRepo": "", "specs": specs}
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise BountyParseError(f"Failed to read bundle file {p}: {exc}") from exc
    return parse_bounty_bundle(text, format_hint="json" if p.suffix.lower() == ".json" else "auto", source_dir=p.parent)


def _extract_objective_paths(objective: str) -> Tuple[str, ...]:
    pos = _strip_negated_clauses(_NEGATED_PATH_CLAUSE_RE.sub(" ", str(objective or "")))
    found, seen = [], set()
    for rx in (_OBJECTIVE_BACKTICK_PATH_RE, _OBJECTIVE_BARE_PATH_RE, _OBJECTIVE_SENSITIVE_FILE_RE):
        for m in rx.finditer(pos):
            tok = re.sub(r"^\./+", "", m.group(1).strip().lstrip("([\"'`").rstrip(".,;:!?()[]\"'`").replace("\\", "/"))
            if tok and not tok.startswith(("/", "api/", "sessions", "manage", "guide")) and "://" not in tok and ".." not in tok and tok not in seen:
                seen.add(tok)
                found.append(tok)
    return tuple(found)


def _match_task_repo(spec_repo: str, *, default_repo_path: Optional[pathlib.Path], allowed_repos: Sequence[pathlib.Path], mock_repos: Optional[Sequence[Dict[str, str]]] = None) -> Tuple[Optional[str], str, Optional[str]]:
    req = str(spec_repo or "").strip()
    if mock_repos is not None:
        eff = req or (str(default_repo_path).strip() if default_repo_path is not None else "")
        if not eff:
            return (str(mock_repos[0]["repoPath"]), str(mock_repos[0]["repoName"]), None) if mock_repos else ("/mock/repo", "repo", None)
        req_low, req_base = eff.lower().rstrip("/"), pathlib.Path(eff).name.lower()
        for mr in mock_repos:
            mp, mn = str(mr.get("repoPath") or "").rstrip("/"), str(mr.get("repoName") or pathlib.Path(str(mr.get("repoPath") or "")).name)
            if req_low in (mp.lower(), mn.lower()) or req_base == mn.lower():
                return mp, mn, None
        return None, eff, f"Unknown repository '{eff}' (not in discovered workspaces)."

    by_real: Dict[str, pathlib.Path] = {}
    by_name: Dict[str, List[pathlib.Path]] = defaultdict(list)
    for rp in allowed_repos:
        p = pathlib.Path(os.path.realpath(str(rp)))
        by_real[str(p)] = p
        by_name[p.name.lower()].append(p)
    if not req:
        if default_repo_path is not None:
            rd = os.path.realpath(str(default_repo_path))
            return rd, pathlib.Path(rd).name, None
        if allowed_repos:
            p = pathlib.Path(os.path.realpath(str(allowed_repos[0])))
            return str(p), p.name, None
        return None, "", "No target repository specified or detected."
    if len(hits := by_name.get(req.lower(), [])) == 1:
        return str(hits[0]), hits[0].name, None
    if len(hits) > 1:
        return None, req, f"Ambiguous repository name '{req}'; specify an absolute path."
    cand = pathlib.Path(req).expanduser()
    if cand.exists():
        try:
            real = os.path.realpath(str(resolve_repo_root(cand)))
            if not allowed_repos or real in by_real:
                return real, pathlib.Path(real).name, None
            return None, pathlib.Path(real).name, f"Repository '{req}' is outside the allowed workspaces list."
        except BountyError as exc:
            return None, req, exc.message
    if len(thits := by_name.get(cand.name.lower(), [])) == 1:
        return str(thits[0]), thits[0].name, None
    return None, req, f"Repository '{req}' not found among local Git workspaces."


def _classify_sensitive_path(rel_path: str, objective_lower: str) -> Optional[str]:
    norm = _norm_rel_pattern(rel_path).rstrip("/")
    if not norm:
        return None
    if any(_path_matches_pattern(norm, pat) or paths_overlap(norm, pat) for pat in _CRITICAL_SENSITIVE_PATTERNS):
        return "critical_sensitive"
    for pat, kws in _CONTEXTUAL_SENSITIVE_RULES:
        if _path_matches_pattern(norm, pat):
            if not (norm.lower() in objective_lower or os.path.basename(norm).lower() in objective_lower or any(kw in objective_lower for kw in kws)):
                return "contextual_sensitive"
    return None


def _compute_waves(order: Sequence[str], deps_by_node: Mapping[str, Sequence[str]]) -> List[List[str]]:
    level: Dict[str, int] = {}
    node_set = set(order)
    for nid in order:
        ups = [level[d] for d in deps_by_node.get(nid, ()) if d in node_set and d in level]
        level[nid] = (max(ups) + 1) if ups else 0
    return [[nid for nid in order if level[nid] == lvl] for lvl in range(max(level.values()) + 1)] if level else []


def _is_transitively_ordered(a: str, b: str, deps_by_node: Mapping[str, Sequence[str]]) -> bool:
    def _reaches(src: str, dst: str) -> bool:
        seen, q = {src}, deque([src])
        while q:
            for dep in deps_by_node.get(q.popleft(), ()):
                if dep == dst:
                    return True
                if dep not in seen:
                    seen.add(dep)
                    q.append(dep)
        return False
    return _reaches(a, b) or _reaches(b, a)


def preflight_bounty_bundle(
    content: str, *, default_repo: Optional[Union[str, pathlib.Path]] = None,
    allowed_repos: Optional[Sequence[pathlib.Path]] = None, agent_lens_home: Optional[pathlib.Path] = None,
    format_hint: str = "auto", source_dir: Optional[pathlib.Path] = None,
    parsed_bundle: Optional[Dict[str, Any]] = None, mock_manifest_protected: Optional[Sequence[str]] = None,
    mock_repos: Optional[Sequence[Dict[str, str]]] = None,
) -> Dict[str, Any]:
    bundle = parsed_bundle if parsed_bundle is not None else parse_bounty_bundle(content, format_hint=format_hint, source_dir=source_dir)
    specs: List[BountySpec] = list(bundle["specs"])
    bundle_default_repo = str(bundle.get("defaultRepo") or "").strip()
    default_repo_str = str(default_repo or "").strip()

    resolved_default: Optional[pathlib.Path] = None
    if mock_repos is None and default_repo_str:
        try:
            resolved_default = resolve_repo_root(default_repo_str)
        except BountyError:
            resolved_default = None

    eff_allowed: List[pathlib.Path] = []
    if mock_repos is None:
        seen_r: Set[str] = set()
        for raw_r in [*list(allowed_repos or ()), *([resolved_default] if resolved_default else [])]:
            if raw_r is not None and (real := os.path.realpath(str(raw_r))) not in seen_r:
                seen_r.add(real)
                eff_allowed.append(pathlib.Path(real))

    manifest_cache: Dict[str, Tuple[Tuple[str, ...], Optional[str]]] = {}
    existing_ids_cache: Dict[str, Set[str]] = {}
    ledger = BountyLedger(home_dir) if (mock_repos is None and ((home_dir := resolve_agent_lens_home(agent_lens_home)) / "ledger.db").is_file()) else None

    def _repo_ctx(rp_str: str) -> Tuple[Tuple[str, ...], Optional[str], Set[str]]:
        if mock_repos is not None:
            return tuple(mock_manifest_protected or (".harness/manifest.json", ".harness/ui_smoke_probe.py", ".agents/hooks.json", "tests/")), None, set()
        if rp_str not in manifest_cache:
            rp = pathlib.Path(rp_str)
            try:
                manifest_cache[rp_str] = (load_manifest(rp).protected_paths, None)
            except ManifestError as exc:
                manifest_cache[rp_str] = ((), exc.message)
            existing_ids_cache[rp_str] = {str(r.get("id") or "").lower() for r in ledger.list_bounties(compute_repo_hash(rp))} if ledger else set()
        return manifest_cache[rp_str][0], manifest_cache[rp_str][1], existing_ids_cache.get(rp_str, set())

    id_counts: Dict[str, int] = defaultdict(int)
    for sp in specs:
        id_counts[sp.id.lower()] += 1
    dup_ids = {k for k, v in id_counts.items() if v > 1}
    bundle_id_set = {sp.id for sp in specs}

    eff_def_repo = pathlib.Path(default_repo_str) if (mock_repos is not None and default_repo_str) else resolved_default
    spec_by_id: Dict[str, BountySpec] = {}
    repo_by_id: Dict[str, Optional[str]] = {}
    rname_by_id: Dict[str, str] = {}
    rerr_by_id: Dict[str, Optional[str]] = {}
    rname_by_path: Dict[str, str] = {}
    for sp in specs:
        spec_by_id[sp.id] = sp
        rp_str, rname, rerr = _match_task_repo(sp.repo or bundle_default_repo, default_repo_path=eff_def_repo, allowed_repos=eff_allowed, mock_repos=mock_repos)
        repo_by_id[sp.id], rname_by_id[sp.id], rerr_by_id[sp.id] = rp_str, rname, rerr
        if rp_str:
            rname_by_path[rp_str] = rname

    deps_by_node = {
        sp.id: [d for d in sp.depends_on if not (d in bundle_id_set and repo_by_id.get(sp.id) and repo_by_id.get(d) and repo_by_id[sp.id] != repo_by_id[d])]
        for sp in specs
    }
    cycle_nodes: List[str] = []
    try:
        order = topological_order([sp.id for sp in specs], deps_by_node)
    except DependencyCycleError as exc:
        cycle_nodes, order = list(exc.extra.get("cycle") or ()), [sp.id for sp in specs]
    waves = _compute_waves(order, deps_by_node) if not cycle_nodes else [[sp.id for sp in specs]]
    wave_by_id = {nid: w_idx for w_idx, w_nodes in enumerate(waves, start=1) for nid in w_nodes}

    task_reports: List[Dict[str, Any]] = []
    for sp in specs:
        rp_str, rname, rerr = repo_by_id[sp.id], rname_by_id[sp.id], rerr_by_id[sp.id]
        blocking, warnings, prot_hits, sens_hits = [], [], [], []
        if sp.id.lower() in dup_ids:
            blocking.append(f"Duplicate task ID '{sp.id}' within bundle.")
        if sp.id in cycle_nodes:
            blocking.append(f"Task '{sp.id}' participates in a dependency cycle: {' -> '.join(cycle_nodes)}.")
        if rerr or not rp_str:
            blocking.append(rerr or "Target repository could not be resolved.")
            man_prot, existing_ids = (), set()
        else:
            man_prot, man_err, existing_ids = _repo_ctx(rp_str)
            if man_err:
                blocking.append(f"Missing or invalid .harness/manifest.json in {rname}: {man_err}")
            if sp.id.lower() in existing_ids:
                blocking.append(f"Bounty ID '{sp.id}' already exists in {rname} ledger.")
        for dep in sp.depends_on:
            if dep == sp.id:
                blocking.append(f"Task '{sp.id}' cannot depend on itself.")
            elif dep in bundle_id_set:
                if rp_str and repo_by_id.get(dep) and repo_by_id[dep] != rp_str:
                    blocking.append(f"Cross-repo dependency '{dep}' targets '{rname_by_id.get(dep) or repo_by_id[dep]}', not '{rname or rp_str}'; dependencies must stay within one repository.")
            elif dep.lower() not in existing_ids:
                blocking.append(f"Unknown upstream dependency '{dep}'.")

        all_prot = tuple(dict.fromkeys([*_HARNESS_GUARD_PREFIXES, *man_prot]))
        allowed_set = {_norm_rel_pattern(p).rstrip("/") for p in sp.allowed_sensitive_paths}
        obj_pos_low = _strip_negated_clauses(sp.objective).lower()
        for cand in dict.fromkeys([*sp.sensitive_paths, *sp.touch_scope, *_extract_objective_paths(sp.objective)]):
            if not (nc := _norm_rel_pattern(cand).rstrip("/")):
                continue
            if any(paths_overlap(nc, pp) for pp in all_prot):
                if nc not in prot_hits:
                    prot_hits.append(nc)
            elif nc not in allowed_set and not any(_path_matches_pattern(nc, al) for al in allowed_set):
                if (cand in sp.sensitive_paths or _classify_sensitive_path(nc, obj_pos_low) is not None) and nc not in sens_hits:
                    sens_hits.append(nc)
        if not sp.touch_scope:
            warnings.append("No touch_scope declared; hot-file overlap checks rely on explicit paths only.")

        risk, rec_act, def_sel, def_def = (
            ("red", "fix_before_launch", False, False) if blocking else
            ("red", "defer_manual", True, True) if prot_hits else
            ("amber", "pre_authorize", True, False) if sens_hits else
            ("green", "auto_run", True, False)
        )
        task_reports.append({
            "id": sp.id, "title": sp.title, "mode": sp.mode, "repo": sp.repo,
            "matterCode": sp.matter_code or None,
            "repoPath": rp_str or "", "repoName": rname or sp.repo or "",
            "dependsOn": list(sp.depends_on), "touchScope": list(sp.touch_scope),
            "sensitivePaths": list(sp.sensitive_paths), "allowedSensitivePaths": list(sp.allowed_sensitive_paths),
            "executionPolicy": sp.execution_policy, "executionBackend": sp.execution_backend,
            "maxStrikes": sp.max_strikes, "objective": sp.objective, "hardInvariants": list(sp.hard_invariants),
            "wave": wave_by_id.get(sp.id, 1), "riskLevel": risk, "recommendedAction": rec_act,
            "defaultSelected": def_sel, "defaultDeferred": def_def,
            "protectedHits": prot_hits, "sensitiveHits": sens_hits, "blockingIssues": blocking, "warnings": warnings,
        })

    conflicts: List[Dict[str, Any]] = []
    suggested_edges: List[Dict[str, str]] = []
    sim_deps = {nid: list(deps_by_node.get(nid, ())) for nid in order}
    for i, id_a in enumerate(order):
        sp_a, repo_a = spec_by_id[id_a], repo_by_id.get(id_a)
        if not repo_a or not sp_a.touch_scope:
            continue
        for id_b in order[i + 1 :]:
            sp_b = spec_by_id[id_b]
            if repo_a != repo_by_id.get(id_b) or not sp_b.touch_scope or _is_transitively_ordered(id_a, id_b, deps_by_node):
                continue
            overlaps = list(dict.fromkeys(pa if pa == pb else f"{pa} <-> {pb}" for pa in sp_a.touch_scope for pb in sp_b.touch_scope if paths_overlap(pa, pb)))
            if not overlaps:
                continue
            conflicts.append({
                "repoPath": repo_a, "repoName": rname_by_path.get(repo_a, pathlib.Path(repo_a).name),
                "taskA": id_a, "taskB": id_b, "overlappingPaths": overlaps,
                "severity": "high" if len(overlaps) >= 2 else "medium",
                "recommendation": f"Chain {id_b} after {id_a} or consolidate in a single /swarm session.",
            })
            if not _is_transitively_ordered(id_a, id_b, sim_deps):
                sim_deps.setdefault(id_b, []).append(id_a)
                if _detect_cycle(sim_deps) is None:
                    suggested_edges.append({"from": id_b, "dependsOn": id_a})
                else:
                    sim_deps[id_b].pop()

    colliding = {x for c in conflicts for x in (c["taskA"], c["taskB"])}
    for tr in task_reports:
        if tr["id"] in colliding and tr["riskLevel"] == "green":
            tr["riskLevel"] = "amber"
            if tr["recommendedAction"] == "auto_run":
                tr["recommendedAction"] = "serialize_overlap"

    chained_waves = _compute_waves(order, sim_deps) if (suggested_edges and not cycle_nodes) else waves
    unique_repos = sorted({tr["repoPath"] for tr in task_reports if tr["repoPath"]})
    prot_cnt = sum(1 for tr in task_reports if tr["protectedHits"])
    block_cnt = sum(1 for tr in task_reports if tr["blockingIssues"])
    unscoped = len(unique_repos) == 1 and len(task_reports) > 1 and sum(1 for tr in task_reports if not tr["touchScope"]) >= 2
    strategy = (
        "multi_repo_parallel" if len(unique_repos) > 1 and not conflicts else
        "swarm_recommended" if len(unique_repos) <= 1 and len(conflicts) >= 3 else
        "dag_waves" if conflicts or len(waves) > 1 else
        "scope_unknown" if unscoped else "parallel_ready"
    )
    return {
        "ok": block_cnt == 0 and not cycle_nodes,
        "ready": block_cnt == 0 and not cycle_nodes and prot_cnt == 0 and not conflicts,
        "protocolVersion": BUNDLE_PROTOCOL_VERSION, "format": bundle["format"],
        "bundleId": bundle.get("bundleId") or "", "title": bundle["title"],
        "summary": {
            "totalTasks": len(task_reports), "repoCount": len(unique_repos),
            "repos": [rname_by_path.get(r, pathlib.Path(r).name) for r in unique_repos],
            "greenCount": sum(1 for tr in task_reports if tr["riskLevel"] == "green"),
            "amberCount": sum(1 for tr in task_reports if tr["riskLevel"] == "amber"),
            "redCount": sum(1 for tr in task_reports if tr["riskLevel"] == "red"),
            "protectedTaskCount": prot_cnt, "blockingTaskCount": block_cnt, "conflictCount": len(conflicts),
            "waveCount": len(waves), "chainedWaveCount": len(chained_waves), "recommendedStrategy": strategy,
        },
        "tasks": task_reports, "conflicts": conflicts, "waves": waves,
        "suggestedChainEdges": suggested_edges, "chainedWaves": chained_waves, "cycle": cycle_nodes,
    }


def import_bounty_bundle(
    content: str, *, default_repo: Optional[Union[str, pathlib.Path]] = None,
    allowed_repos: Optional[Sequence[pathlib.Path]] = None, agent_lens_home: Optional[pathlib.Path] = None,
    format_hint: str = "auto", source_dir: Optional[pathlib.Path] = None,
    parsed_bundle: Optional[Dict[str, Any]] = None, selected_ids: Optional[Sequence[str]] = None,
    deferred_ids: Optional[Sequence[str]] = None, pre_authorized_paths: Optional[Mapping[str, Sequence[str]]] = None,
    apply_suggested_chain: bool = False, defer_protected: bool = False, paused_only: bool = False,
    dry_run: bool = False, run_sync: bool = False, runner_cmd: Optional[str] = None, proc_runner: Optional[Any] = None,
) -> Dict[str, Any]:
    from .engine import create_dag_bounties

    bundle = parsed_bundle if parsed_bundle is not None else parse_bounty_bundle(content, format_hint=format_hint, source_dir=source_dir)
    report = preflight_bounty_bundle(content, default_repo=default_repo, allowed_repos=allowed_repos, agent_lens_home=agent_lens_home, format_hint=format_hint, source_dir=source_dir, parsed_bundle=bundle)
    spec_by_id = {sp.id: sp for sp in bundle["specs"]}
    report_by_id = {tr["id"]: tr for tr in report["tasks"]}
    selected_set = {str(x).strip() for x in selected_ids if str(x).strip()} if selected_ids is not None else {tr["id"] for tr in report["tasks"]}
    if not selected_set:
        raise BountyError("empty_selection", "No tasks selected for import.", status_code=400)

    selected_blockers = []
    for tid in selected_set:
        if (tr := report_by_id.get(tid)) is None:
            raise BountyError("unknown_task_id", f"Selected task '{tid}' is not in this bundle.", status_code=400)
        if tr["blockingIssues"]:
            selected_blockers.append(f"{tid}: {'; '.join(tr['blockingIssues'])}")
    if selected_blockers:
        raise BountyError("preflight_blocked", "Selected tasks have blocking preflight errors: " + " | ".join(selected_blockers[:4]), status_code=400, extra={"blockingTasks": selected_blockers})

    eff_deferred = {str(x).strip() for x in (deferred_ids or ()) if str(x).strip()}
    if paused_only:
        eff_deferred |= selected_set
    if defer_protected:
        eff_deferred |= {tid for tid in selected_set if report_by_id[tid]["protectedHits"]}

    extra_deps: Dict[str, List[str]] = defaultdict(list)
    if apply_suggested_chain:
        for edge in report.get("suggestedChainEdges") or ():
            if edge["from"] in selected_set and edge["dependsOn"] in selected_set:
                extra_deps[edge["from"]].append(edge["dependsOn"])

    pre_auth_map = pre_authorized_paths or {}
    nodes_by_repo: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    deferred_by_repo: Dict[str, List[str]] = defaultdict(list)

    for tr in report["tasks"]:
        tid = tr["id"]
        if tid not in selected_set:
            continue
        sp, rp_str = spec_by_id[tid], tr["repoPath"]
        if (unsel := [d for d in sp.depends_on if d in report_by_id and d not in selected_set]):
            raise BountyError("unselected_dependency", f"Selected task '{tid}' depends on unselected bundle task(s): {', '.join(unsel)}.", status_code=400, extra={"taskId": tid, "unselectedDependencies": unsel})
        merged_deps = list(dict.fromkeys([*sp.depends_on, *extra_deps.get(tid, ())]))
        for dep in merged_deps:
            if (dtr := report_by_id.get(dep)) is not None and dtr["repoPath"] != rp_str:
                raise BountyError("cross_repo_dependency", f"Task '{tid}' cannot depend on '{dep}' in a different repository.", status_code=400, extra={"taskId": tid, "dependencyId": dep})
        node: Dict[str, Any] = {
            "id": sp.id, "title": sp.title, "mode": sp.mode, "maxStrikes": sp.max_strikes,
            "objective": sp.objective, "hardInvariants": list(sp.hard_invariants), "dependsOn": merged_deps,
            "dependencyPolicy": sp.dependency_policy, "executionBackend": sp.execution_backend,
            "executionPolicy": sp.execution_policy, "isolationMode": sp.isolation_mode, "autoMerge": sp.auto_merge,
            "allowedSensitivePaths": list(dict.fromkeys([*sp.allowed_sensitive_paths, *(str(p).strip() for p in (pre_auth_map.get(tid) or ()) if str(p).strip())])),
            "repo": sp.repo or tr["repoName"], "touchScope": list(sp.touch_scope), "sensitivePaths": list(sp.sensitive_paths),
        }
        if sp.oracle_cmd:
            node["oracleCmd"] = sp.oracle_cmd
        if sp.matter_code:
            node["matterCode"] = sp.matter_code
        if sp.protected_paths is not None:
            node["protectedPaths"] = list(sp.protected_paths)
        if tid in eff_deferred:
            node["deferredReason"] = f"Deferred in preflight: touches protected path {', '.join(tr['protectedHits'][:2])}" if tr["protectedHits"] else "Deferred in preflight (awaiting manual trigger)"
            deferred_by_repo[rp_str].append(tid)
        nodes_by_repo[rp_str].append(node)

    skipped_ids = [tr["id"] for tr in report["tasks"] if tr["id"] not in selected_set]
    if dry_run:
        return {
            "ok": True, "dryRun": True, "importedCount": len(selected_set),
            "launchedCount": sum(1 for rn in nodes_by_repo.values() for n in rn if n["id"] not in eff_deferred and not n["dependsOn"]),
            "waitingCount": sum(1 for rn in nodes_by_repo.values() for n in rn if n["id"] not in eff_deferred and bool(n["dependsOn"])),
            "deferredCount": len(eff_deferred & selected_set), "skippedIds": skipped_ids,
            "dagIdsByRepo": {}, "bounties": [], "preflight": report,
        }

    created, dag_ids_by_repo, launched, waiting, deferred = [], {}, 0, 0, 0
    base_dag = bundle.get("bundleId") or None
    for idx_repo, (rp_str, repo_nodes) in enumerate(nodes_by_repo.items()):
        rdag = base_dag if (base_dag and len(nodes_by_repo) == 1) else (f"{base_dag}-{idx_repo + 1}" if base_dag else None)
        res = create_dag_bounties(pathlib.Path(rp_str), dag_id=rdag, nodes=repo_nodes, deferred_ids=deferred_by_repo.get(rp_str, ()), run_sync=run_sync, agent_lens_home=agent_lens_home, runner_cmd=runner_cmd, proc_runner=proc_runner)
        dag_ids_by_repo[rp_str] = str(res["dagId"])
        for card in res.get("bounties") or ():
            created.append(card)
            st = str(card.get("status") or "")
            if st == "PAUSED":
                deferred += 1
            elif st == "PENDING":
                waiting += 1
            else:
                launched += 1
    return {
        "ok": True, "dryRun": False, "importedCount": len(created), "launchedCount": launched,
        "waitingCount": waiting, "deferredCount": deferred, "skippedIds": skipped_ids,
        "dagIdsByRepo": dag_ids_by_repo, "bounties": created, "preflight": report,
    }


def format_preflight_text(report: Mapping[str, Any]) -> str:
    s = report.get("summary") or {}
    lines = [
        f"Backread Preflight — {report.get('title') or 'Bounty Bundle'}",
        f"Tasks: {s.get('totalTasks', 0)} | Repos: {s.get('repoCount', 0)} ({', '.join(s.get('repos') or []) or 'none'}) | Waves: {s.get('waveCount', 0)} | Green: {s.get('greenCount', 0)} · Amber: {s.get('amberCount', 0)} · Red: {s.get('redCount', 0)}",
        f"Recommended strategy: {s.get('recommendedStrategy', 'parallel_ready')}", "",
    ]
    for task in report.get("tasks") or ():
        dep_txt = f" (after {', '.join(task['dependsOn'])})" if task.get("dependsOn") else ""
        lines.append(f"  [{str(task.get('riskLevel') or 'green').upper():5s}] W{task.get('wave', 1)} {task['id']} [{task.get('repoName') or '?'}] — {task['title']}{dep_txt}")
        if task.get("protectedHits"):
            lines.append(f"          PROTECTED (defer/manual): {', '.join(task['protectedHits'])}")
        if task.get("sensitiveHits"):
            lines.append(f"          SENSITIVE (pre-authorize): {', '.join(task['sensitiveHits'])}")
        for issue in task.get("blockingIssues") or ():
            lines.append(f"          BLOCKED: {issue}")
    if (conflicts := report.get("conflicts") or []):
        lines.extend(["", f"File-scope overlaps ({len(conflicts)}):", *(f"  - [{c['repoName']}] {c['taskA']} <-> {c['taskB']}: {', '.join(c['overlappingPaths'])}" for c in conflicts)])
        if (edges := report.get("suggestedChainEdges") or []):
            chain_str = ", ".join(f"{e['from']} after {e['dependsOn']}" for e in edges)
            lines.append(f"  Tip: Pass --auto-chain to serialize ({chain_str}).")
    if s.get("protectedTaskCount"):
        lines.extend(["", "Tip: Pass --defer-protected to import protected tasks as PAUSED while launching all green tasks immediately."])
    return "\n".join(lines)
