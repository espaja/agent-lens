"""Read-only Gate Policy loader for target repositories (pure Python stdlib, zero PyYAML)."""

from __future__ import annotations

import json
import os
import pathlib
import re
from typing import Any, Dict, List, Optional, Tuple, Union

from .visual import check_visual_probe_availability

CANONICAL_GATE_STAGES: Tuple[Dict[str, str], ...] = tuple(
    {"id": sid, "label": lbl, "description": desc}
    for sid, lbl, desc in (
        ("anti_tamper", "Anti-Tamper", "Verifies no protected harness, hook, or test files were altered or deleted relative to base."),
        ("repo_hygiene", "Repo Hygiene", "Blocks tracked caches, SQLite databases, secrets/PII, or retired legacy paths."),
        ("ast_grep", "AST-Grep Policy", "Enforces structural code rules (no raw telemetry on primary cards, no skipped tests or empty catches)."),
        ("typecheck", "TypeScript Check", "Runs strict non-vacuous TypeScript checks across web app and node build configs."),
        ("vite_build", "Vite Build", "Compiles the production frontend bundle cleanly via Vite."),
        ("unit_tests", "Python Unit Tests", "Executes the full Python test suite with zero failures and zero skipped tests."),
        ("ui_smoke", "UI Smoke Probe", "Verifies 1440x900 and 390x844 layouts, zero overflow/overlap, and card invariants in Chromium."),
    )
)

_DOC_SPLIT_RE = re.compile(r"^---\s*$", re.MULTILINE)
_KEY_VAL_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):\s*(.*)$")
_LIST_ITEM_RE = re.compile(r"^\s+-\s+(.*)$")
_MAX_POLICY_FILE_BYTES = 256 * 1024


def _unquote_yaml_scalar(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if len(text) >= 2 and text[0] == "'" and text[-1] == "'":
        return text[1:-1].replace("''", "'")
    return text


def _parse_ast_grep_rule_doc(doc_text: str, source_rel: str) -> Optional[Dict[str, Any]]:
    fields = {"id": "", "severity": "error", "message": "", "language": ""}
    files: List[str] = []
    in_files = False
    for raw_line in doc_text.splitlines():
        if not raw_line.strip() or raw_line.strip().startswith("#"):
            continue
        if in_files and raw_line.startswith((" ", "\t")):
            m = _LIST_ITEM_RE.match(raw_line)
            if m and (val := _unquote_yaml_scalar(m.group(1))):
                files.append(val)
            continue
        in_files = False
        if raw_line.startswith((" ", "\t")):
            continue
        m_kv = _KEY_VAL_RE.match(raw_line)
        if not m_kv:
            continue
        key, val_raw = m_kv.group(1).strip(), m_kv.group(2).strip()
        if key in fields:
            fields[key] = _unquote_yaml_scalar(val_raw) or ("error" if key == "severity" else "")
        elif key == "files":
            if val_raw.startswith("[") and val_raw.endswith("]"):
                files.extend(c for p in val_raw[1:-1].split(",") if (c := _unquote_yaml_scalar(p)))
            elif not val_raw:
                in_files = True
    if not fields["id"]:
        return None
    return {**fields, "files": files, "sourceFile": source_rel}


def _scan_ast_grep_rules(repo_root: pathlib.Path) -> List[Dict[str, Any]]:
    rules_dir = repo_root / ".harness" / "rules"
    if rules_dir.is_symlink() or not rules_dir.is_dir():
        return []
    parsed_rules: List[Dict[str, Any]] = []
    for rf in sorted(p for p in rules_dir.iterdir() if not p.is_symlink() and p.is_file() and p.suffix.lower() in (".yml", ".yaml")):
        try:
            if rf.stat().st_size > _MAX_POLICY_FILE_BYTES:
                continue
            content = rf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for doc in _DOC_SPLIT_RE.split(content):
            if doc.strip() and (rule := _parse_ast_grep_rule_doc(doc, f".harness/rules/{rf.name}")) is not None:
                parsed_rules.append(rule)
    return parsed_rules


def load_gate_policy(repo_root: Union[str, pathlib.Path]) -> Dict[str, Any]:
    """Load target repository gate policy, protected paths, commands, stages, and ast-grep rules."""
    resolved = pathlib.Path(os.path.realpath(str(repo_root)))
    manifest_file = resolved / ".harness" / "manifest.json"
    manifest_found, manifest_error = False, ""
    protected_paths: List[str] = []
    commands = {"mergeGateCmd": "", "fastGateCmd": "", "spikeSmokeCmd": "", "visualProbeCmd": ""}

    if manifest_file.is_symlink():
        manifest_error = "Symlinked .harness/manifest.json is forbidden."
    elif manifest_file.is_file():
        manifest_found = True
        try:
            if manifest_file.stat().st_size > _MAX_POLICY_FILE_BYTES:
                manifest_error = f"Manifest exceeds maximum allowed size ({_MAX_POLICY_FILE_BYTES} bytes)."
            else:
                raw = json.loads(manifest_file.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    manifest_error = "Manifest root must be a JSON object."
                else:
                    if isinstance(raw.get("protected_paths"), list):
                        protected_paths = [str(x).strip() for x in raw["protected_paths"] if isinstance(x, str) and x.strip()]
                    for src_k, dst_k in (("merge_gate_cmd", "mergeGateCmd"), ("fast_gate_cmd", "fastGateCmd"), ("spike_smoke_cmd", "spikeSmokeCmd"), ("visual_probe_cmd", "visualProbeCmd")):
                        if isinstance(raw.get(src_k), str) and raw[src_k].strip():
                            commands[dst_k] = raw[src_k].strip()
        except (OSError, ValueError, RecursionError) as exc:
            manifest_error = str(exc)

    visual_available, visual_reason = check_visual_probe_availability(resolved)
    payload: Dict[str, Any] = {
        "ok": True, "repoPath": str(resolved), "manifestFound": manifest_found,
        "manifestPath": ".harness/manifest.json" if manifest_found else "",
        "protectedPaths": protected_paths, "commands": commands,
        "stages": [dict(s) for s in CANONICAL_GATE_STAGES],
        "astGrepRules": _scan_ast_grep_rules(resolved),
        "visualProbeAvailable": visual_available, "visualProbeReason": visual_reason,
    }
    if manifest_error:
        payload["manifestError"] = manifest_error
    return payload
