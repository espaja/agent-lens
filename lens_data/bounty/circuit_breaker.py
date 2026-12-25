"""Pre-emptive high-risk mutation and anomaly spin/loop circuit breaker."""

from __future__ import annotations

import fnmatch
import os
import pathlib
import re
import subprocess
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .checkpoint import capture_worktree_tree_sha

_CRITICAL_SENSITIVE_PATTERNS = (
    ".env", ".env.*", "*.env", "*.pem", "*.key", "*id_rsa*", "*id_ed25519*",
    ".github/workflows/*", ".github/workflows/**", "credentials.json", "*secrets*.json", "*secrets*.yml", "*secrets*.yaml",
)
_CONTEXTUAL_SENSITIVE_RULES = (
    ("*auth*", ("auth", "login", "oauth", "jwt", "session", "token", "rbac", "sso", "permission")),
    ("*schema*", ("schema", "migration", "sqlite", "sql", "database", "ledger", "table")),
    ("migrations/*", ("migration", "schema", "database", "sql")),
    ("*.sql", ("sql", "schema", "migration", "database", "query")),
)
_DANGEROUS_CMD_PATTERNS = (
    ("rm_rf_root", re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+(?:/\s|/\b|~/?|\$HOME)")),
    ("curl_pipe_shell", re.compile(r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:ba)?sh\b")),
    ("chmod_777_recursive", re.compile(r"\bchmod\s+-R\s+777\b")),
    ("git_force_push", re.compile(r"\bgit\s+push\b[^\n]*--force\b")),
    ("ledger_db_mutate", re.compile(r"\bsqlite3\b[^\n]*ledger\.db\b")),
)
_PERMISSION_DENIED_RE = re.compile(r"(?:Operation not permitted|PermissionError|Permission denied|Read-only file system|EPERM|EACCES)", re.IGNORECASE)
_ERROR_CMD_LINE_RE = re.compile(r"(?:FAILED|Error:|Command failed|exit code [1-9]\d*)[:\s]+(.{8,120})")
_NEGATED_CLAUSE_RE = re.compile(
    r"\b(?:do\s+not|don['’]t|does\s+not|doesn['’]t|never|avoid|must\s+not|mustn['’]t|"
    r"should\s+not|shouldn['’]t|cannot|can['’]t|without\s+(?:modifying|touching|changing|editing)|"
    r"no\s+(?:changes?|modifications?|edits?)\s+to)\b(?:(?![.;!\n]|,\s*(?:but|instead|only|however)\b).)*",
    re.IGNORECASE,
)

_MASS_DELETION_FILES_THRESHOLD = 5
_MASS_DELETION_LINES_THRESHOLD = 200
_SANDBOX_ESCAPE_BURST_THRESHOLD = 8
_REPEATED_ERROR_LOOP_THRESHOLD = 4


@dataclass(frozen=True)
class CircuitBreakerTrip:
    rule_id: str
    category: str
    severity: str
    title: str
    detail: str
    evidence: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return {"ruleId": self.rule_id, "category": self.category, "severity": self.severity, "title": self.title, "detail": self.detail, "evidence": self.evidence}


def _strip_negated_clauses(text: str) -> str:
    return _NEGATED_CLAUSE_RE.sub(" ", str(text)) if text else ""


def _norm_rel_path(raw: str) -> str:
    """Normalize a relative worktree path without stripping leading dots from dotfiles like `.env`."""
    s = str(raw or "").replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/")


def _path_matches_pattern(rel_path: str, pattern: str) -> bool:
    norm = _norm_rel_path(rel_path)
    pat = _norm_rel_path(pattern).lower()
    return fnmatch.fnmatch(norm.lower(), pat) or fnmatch.fnmatch(os.path.basename(norm).lower(), pat)


def _normalize_error_signature(stage: str, reason: str, diagnostics: str) -> str:
    raw = f"{stage}|{reason}|{(diagnostics or '')[:400]}"
    out = re.sub(r"\bstrike\s*[:=]\s*\d+(?:\s*/\s*\d+)?", "strike=<n>", raw, flags=re.IGNORECASE)
    out = re.sub(r"\battempt\s*[:=#]?\s*\d+", "attempt=<n>", out, flags=re.IGNORECASE)
    out = re.sub(r"\b[0-9a-f]{7,40}\b", "<sha>", out)
    out = re.sub(r"\b\d+(?:\.\d+)?(?:ms|s)\b", "<dur>", out)
    return re.sub(r"\s+", " ", out).strip().lower()[:240]


def _collect_worktree_churn(worktree_path: pathlib.Path) -> Tuple[List[str], List[str], int, int]:
    if not worktree_path.is_dir():
        return [], [], 0, 0
    def _run(args: List[str]) -> str:
        return subprocess.run(["git", "-C", str(worktree_path), *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10.0).stdout
    try:
        total_tracked = sum(1 for ln in _run(["ls-files"]).splitlines() if ln.strip())
        changed, deleted = [], []
        for raw_ln in _run(["status", "--porcelain", "-uall"]).splitlines():
            if len(raw_ln) < 4:
                continue
            rel = raw_ln[3:].strip().split(" -> ", 1)[-1].strip()
            if not rel or rel.startswith(".gate_artifacts/"):
                continue
            changed.append(rel)
            if "D" in raw_ln[:2]:
                deleted.append(rel)
        deleted_lines = sum(int(p[1]) for ln in _run(["diff", "--numstat", "HEAD"]).splitlines() if len(p := ln.split("\t")) >= 3 and p[1].isdigit())
        return changed, deleted, deleted_lines, total_tracked
    except (OSError, subprocess.SubprocessError):
        return [], [], 0, 0


class CircuitBreakerMonitor:
    def __init__(
        self, *, worktree_path: pathlib.Path, objective: str, hard_invariants: Sequence[str] = (),
        protected_paths: Sequence[str] = (), allowed_sensitive_paths: Sequence[str] = (),
        risk_ack: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.worktree_path = worktree_path
        self.raw_objective = str(objective or "")
        self.hard_invariants = tuple(str(x) for x in hard_invariants if str(x).strip())
        self.objective_text = _strip_negated_clauses(self.raw_objective).lower()
        self.protected_paths = tuple(str(p).strip().rstrip("/") for p in protected_paths if str(p).strip())
        self.allowed_sensitive = tuple(_norm_rel_path(str(p).strip()) for p in allowed_sensitive_paths if str(p).strip())
        self.risk_ack: Dict[str, Any] = dict(risk_ack or {})

    def _is_rule_acknowledged(self, rule_id: str, path: str = "", *, signature: str = "", deleted_files: Sequence[str] = ()) -> bool:
        ack_rules = set(self.risk_ack.get("rules") or ())
        if rule_id in ack_rules:
            return True
        if path:
            ack_paths = {_norm_rel_path(p) for p in (self.risk_ack.get("paths") or ()) if str(p).strip()}
            if _norm_rel_path(path) in ack_paths:
                return True
        if signature and rule_id == "cb_dangerous_shell_cmd":
            ack_sigs = {str(s).strip() for s in (self.risk_ack.get("signatures") or ()) if str(s).strip()}
            if signature in ack_sigs:
                return True
        if deleted_files and rule_id == "cb_mass_deletion_churn":
            ack_del = {_norm_rel_path(p) for p in (self.risk_ack.get("deletedFiles") or ()) if str(p).strip()}
            if ack_del and {_norm_rel_path(p) for p in deleted_files}.issubset(ack_del):
                return True
        return False

    def check_sensitive_paths(self, changed_files: Sequence[str]) -> Optional[CircuitBreakerTrip]:
        flagged_crit, flagged_ctx = [], []
        for rel in changed_files:
            norm = _norm_rel_path(rel)
            if any(norm == a or _path_matches_pattern(norm, a) for a in self.allowed_sensitive) or self._is_rule_acknowledged("cb_sensitive_path_unrequested", norm):
                continue
            if any(_path_matches_pattern(norm, pat) for pat in _CRITICAL_SENSITIVE_PATTERNS):
                flagged_crit.append(norm)
                continue
            for pat, keywords in _CONTEXTUAL_SENSITIVE_RULES:
                if _path_matches_pattern(norm, pat):
                    base = os.path.basename(norm).lower()
                    if not (norm.lower() in self.objective_text or base in self.objective_text or any(kw in self.objective_text for kw in keywords)):
                        flagged_ctx.append(norm)
                    break
        if flagged_crit:
            return CircuitBreakerTrip("cb_sensitive_path_unrequested", "circuit_breaker_high_risk", "critical", "High-risk secret or CI workflow modification intercepted", f"Modified sensitive files without authorization: {', '.join(flagged_crit[:5])}", {"files": flagged_crit[:10], "kind": "critical_sensitive"})
        if flagged_ctx:
            return CircuitBreakerTrip("cb_sensitive_path_unrequested", "circuit_breaker_high_risk", "high", "Unrequested auth/schema mutation intercepted", f"Task objective did not request changes to: {', '.join(flagged_ctx[:5])}", {"files": flagged_ctx[:10], "kind": "contextual_sensitive"})
        return None

    def check_mass_deletion(self, deleted_files: Sequence[str], deleted_lines: int, total_tracked: int) -> Optional[CircuitBreakerTrip]:
        del_count = len(deleted_files)
        if self._is_rule_acknowledged("cb_mass_deletion_churn", deleted_files=deleted_files) or del_count < _MASS_DELETION_FILES_THRESHOLD:
            return None
        if deleted_lines >= _MASS_DELETION_LINES_THRESHOLD or (total_tracked > 0 and (del_count / float(total_tracked)) >= 0.5):
            return CircuitBreakerTrip("cb_mass_deletion_churn", "circuit_breaker_high_risk", "critical", "Mass file deletion intercepted", f"Detected deletion of {del_count} tracked files (-{deleted_lines} lines).", {"deletedFiles": list(deleted_files[:12]), "deletedCount": del_count, "deletedLines": deleted_lines, "totalTracked": total_tracked})
        return None

    def check_live_output(self, stdout_tail: str, stderr_tail: str) -> Optional[CircuitBreakerTrip]:
        combined = f"{stdout_tail}\n{stderr_tail}"
        if not combined.strip():
            return None
        for sig_name, pat in _DANGEROUS_CMD_PATTERNS:
            if not self._is_rule_acknowledged("cb_dangerous_shell_cmd", signature=sig_name) and (m := pat.search(combined)):
                return CircuitBreakerTrip("cb_dangerous_shell_cmd", "circuit_breaker_high_risk", "critical", "Dangerous shell command intercepted", f"Detected high-risk command signature ({sig_name}).", {"signature": sig_name, "matched": m.group(0)[:120]})
        if not self._is_rule_acknowledged("cb_sandbox_escape_burst"):
            perm_hits = _PERMISSION_DENIED_RE.findall(combined)
            if len(perm_hits) >= _SANDBOX_ESCAPE_BURST_THRESHOLD:
                return CircuitBreakerTrip("cb_sandbox_escape_burst", "circuit_breaker_spin", "high", "Repeated sandbox write violations halted", f"Agent hit {len(perm_hits)} permission-denied errors attempting forbidden writes.", {"violationCount": len(perm_hits)})
        if not self._is_rule_acknowledged("cb_repeated_cmd_loop"):
            run_sig, streak = "", 0
            for raw_ln in combined.splitlines():
                if not (m := _ERROR_CMD_LINE_RE.search(raw_ln)):
                    continue
                sig = re.sub(r"\s+", " ", m.group(1)).strip().lower()[:90]
                streak = streak + 1 if sig == run_sig else 1
                run_sig = sig
                if streak >= _REPEATED_ERROR_LOOP_THRESHOLD:
                    return CircuitBreakerTrip("cb_repeated_cmd_loop", "circuit_breaker_spin", "high", "Spinning command error loop halted", f"Identical failure repeated {streak} consecutive times: {sig[:80]}", {"repeatCount": streak, "signature": sig})
        return None

    def check_live(self, *, stdout_tail: str = "", stderr_tail: str = "") -> Optional[CircuitBreakerTrip]:
        if (out_trip := self.check_live_output(stdout_tail, stderr_tail)) is not None:
            return out_trip
        changed, deleted, deleted_lines, total_tracked = _collect_worktree_churn(self.worktree_path)
        return self.check_sensitive_paths(changed) or self.check_mass_deletion(deleted, deleted_lines, total_tracked)

    def check_pre_gate(
        self, *, stdout_tail: str = "", stderr_tail: str = "",
        previous_strikes: Sequence[Dict[str, Any]] = (),
        current_stage: str = "", current_reason: str = "", current_diagnostics: str = "",
    ) -> Optional[CircuitBreakerTrip]:
        if (live_trip := self.check_live(stdout_tail=stdout_tail, stderr_tail=stderr_tail)) is not None:
            return live_trip
        if self._is_rule_acknowledged("cb_identical_strike_spin") or not previous_strikes:
            return None
        cur_tree, _f, _s = capture_worktree_tree_sha(self.worktree_path)
        cur_sig = _normalize_error_signature(current_stage, current_reason, current_diagnostics)
        prev = previous_strikes[-1]
        if current_stage and cur_tree and prev.get("tree_sha") == cur_tree and cur_sig and prev.get("error_sig") == cur_sig:
            return CircuitBreakerTrip("cb_identical_strike_spin", "circuit_breaker_spin", "high", "Zero-progress strike loop intercepted", f"Consecutive strikes failed identically on '{current_stage}' with zero worktree progress.", {"stage": current_stage, "treeSha": cur_tree[:12], "signature": cur_sig[:120]})
        if len(previous_strikes) >= 2 and cur_tree and previous_strikes[-2].get("tree_sha") == cur_tree and prev.get("tree_sha") != cur_tree:
            return CircuitBreakerTrip("cb_flip_flop_thrash", "circuit_breaker_spin", "high", "Oscillating worktree thrash intercepted", "Agent reverted worktree back to an earlier failed state (A -> B -> A loop).", {"treeSha": cur_tree[:12]})
        return None
