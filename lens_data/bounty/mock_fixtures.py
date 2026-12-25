"""Pure in-memory read-only mock fixtures for `--mock-only` and `?mockState=...`."""

from __future__ import annotations

import copy
import pathlib
from typing import Any, Dict, List, Optional, Tuple

from .models import BountyError, BountyNotFoundError, FORBIDDEN_CARD_FIELDS

VALID_MOCK_STATES = ("empty", "running", "blocked_long_error", "ready_race")
_MOCK_SCANNED_AT = "2026-12-02T10:15:00Z"
_WT_BASE = "/mock/agent-lens/worktrees/deadbeef0001"

MOCK_BASE_PNG_DATA_URI = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAQAAAAECAIAAAAmkwkpAAAAEUlEQVR4nGP4/PENHDEQxwEAkuAtASB1WAkAAAAASUVORK5CYII="
)
MOCK_HEAD_PNG_DATA_URI = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAQAAAAECAIAAAAmkwkpAAAAFElEQVR4nGP4/PENHDEQwblZzgYAkLgrh8ByGBcAAAAASUVORK5CYII="
)


def _hb(strike: int, started: str, last: str, src: str, idle: int, elapsed: int, out_b: int) -> Dict[str, Any]:
    return {
        "active": True, "phase": "runner", "strike": strike, "maxStrikes": 2,
        "startedAt": started, "lastActivityAt": last, "lastActivitySource": src,
        "idleSeconds": idle, "elapsedSeconds": elapsed, "idleTimeoutSec": 900,
        "maxTimeoutSec": 7200, "stdoutBytes": out_b, "stderrBytes": 0,
    }


def _diff_summary(path: Optional[str], patch: str, adds: int, dels: int, change: str = "modified") -> Dict[str, Any]:
    files = [{"path": path, "oldPath": None, "changeType": change, "additions": adds, "deletions": dels, "isBinary": False, "patch": patch}] if path else []
    return {
        "baseCommit": "11111111aaaaaaaa22222222bbbbbbbb33333333",
        "headCommit": "22222222bbbbbbbb33333333cccccccc44444444" if path else "11111111aaaaaaaa22222222bbbbbbbb33333333",
        "filesChanged": len(files), "totalAdditions": adds, "totalDeletions": dels,
        "truncated": False, "files": files,
    }


def _make_inspect(
    bid: str,
    *,
    status: str,
    mode: str,
    backend: str,
    title: str,
    objective: str,
    strikes: int = 0,
    stop_reason: str = "",
    file_path: Optional[str] = None,
    patch: str = "",
    adds: int = 0,
    dels: int = 0,
    change_type: str = "modified",
    stdout: str = "",
    stderr: str = "",
    stack: str = "",
    transcript: str = "",
    gate_stage: str = "merge_gate",
    gate_passed: bool = True,
    gate_exit: int = 0,
    gate_reason: str = "All checks passed",
    gate_diag: str = "",
    ts: str = "2026-12-02T10:12:00.000000Z",
    heartbeat: Optional[Dict[str, Any]] = None,
    session_id: Optional[str] = None,
    handoff_available: bool = True,
    handoff_path: Optional[str] = None,
    gate_fix_prompt: Optional[str] = None,
) -> Dict[str, Any]:
    wt = f"{_WT_BASE}/{bid}"
    is_live = status == "RUNNING"
    is_desktop = backend == "desktop_native"
    sid = session_id or f"sess-{bid}"
    verify_cmd = "./.harness/merge_gate.sh" if mode == "deliver" else "spike_smoke_cmd"
    stage_status = "running" if is_live else ("passed" if gate_passed else "failed")
    attempt_id = f"live-strike-{strikes}" if is_live else f"strike-{strikes}"
    return {
        "status": status, "mode": mode, "executionBackend": backend,
        "strikes": strikes, "maxStrikes": 2, "stopReason": stop_reason,
        "bountyFile": f"/mock/repo/.bounties/{bid}.bounty.md",
        "objective": objective,
        "hardInvariants": ["Zero modification to protected paths", "All existing unit tests remain green"],
        "full_worktree_path": wt,
        "raw_stdout": stdout, "raw_stderr": stderr, "stack_trace": stack,
        "transcript": transcript, "diff": patch,
        "lastGateReport": {
            "bountyId": bid, "strike": strikes, "stage": gate_stage, "passed": gate_passed,
            "exitCode": gate_exit, "reason": gate_reason, "command": verify_cmd,
            "durationMs": 420 if is_live else 1840, "diagnostics": gate_diag, "createdAt": ts,
        },
        "heartbeat": heartbeat,
        "gateStages": [
            {"id": gate_stage, "label": "Agent Runner" if is_live else "Merge Gate", "status": stage_status,
             "exitCode": None if is_live else gate_exit, "durationMs": 420 if is_live else 1840, "detail": gate_reason}
        ],
        "diffSummary": _diff_summary(file_path, patch, adds, dels, change_type),
        "logAttempts": [{
            "attemptId": attempt_id, "strike": strikes, "kind": "strike", "verifyIndex": None,
            "label": f"{'Live · ' if is_live else ''}Attempt {min(strikes + 1, 2)}/2",
            "stage": gate_stage, "passed": gate_passed, "isLive": is_live,
            "exitCode": None if is_live else gate_exit, "runnerExitCode": None if is_live else 0,
            "runnerDurationMs": 135000 if is_live else 42000, "gateDurationMs": 0 if is_live else 1840,
            "runnerStdout": stdout, "runnerStderr": stderr, "gateStdout": "" if is_live else gate_diag,
            "gateStderr": "" if gate_passed else stderr, "createdAt": ts,
        }],
        "transcriptEntries": [{
            "attemptId": attempt_id, "strike": strikes, "maxStrikes": 2, "kind": "strike",
            "verifyIndex": None, "status": stage_status, "retryable": not gate_passed,
            "timeoutKind": None, "resumeStrategy": "fresh", "promptSummary": title,
            "runnerExitCode": None if is_live else 0, "runnerDurationMs": 135000 if is_live else 42000,
            "gateStage": gate_stage, "gatePassed": gate_passed, "gateExitCode": None if is_live else gate_exit,
            "gateDurationMs": 0 if is_live else 1840, "verdictReason": gate_reason,
            "startedAt": ts, "completedAt": None if is_live else ts,
            "steps": [
                {"timestamp": ts, "actor": "runner", "kind": "prompt", "summary": f"Started {bid}", "detail": title},
                {"timestamp": ts, "actor": "@coordinator", "kind": "tool", "summary": f"Edit {file_path or 'worktree'}", "detail": gate_reason},
            ],
        }],
        "handoff": {
            "available": handoff_available,
            "executionBackend": backend,
            "handoffPath": handoff_path,
            "handoffUpdatedAt": ts if handoff_path else None,
            "sessionId": sid,
            "cliResumeCommand": None if (is_desktop or not handoff_available) else f"cd {wt} && agy --resume {sid}",
            "handoffPrompt": None if not handoff_available else f"Read .gate_artifacts/HANDOFF.md in this worktree to inspect bounty {bid} ({mode}).",
            "gateFixPrompt": gate_fix_prompt,
            "desktopConversationTitle": f"[{bid}] {title}" if is_desktop else None,
            "desktopConversationUrl": f"conversation://{sid}" if is_desktop else None,
            "verifyCommand": verify_cmd,
            "changedFiles": [file_path] if file_path else [],
        },
    }


_PATCH_SANDBOX = "diff --git a/lens_data/bounty/sandbox.py b/lens_data/bounty/sandbox.py\n--- a/lens_data/bounty/sandbox.py\n+++ b/lens_data/bounty/sandbox.py\n@@ -1,2 +1,3 @@\n+# sandbox cleanup refinement\n"
_PATCH_DECODER = "diff --git a/decoder.py b/decoder.py\n--- a/decoder.py\n+++ b/decoder.py\n@@ -1,2 +1,3 @@\n+sig = payload['signature']\n"
_PATCH_NOTES = "diff --git a/notes.md b/notes.md\n--- /dev/null\n+++ b/notes.md\n@@ -0,0 +1,2 @@\n+# Explore Spike\n+Compact 420px layout notes\n"
_PATCH_MODELS = "diff --git a/lens_data/bounty/models.py b/lens_data/bounty/models.py\n--- a/lens_data/bounty/models.py\n+++ b/lens_data/bounty/models.py\n@@ -1,2 +1,3 @@\n+# realpath deterministic hash\n"

_MOCK_INSPECT_BY_ID: Dict[str, Dict[str, Any]] = {
    "dlv-run-001": _make_inspect(
        "dlv-run-001", status="RUNNING", mode="deliver", backend="desktop_native",
        title="Restore worktree read-only locks before removal",
        objective="Refactor worktree cleanup path to restore read-only locks before force removal.",
        file_path="lens_data/bounty/sandbox.py", patch=_PATCH_SANDBOX, adds=1,
        stdout="[runner] strike=0 executing fast checks...\n[runner] editing sandbox.py\n",
        transcript="Attempt 1: runner started in isolated worktree dlv-run-001.",
        gate_stage="runner", gate_passed=False, gate_exit=0, gate_reason="Runner in progress",
        gate_diag="Executing attempt 1...", ts="2026-12-02T10:00:05.000000Z",
        heartbeat=_hb(0, "2026-12-02T10:00:00.000000Z", "2026-12-02T10:00:05.000000Z", "worktree_fs", 4, 135, 68),
        gate_fix_prompt=f"Outer gate check pending for `dlv-run-001` in `{_WT_BASE}/dlv-run-001`.",
    ),
    "exp-run-002": _make_inspect(
        "exp-run-002", status="RUNNING", mode="explore", backend="headless_cli",
        title="Prototype zero-copy diff streamer",
        objective="Prototype a zero-copy diff streamer for large worktree patches.",
        stdout="[runner] prototyping diff streamer...\n",
        transcript="Attempt 1: explore runner active.",
        gate_stage="runner", gate_passed=False, gate_exit=0, gate_reason="Runner in progress",
        gate_diag="Executing attempt 1...", ts="2026-12-02T10:01:00.000000Z",
        heartbeat=_hb(0, "2026-12-02T10:00:40.000000Z", "2026-12-02T10:01:00.000000Z", "stdout", 2, 42, 44),
    ),
    "dlv-blocked-001": _make_inspect(
        "dlv-blocked-001", status="GATE_BLOCKED", mode="deliver", backend="headless_cli",
        title="Strict schema validation for external webhook payload decoders",
        objective="Add strict schema validation for external webhook payload decoders.",
        strikes=2, stop_reason="max_strikes_exhausted",
        file_path="decoder.py", patch=_PATCH_DECODER, adds=1,
        stdout="[runner] ran unit tests\n",
        stderr="AssertionError: 500 != 400: Unhandled KeyError('signature')\n",
        stack="Traceback (most recent call last):\n  File \"decoder.py\", line 12\nKeyError: 'signature'\n",
        transcript="Attempt 2 failed merge_gate on unit_tests.",
        gate_stage="unit_tests", gate_passed=False, gate_exit=1,
        gate_reason="AssertionError: 500 != 400 in test_decoder_strict_mode",
        gate_diag="AssertionError: 500 != 400: Unhandled KeyError('signature') during strict webhook decoding",
        ts="2026-12-02T10:05:12.000000Z",
        handoff_path=f"{_WT_BASE}/dlv-blocked-001/.gate_artifacts/HANDOFF.md",
        gate_fix_prompt=f"Outer gate failed on `merge_gate` (exit 1) in `{_WT_BASE}/dlv-blocked-001`: Unhandled KeyError('signature').",
    ),
    "dlv-ready-001": _make_inspect(
        "dlv-ready-001", status="READY_TO_MERGE", mode="deliver", backend="desktop_native",
        title="Linear cherry-pick fallback when repo HEAD advances",
        objective="Implement linear cherry-pick fallback when target repo HEAD advances.",
        file_path="lens_data/bounty/sandbox.py", patch=_PATCH_SANDBOX, adds=1,
        stdout="[runner] implemented linear cherry-pick fallback\n",
        transcript="Attempt 1 passed merge_gate cleanly.",
        gate_stage="merge_gate", gate_passed=True, gate_exit=0, gate_reason="All checks passed",
        gate_diag="Merge gate passed (0 violations)", ts="2026-12-02T10:12:00.000000Z",
    ),
    "exp-triage-002": _make_inspect(
        "exp-triage-002", status="AWAITING_TRIAGE", mode="explore", backend="headless_cli",
        title="Spike compact 420px layout density tokens",
        objective="Explore compact 420px mobile density tokens without breaking desktop layout.",
        file_path="notes.md", patch=_PATCH_NOTES, adds=2, change_type="added",
        stdout="[runner] explore spike complete\n",
        transcript="Explore smoke passed cleanly.",
        gate_stage="spike_smoke", gate_passed=True, gate_exit=0, gate_reason="Explore smoke passed",
        gate_diag="Smoke passed", ts="2026-12-02T10:13:00.000000Z",
    ),
    "dlv-merged-003": _make_inspect(
        "dlv-merged-003", status="MERGED", mode="deliver", backend="headless_cli",
        title="Deterministic repo-hash via realpath",
        objective="Normalize repo root with realpath before hashing.",
        file_path="lens_data/bounty/models.py", patch=_PATCH_MODELS, adds=1,
        stdout="[runner] merged commit a1b2c3d4\n",
        transcript="Merged cleanly into main.",
        gate_stage="merge_gate", gate_passed=True, gate_exit=0, gate_reason="Merged a1b2c3d4",
        gate_diag="All checks passed", ts="2026-12-02T09:50:00.000000Z",
        session_id="sess-repo-main-001", handoff_available=False,
    ),
}


def _strip_forbidden(items: List[Dict[str, Any]], *, repo_path: str = "/mock/repo") -> List[Dict[str, Any]]:
    default_repo_name = pathlib.Path(repo_path).name or "local-repo"
    cleaned: List[Dict[str, Any]] = []
    for item in items:
        row = {k: copy.deepcopy(v) for k, v in item.items() if k not in FORBIDDEN_CARD_FIELDS}
        row.setdefault("parentId", None)
        row.setdefault("dagId", None)
        row.setdefault("dependsOn", [])
        row.setdefault("blockedBy", None)
        row.setdefault("stopReason", "")
        row.setdefault("openAnnotationsCount", 0)
        row.setdefault("attentionCategory", None)
        row.setdefault("repoPath", repo_path)
        row.setdefault("repoName", pathlib.Path(str(row["repoPath"])).name or default_repo_name)
        cleaned.append(row)
    return cleaned


def _metrics(revert: float, lat: float, purge: float, locked: bool, **counts: int) -> Dict[str, Any]:
    base_counts = {
        "total": 0, "running": 0, "paused": 0, "readyToMerge": 0, "awaitingTriage": 0,
        "gateBlocked": 0, "merged": 0, "mergedEver": 0, "purged": 0, "reverted": 0,
    }
    base_counts.update(counts)
    return {
        "revertRate": revert, "revertRatePct": round(revert * 100.0, 1),
        "decisionLatencySec": lat, "purgeRatio": purge, "purgeRatioPct": round(purge * 100.0, 1),
        "entryLocked": locked, "counts": base_counts,
    }


def _card(
    bid: str, title: str, mode: str, backend: str, status: str, strikes: int, summary: str,
    created: str, updated: str, *, merge_sha: Optional[str] = None, heartbeat: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "id": bid, "title": title, "mode": mode, "executionBackend": backend,
        "status": status, "strikes": strikes, "maxStrikes": 2, "summaryLine": summary,
        "mergeCommitSha": merge_sha, "impossibleArchived": False,
        "createdAt": created, "updatedAt": updated, "heartbeat": heartbeat,
    }


def _build_fixtures() -> Dict[str, Dict[str, Any]]:
    return {
        "empty": {"metrics": _metrics(0.0, 0.0, 0.0, False), "bounties": []},
        "running": {
            "metrics": _metrics(0.0, 14.5, 0.25, False, total=2, running=2),
            "bounties": [
                _card("dlv-run-001", "Restore worktree read-only locks before removal", "deliver", "desktop_native",
                      "RUNNING", 0, "Running attempt 1/2", "2026-12-02T10:00:00.000000Z", "2026-12-02T10:00:05.000000Z",
                      heartbeat=_hb(0, "2026-12-02T10:00:00.000000Z", "2026-12-02T10:00:05.000000Z", "worktree_fs", 4, 135, 68)),
                _card("exp-run-002", "Prototype zero-copy diff streamer", "explore", "headless_cli",
                      "RUNNING", 0, "Running attempt 1/2", "2026-12-02T10:00:40.000000Z", "2026-12-02T10:01:00.000000Z",
                      heartbeat=_hb(0, "2026-12-02T10:00:40.000000Z", "2026-12-02T10:01:00.000000Z", "stdout", 2, 42, 44)),
            ],
        },
        "blocked_long_error": {
            "metrics": _metrics(0.25, 21.8, 0.333333, True, total=7, gateBlocked=1, merged=3, mergedEver=4, purged=2, reverted=1),
            "bounties": [
                _card("dlv-blocked-001",
                      "Strict schema validation for external webhook payload decoders with extended diagnostic fallback chain",
                      "deliver", "headless_cli", "GATE_BLOCKED", 2,
                      "AssertionError: 500 != 400: Unhandled KeyError('signature') during strict webhook decoding "
                      "after 2 consecutive strikes across unit verification, static ast-grep scan, and merge gate "
                      "contract enforcement — inspect secondary drawer for complete traceback and diff",
                      "2026-12-02T10:02:00.000000Z", "2026-12-02T10:05:12.000000Z"),
            ],
        },
        "ready_race": {
            "metrics": _metrics(0.0, 9.2, 0.5, False, total=3, readyToMerge=1, awaitingTriage=1, merged=1, mergedEver=1, purged=1),
            "bounties": [
                _card("dlv-ready-001", "Linear cherry-pick fallback when repo HEAD advances", "deliver", "desktop_native",
                      "READY_TO_MERGE", 0, "Gate passed on attempt 1", "2026-12-02T10:10:00.000000Z", "2026-12-02T10:12:00.000000Z"),
                _card("exp-triage-002", "Spike compact 420px layout density tokens", "explore", "headless_cli",
                      "AWAITING_TRIAGE", 0, "Explore smoke passed", "2026-12-02T10:11:00.000000Z", "2026-12-02T10:13:00.000000Z"),
                _card("dlv-merged-003", "Deterministic repo-hash via realpath", "deliver", "headless_cli",
                      "MERGED", 0, "Merged a1b2c3d4", "2026-12-02T09:45:00.000000Z", "2026-12-02T09:50:00.000000Z",
                      merge_sha="a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"),
            ],
        },
    }


def _validate_mock_state(mock_state: Optional[str]) -> str:
    state_key = (mock_state or "ready_race").strip()
    if state_key not in VALID_MOCK_STATES:
        raise BountyError("invalid_mock_state", f"Unsupported mockState {state_key!r}; expected one of {VALID_MOCK_STATES}.", status_code=400)
    return state_key


def get_mock_bounties_payload(mock_state: str, *, repo_path: str = "/mock/repo", scope: str = "repo") -> Dict[str, Any]:
    state_key = _validate_mock_state(mock_state)
    entry = _build_fixtures()[state_key]
    eff_scope = "all" if str(scope or "").strip().lower() == "all" else "repo"
    return {
        "ok": True, "repoPath": repo_path, "scope": eff_scope,
        "repos": [{"repoPath": repo_path, "repoName": pathlib.Path(repo_path).name or "local-repo"}],
        "mockState": state_key, "metrics": copy.deepcopy(entry["metrics"]),
        "bounties": _strip_forbidden(entry["bounties"], repo_path=repo_path),
    }


def get_mock_inbox_payload(mock_state: str = "ready_race") -> Dict[str, Any]:
    state_key = _validate_mock_state(mock_state)
    if state_key in ("empty", "running"):
        return {"ok": True, "count": 0, "criticalCount": 0, "highCount": 0, "items": []}
    items: List[Dict[str, Any]] = []
    for b in get_mock_bounties_payload(state_key)["bounties"]:
        st = str(b.get("status") or "")
        if st not in ("GATE_BLOCKED", "PAUSED", "READY_TO_MERGE", "AWAITING_TRIAGE"):
            continue
        is_blocked = st == "GATE_BLOCKED"
        items.append({
            "attentionId": f"mock-att-{b['id']}", "bountyId": b["id"], "bountyTitle": b["title"],
            "bountyStatus": st, "mode": b["mode"],
            "category": "gate_blocked" if is_blocked else "ready_for_decision",
            "severity": "high" if is_blocked else "normal",
            "ruleId": "gate_blocked" if is_blocked else "",
            "title": f"{'Gate blocked' if is_blocked else 'Ready for decision'}: {b['title']}",
            "detail": b["summaryLine"], "evidence": {},
            "allowedActions": ["retry", "terminate"] if is_blocked else (["merge", "terminate"] if b["mode"] == "deliver" else ["terminate"]),
            "createdAt": b["updatedAt"],
        })
    return {"ok": True, "count": len(items), "criticalCount": 0, "highCount": sum(1 for i in items if i["severity"] == "high"), "items": items}


def get_mock_linkage_payload(bounty_id: str) -> Dict[str, Any]:
    return {"ok": True, "bountyId": bounty_id, "byFile": {}, "byAttempt": {}, "bySession": {}, "annotations": []}


def get_mock_gate_policy_payload(*, repo_path: str = "/mock/repo") -> Dict[str, Any]:
    return {
        "ok": True, "repoPath": repo_path, "manifestFound": True, "manifestPath": f"{repo_path}/.harness/manifest.json",
        "protectedPaths": [".harness/", "tests/", "AGENTS.md"],
        "commands": {
            "mergeGateCmd": "./.harness/merge_gate.sh", "fastGateCmd": "./.harness/fast_gate.sh",
            "spikeSmokeCmd": "./.harness/spike_smoke.sh", "visualProbeCmd": "python3 -B scripts/visual_probe.py",
        },
        "stages": [
            {"id": sid, "label": lbl, "description": desc}
            for sid, lbl, desc in (
                ("anti_tamper", "Anti-Tamper", "Verifies protected harness and test files were not altered."),
                ("repo_hygiene", "Repo Hygiene", "Blocks caches, local databases, PII, and retired legacy paths."),
                ("ast_grep", "ast-grep Rules", "Enforces structural lint rules across Python and TypeScript."),
                ("typecheck", "TypeScript Check", "Runs strict tsc --noEmit verification on the web bundle."),
                ("vite_build", "Vite Build", "Compiles production frontend assets cleanly with zero warnings."),
                ("unit_tests", "Python Unit Suite", "Executes the non-vacuous unittest suite with zero skipped tests."),
                ("ui_smoke", "UI Smoke Probe", "Checks desktop (1440x900) and mobile (390x844) layouts and contrast."),
            )
        ],
        "astGrepRules": [
            {"id": "no-except-pass-py", "severity": "error", "message": "Do not swallow exceptions with 'except ...: pass'.", "files": ["lens_data/**/*.py", ".harness/**/*.py", "tests/**/*.py"], "language": "python"},
            {"id": "no-unittest-skip-py", "severity": "error", "message": "Do not add @unittest.skip decorators.", "files": ["tests/**/*.py", "lens_data/**/*.py", ".harness/**/*.py"], "language": "python"},
            {"id": "ui-no-raw-telemetry-fields-tsx", "severity": "error", "message": "Primary Bounty surface components must not reference raw telemetry fields.", "files": ["web/src/components/BountyHall.tsx", "web/src/components/BountyCard.tsx"], "language": "tsx"},
        ],
        "visualProbeAvailable": True, "visualProbeReason": None,
    }


def get_mock_inspect_payload(bounty_id: str, mock_state: Optional[str] = None) -> Dict[str, Any]:
    if mock_state is not None and mock_state.strip():
        _validate_mock_state(mock_state)
    detail = _MOCK_INSPECT_BY_ID.get(bounty_id)
    if detail is None:
        raise BountyNotFoundError(bounty_id)
    payload = copy.deepcopy(detail)
    payload.update({"ok": True, "id": bounty_id})
    payload.setdefault("revision", f"mockrev-{bounty_id[:8]}")
    payload.setdefault("executionPolicy", "turbo")
    payload.setdefault("latestCheckpoint", None)
    payload.setdefault("visualProbeAvailable", True)
    payload.setdefault("visualProbeReason", None)
    if "visualArtifacts" not in payload:
        has_diff = bool((payload.get("diffSummary") or {}).get("filesChanged"))
        payload["visualArtifacts"] = [
            {"attemptId": "strike-0", "viewport": vp, "route": "/?mockState=ready_race",
             "baseUrl": MOCK_BASE_PNG_DATA_URI, "headUrl": MOCK_HEAD_PNG_DATA_URI, "capturedAt": "2026-12-02T10:12:00Z"}
            for vp in ("1440x900", "390x844")
        ] if has_diff else []
    return payload


def get_mock_preflight_payload(*, repo_path: str = "/mock/repo") -> Dict[str, Any]:
    return {
        "ok": True, "ready": True, "repoPath": repo_path, "agentLensHome": "/mock/agent-lens",
        "runnerCmd": "/mock/repo/scripts/bounty_runner.sh", "detectedClis": ["agy"],
        "desktopNativeAvailable": True, "desktopProjectId": "proj-mock-agent-lens", "defaultBackend": "desktop_native",
        "checks": [
            {"id": cid, "label": lbl, "status": "ok", "detail": det, "hint": ""}
            for cid, lbl, det in (
                ("git_repo", "Git Repository", "Mock repository ready"),
                ("harness_manifest", "Harness Manifest", "Loaded .harness/manifest.json"),
                ("desktop_native", "Antigravity Desktop Native", "Mock Desktop ConversationService reachable"),
                ("coding_cli", "Headless Coding CLI", "Detected CLI(s): agy"),
                ("node_tooling", "Node.js & npm", "node and npm available"),
                ("ast_grep", "ast-grep Policy Engine", "Found ast-grep"),
                ("ledger_db", "Ledger SQLite WAL", "Mock WAL mode"),
            )
        ],
    }


_MOCK_PREVIEW_FILES: Dict[str, str] = {
    "/mock/.gemini/GEMINI.md": "# Global Engineering Guardrails\n\n- Local files and native configs are the single source of truth.\n- Keep changes scoped, deterministic, and verifiable.\n",
    "/mock/repo/AGENTS.md": "# Agent Lens Repository Rules\n\n- Zero DB & Read-Only Observation for session inspection.\n- Keep Bounty Hall cards concise and monochrome by default.\n",
    "/mock/.local/share/agent-lens/skill-store/frontend-design/SKILL.md": "---\nname: frontend-design\ndescription: Design and build polished web interfaces.\n---\n\n# Frontend Design\n",
    "/mock/repo/.agents/skills/frontend-design/SKILL.md": "---\nname: frontend-design\ndescription: Workspace copy of frontend-design skill.\n---\n\n# Frontend Design (Workspace Copy)\n",
    "/mock/.gemini/antigravity/builtin/skills/run-workflow/SKILL.md": "---\nname: run-workflow\ndescription: Orchestrate multi-stage agent workflows.\n---\n\n# Run Workflow\n",
    f"{_WT_BASE}/dlv-ready-001/lens_data/bounty/sandbox.py": "# Mock sandbox.py preview\ndef cherry_pick_linear(repo_root, branch_name):\n    return True\n",
    f"{_WT_BASE}/dlv-blocked-001/decoder.py": "# Mock decoder.py preview\ndef decode_webhook(payload):\n    return payload['signature']\n",
}


def _build_mock_global_baseline() -> Dict[str, Any]:
    return {
        "permanentLines": 48,
        "items": [
            {"id": "global:rule:gemini-md", "kind": "rule", "title": "GEMINI.md", "subtitle": "Global Rules · 24 lines",
             "displayPath": "~/.gemini/GEMINI.md", "fullPath": "/mock/.gemini/GEMINI.md", "scope": "global", "lines": 24,
             "excerpt": "Local files and native configs are the single source of truth.", "fileUrl": "file:///mock/.gemini/GEMINI.md",
             "origin": "custom", "originLabel": "Custom"},
            {"id": "global:skill:run-workflow", "kind": "skill", "title": "run-workflow", "subtitle": "Built-in Skill · 24 lines",
             "displayPath": "~/.gemini/antigravity/builtin/skills/run-workflow/SKILL.md",
             "fullPath": "/mock/.gemini/antigravity/builtin/skills/run-workflow/SKILL.md", "scope": "global", "lines": 24,
             "excerpt": "Orchestrate multi-stage agent workflows with parallel fan-out.",
             "fileUrl": "file:///mock/.gemini/antigravity/builtin/skills/run-workflow/SKILL.md",
             "origin": "official", "originLabel": "Built-in"},
        ],
    }


def _build_mock_workspaces() -> List[Dict[str, Any]]:
    agents_mount = {
        "id": "mount:repo:agents-md", "shortName": "AGENTS.md", "kind": "rule", "kindLabel": "Workspace Rule", "lines": 36,
        "displayPath": "agent-lens/AGENTS.md", "fullPath": "/mock/repo/AGENTS.md",
        "description": "Repository engineering rules and validation checklist",
        "excerpt": "Zero DB & Read-Only Observation for session inspection.", "fileUrl": "file:///mock/repo/AGENTS.md",
        "origin": "custom", "originLabel": "Custom",
    }
    wt_specs = [
        ("dlv-ready-001", "deliver", 0, [{**agents_mount, "id": "mount:wt-ready:agents-md", "displayPath": "worktrees/deadbeef0001/dlv-ready-001/AGENTS.md", "description": "Inherited repository rules"}]),
        ("exp-triage-002", "explore", 0, []),
        ("dlv-blocked-001", "deliver", 0, []),
        ("dlv-run-001", "deliver", 1, []),
        ("exp-run-002", "explore", 1, []),
    ]
    return [
        {
            "id": "ws-mock-repo", "label": "agent-lens", "relPath": "agent-lens", "fullPath": "/mock/repo",
            "domain": "Engineering", "branch": "main", "mountedCount": 2, "sessionCount": 1, "runningSessionCount": 0,
            "summary": "Primary local repository workspace",
            "mounts": [
                agents_mount,
                {"id": "mount:repo:frontend-design", "shortName": "frontend-design", "kind": "skill", "kindLabel": "Workspace Skill", "lines": 42,
                 "displayPath": "agent-lens/.agents/skills/frontend-design/SKILL.md", "fullPath": "/mock/repo/.agents/skills/frontend-design/SKILL.md",
                 "description": "Design and build polished web interfaces", "excerpt": "Craft restrained, tactile interfaces.",
                 "fileUrl": "file:///mock/repo/.agents/skills/frontend-design/SKILL.md", "origin": "external", "originLabel": "External"},
            ],
        },
        *[
            {"id": f"ws-wt-{bid}", "label": bid, "relPath": f"worktrees/deadbeef0001/{bid}", "fullPath": f"{_WT_BASE}/{bid}",
             "domain": "Bounty Worktree", "branch": f"bounty/{mode}/{bid}", "mountedCount": 1, "sessionCount": 1,
             "runningSessionCount": running, "summary": f"Isolated worktree for bounty {bid}", "mounts": mounts}
            for bid, mode, running, mounts in wt_specs
        ],
    ]


def _build_mock_audit_findings() -> List[Dict[str, Any]]:
    return [{
        "id": "audit:mock-symlink-001", "severity": "warn", "category": "symlink_skill_ignored",
        "title": "Workspace skill copy check", "detail": "Demo mock finding in read-only --mock-only mode (no host files touched).",
        "path": "/mock/repo/.agents/skills/frontend-design/SKILL.md",
        "suggestedAction": "Review workspace skill copy projection in ManageView.",
        "fixable": False, "fixAction": "", "fixLabel": "", "fixPayload": {},
    }]


def _build_mock_sessions() -> List[Dict[str, Any]]:
    specs = [
        ("sess-dlv-ready-001", "ws-wt-dlv-ready-001", "dlv-ready-001", "Linear cherry-pick fallback when repo HEAD advances",
         "swarm", "idle", "3m ago", "2026-12-02T10:12:00Z", 18, 2, "bounty_exec", 0, 48.2, 1, 0, "none",
         {"kind": "ready", "label": "Ready", "bountyId": "dlv-ready-001", "strike": 0, "maxStrikes": 2}, (1, 14, 3)),
        ("sess-exp-triage-002", "ws-wt-exp-triage-002", "exp-triage-002", "Spike compact 420px layout density tokens",
         "single", "idle", "2m ago", "2026-12-02T10:13:00Z", 9, 0, "bounty_exec", 0, 21.5, 1, 0, "none",
         {"kind": "ready", "label": "Awaiting Triage", "bountyId": "exp-triage-002", "strike": 0, "maxStrikes": 2}, (1, 18, 2)),
        ("sess-dlv-blocked-001", "ws-wt-dlv-blocked-001", "dlv-blocked-001", "Strict schema validation for webhook payload decoders",
         "subagent", "idle", "10m ago", "2026-12-02T10:05:12Z", 24, 1, "bounty_exec", 1, 94.0, 1, 1, "danger",
         {"kind": "blocked", "label": "Blocked: unit_tests", "stage": "unit_tests", "bountyId": "dlv-blocked-001", "strike": 1, "maxStrikes": 2}, (1, 9, 4)),
        ("sess-dlv-run-001", "ws-wt-dlv-run-001", "dlv-run-001", "Restore worktree read-only locks before removal",
         "swarm", "running", "just now", "2026-12-02T10:14:55Z", 11, 1, "bounty_exec", 0, 19.4, 1, 0, "none",
         {"kind": "running", "label": "Running", "bountyId": "dlv-run-001", "strike": 0, "maxStrikes": 2}, (1, 12, 0)),
        ("sess-exp-run-002", "ws-wt-exp-run-002", "exp-run-002", "Prototype zero-copy diff streamer",
         "single", "running", "just now", "2026-12-02T10:14:40Z", 6, 0, "bounty_exec", 0, 12.1, 0, 0, "none",
         {"kind": "running", "label": "Running", "bountyId": "exp-run-002", "strike": 0, "maxStrikes": 2}, (0, 0, 0)),
        ("sess-repo-main-001", "ws-mock-repo", "agent-lens", "Deterministic repo-hash via realpath",
         "swarm", "idle", "25m ago", "2026-12-02T09:50:00Z", 14, 1, "human", None, 36.8, 1, 0, "none",
         {"kind": "idle", "label": "Idle"}, None),
    ]
    out: List[Dict[str, Any]] = []
    for sid, wsid, wslbl, obj, mode, st, ago, iso, steps, ch, skind, strike, dur, mfiles, acnt, asev, outcome, wdiff in specs:
        bid = wslbl if skind == "bounty_exec" else "dlv-merged-003"
        row: Dict[str, Any] = {
            "id": sid, "workspaceId": wsid, "workspaceLabel": wslbl, "title": f"[{bid}] {obj}",
            "mode": mode, "modeLabel": f"Swarm ({ch + 1})" if mode == "swarm" else mode.title(), "status": st, "statusLabel": st.title(),
            "timeAgo": ago, "lastModifiedIso": iso, "stepCount": steps, "childCount": ch,
            "sourceApp": "antigravity", "sessionKind": skind, "linkedCardId": bid,
            "durationSec": dur, "modifiedFileCount": mfiles, "anomalyCount": acnt,
            "anomalySeverity": asev, "issueCategory": "error" if acnt > 0 else "none",
            "issueCounts": {"error": acnt, "timeout": 0, "permission": 0, "benign": 1},
            "outcome": outcome,
        }
        if skind == "bounty_exec":
            row.update({"bountyObjective": obj, "attemptStrike": strike, "attemptMaxStrikes": 2})
        if wdiff is not None:
            row["worktreeDiffSummary"] = {"bountyId": bid, "filesChanged": wdiff[0], "totalAdditions": wdiff[1], "totalDeletions": wdiff[2], "truncated": False}
        out.append(row)
    return out


def get_mock_snapshot_payload(mock_state: Optional[str] = None, *, limit: Optional[int] = None, include_system: bool = False) -> Dict[str, Any]:
    if mock_state is not None and mock_state.strip():
        _validate_mock_state(mock_state)
    sessions = _build_mock_sessions()
    return {
        "schemaVersion": 2, "scannedAt": _MOCK_SCANNED_AT,
        "dataSource": {
            "dbConnected": False, "brainRoots": ["/mock/.gemini/antigravity/brain"],
            "sessionTotal": len(sessions), "runningCount": sum(1 for s in sessions if s["status"] == "running"),
            "hiddenSystemCount": 0,
        },
        "globalBaseline": _build_mock_global_baseline(),
        "workspaces": _build_mock_workspaces(),
        "sessions": sessions[:limit] if limit and limit > 0 else sessions,
        "auditFindings": _build_mock_audit_findings(),
    }


def get_mock_session_detail_payload(session_id: str) -> Optional[Dict[str, Any]]:
    summary = {s["id"]: s for s in _build_mock_sessions()}.get(session_id)
    if summary is None:
        return None
    ws = {w["id"]: w for w in _build_mock_workspaces()}.get(summary["workspaceId"])
    ws_full = ws["fullPath"] if ws else "/mock/repo"
    linked_id = summary.get("linkedCardId") or session_id
    is_blocked = summary["id"] == "sess-dlv-blocked-001"
    is_running = summary["status"] == "running"
    mod_rel = "decoder.py" if is_blocked else "lens_data/bounty/sandbox.py"
    mod_full = f"{ws_full}/{mod_rel}"

    roster = [{
        "id": f"coord:{session_id}", "handle": "@coordinator", "role": "Coordinator", "model": "gemini-2.5-pro",
        "status": "Working" if is_running else "Idle", "stepCount": summary["stepCount"], "sleeping": not is_running,
        "isVerifier": False, "conversationId": session_id,
        "brief": f"Coordinate isolated execution for {linked_id}", "detail": f"Workspace: {ws_full}",
    }]
    if summary["childCount"] > 0:
        roster.append({
            "id": f"worker:{session_id}", "handle": "@runner", "role": "Worker", "model": "gemini-2.5-pro",
            "status": "Working" if is_running else "Waiting", "stepCount": max(1, summary["stepCount"] // 2),
            "sleeping": not is_running, "isVerifier": False, "conversationId": f"{session_id}-worker-1",
            "brief": f"Implement scoped changes in {ws_full}", "detail": "Isolated worktree execution",
        })
    if summary["childCount"] > 1:
        roster.append({
            "id": f"verifier:{session_id}", "handle": "@gate-verifier", "role": "Verifier", "model": "gemini-2.5-pro",
            "status": "Waiting", "stepCount": 4, "sleeping": True, "isVerifier": True,
            "conversationId": f"{session_id}-verifier-1", "brief": "Run merge_gate and verify zero tampering",
            "detail": "All checks verified cleanly",
        })

    dur_sec = float(summary.get("durationSec") or 48.0)
    osc_lanes = [
        {
            "id": f"lane-{rm['handle'].lstrip('@')}",
            "handle": rm["handle"],
            "role": rm["role"],
            "status": rm["status"],
            "isRunning": is_running and idx == 0,
            "stepCount": rm["stepCount"],
            "intervals": [{
                "startPct": round(idx * 14.0, 1),
                "endPct": 100.0 if (is_running and idx == 0) else round(min(96.0, 58.0 + idx * 18.0), 1),
                "state": "error" if (is_blocked and idx == 0) else ("live" if (is_running and idx == 0) else "active"),
            }],
            "events": (
                [
                    {"id": f"{rm['handle']}:wake:2", "kind": "wake", "pct": 18.0, "offsetSec": round(dur_sec * 0.18, 1), "stepIndex": 2, "turnIndex": 1, "label": "frontend-design", "summary": "Awakened frontend-design", "cmd": "", "exitCode": None, "stderrExcerpt": ""},
                    *([{"id": f"{rm['handle']}:error:22", "kind": "error", "pct": 74.0, "offsetSec": round(dur_sec * 0.74, 1), "stepIndex": 22, "turnIndex": 1, "label": "Exit 1", "summary": "AssertionError: 500 != 400 in test_decoder_strict_mode", "cmd": "./.harness/merge_gate.sh", "exitCode": 1, "stderrExcerpt": "AssertionError: 500 != 400: Unhandled KeyError('signature')"}] if is_blocked else []),
                ]
                if idx == 0 else []
            ),
        }
        for idx, rm in enumerate(roster)
    ]
    osc_steps = [
        {
            "id": "@coordinator:2", "pct": 18.0, "offsetSec": round(dur_sec * 0.18, 1), "handle": "@coordinator", "role": "Coordinator",
            "turnIndex": 1, "stepIndex": 2, "category": "wake", "summary": "Awakened frontend-design and updated target module",
            "activeSkills": ["AGENTS.md", "frontend-design"], "toolNames": ["view_file", "replace_file_content"],
            "cmd": "", "exitCode": None, "stderrExcerpt": "", "touchedFiles": [mod_rel], "durationSec": 3.2,
        },
        *([{
            "id": "@coordinator:22", "pct": 74.0, "offsetSec": round(dur_sec * 0.74, 1), "handle": "@coordinator", "role": "Coordinator",
            "turnIndex": 1, "stepIndex": 22, "category": "error", "summary": "AssertionError: 500 != 400 in test_decoder_strict_mode",
            "activeSkills": ["AGENTS.md", "frontend-design"], "toolNames": ["run_command"],
            "cmd": "./.harness/merge_gate.sh", "exitCode": 1, "stderrExcerpt": "AssertionError: 500 != 400: Unhandled KeyError('signature')",
            "touchedFiles": [mod_rel], "durationSec": 4.8,
        }] if is_blocked else []),
    ]
    return {
        **copy.deepcopy(summary), "schemaVersion": 2, "primaryModel": "gemini-2.5-pro", "modelsUsed": ["gemini-2.5-pro"],
        "tokenStats": {"inputTokens": 42500, "cacheReadTokens": 31200, "outputTokens": 4820, "cacheHitRate": 0.734},
        "tokenBudget": {"rulesTokens": 1820, "skillsTokens": 2460, "mcpTokens": 980, "otherTokens": 3440, "totalTokens": 5260, "rulesBudget": 15000, "otherBudget": 25000, "totalBudget": 40000, "rulesPct": 12.1, "otherPct": 13.8, "totalPct": 13.2},
        "diagnosticVerdict": "1 unresolved error(s)" if is_blocked else (f"Live run active ({len(roster)} member(s))" if is_running else "Clean run · 1 file(s) changed"),
        "awakened": [
            {"id": "aw:agents-md", "name": "AGENTS.md", "scope": "workspace", "scopeLabel": "Workspace Rule",
             "triggered": True, "triggerKind": "auto_injected", "triggerLabel": "Auto-injected", "origin": "custom", "originLabel": "Custom",
             "stateText": "Auto-injected at session start", "path": "/mock/repo/AGENTS.md", "reason": "Workspace rule loaded for execution guardrails",
             "excerpt": "Zero DB & Read-Only Observation for session inspection.", "fileUrl": "file:///mock/repo/AGENTS.md"},
            {"id": "aw:frontend-design", "name": "frontend-design", "scope": "workspace", "scopeLabel": "Workspace Skill",
             "triggered": True, "triggerKind": "invoked", "triggerLabel": "Called in run", "origin": "external", "originLabel": "External",
             "stateText": "Invoked during run", "path": "/mock/repo/.agents/skills/frontend-design/SKILL.md", "reason": "Loaded skill instructions during task execution",
             "excerpt": "Craft restrained, tactile interfaces without layout shift.", "fileUrl": "file:///mock/repo/.agents/skills/frontend-design/SKILL.md"},
            {"id": "aw:run-workflow", "name": "run-workflow", "scope": "builtin", "scopeLabel": "Built-in Skill",
             "triggered": False, "triggerKind": "dormant", "triggerLabel": "Dormant", "origin": "official", "originLabel": "Built-in",
             "stateText": "Idle in this run", "path": "/mock/.gemini/antigravity/builtin/skills/run-workflow/SKILL.md", "reason": "Available globally but not invoked",
             "excerpt": "Orchestrate multi-stage agent workflows with parallel fan-out.", "fileUrl": "file:///mock/.gemini/antigravity/builtin/skills/run-workflow/SKILL.md"},
        ],
        "turns": [{
            "id": f"{session_id}:turn:1", "turnIndex": 1, "timestamp": "10:10",
            "userPrompt": f"Execute bounty {linked_id} inside {ws_full}", "fullPrompt": f"Execute bounty {linked_id} inside {ws_full}",
            "slashCommand": "", "stepRange": "1-9", "models": ["gemini-2.5-pro"],
            "triggeredSkills": [{"id": "aw:frontend-design", "name": "frontend-design", "origin": "external", "originLabel": "External", "step": 2, "path": "/mock/repo/.agents/skills/frontend-design/SKILL.md"}],
            "toolCallCount": 6, "artifactsTouched": [mod_rel], "durationSec": 18.4, "filesModified": [mod_rel],
            "errorCount": 1 if is_blocked else 0, "errorSummaries": ["AssertionError: 500 != 400"] if is_blocked else [],
            "hasAnomaly": is_blocked, "severity": "danger" if is_blocked else "none",
        }],
        "roster": roster,
        "boardPosts": [{"id": f"{session_id}:post:1", "actor": "@coordinator", "target": "@runner", "stepTag": "Step 3", "timestamp": "10:11", "summary": f"Assigned isolated worktree {ws_full}", "detail": f"Run scoped checks for {linked_id}"}],
        "artifacts": [{"id": f"{session_id}:art:1", "title": "AGENTS.md", "subtitle": "Workspace rules reference", "path": "/mock/repo/AGENTS.md", "preview": "Zero DB & Read-Only Observation for session inspection.", "fileUrl": "file:///mock/repo/AGENTS.md"}],
        "filesModified": [{"relPath": mod_rel, "fullPath": mod_full, "editCount": 2, "turnIndices": [1]}],
        "anomalies": [{"id": "anom-blocked-001", "severity": "danger", "kind": "unresolved_error", "title": "Merge gate failed on strike 2", "detail": "AssertionError: 500 != 400 in test_decoder_strict_mode", "turnIndex": 2, "stepIndex": 22}] if is_blocked else [],
        "cardiogram": {
            "bars": [2, 4, 6, 5, 8, 3, 5, 7, 4, 2, 3, 1], "orangeBins": [7] if is_blocked else [],
            "spikes": [{"binIndex": 7, "barIndices": [7], "label": "Gate fail", "cmd": "./.harness/merge_gate.sh", "exitCode": 1, "summary": "AssertionError: 500 != 400", "turnIndex": 1, "stepIndex": 22}] if is_blocked else [],
            "swimlanes": [{"trackLabel": "T1", "handle": "@coordinator", "role": "Coordinator", "segments": [1, 1, 1, 1, 0, 1, 1, 1, 0, 0, 0, 0]}],
            "overflowTracks": 0, "liveTailStart": 10 if is_running else None, "sampleCount": 12,
        },
        "oscilloscope": {
            "durationSec": dur_sec,
            "isRunning": is_running,
            "sparkline": [22, 38, 54, 48, 72, 60, 84, 96, 65, 44, 52, 36, 40, 58, 70, 62, 88, 74, 50, 42, 64, 80, 92, 55, 38, 30, 46, 58, 40, 28, 24, 18],
            "bootItems": [{"id": "aw:agents-md", "name": "AGENTS.md", "scopeLabel": "Workspace Rule", "path": "/mock/repo/AGENTS.md"}],
            "lanes": osc_lanes,
            "steps": osc_steps,
        },
        "equipment": [
            {"id": "eq:agents-md", "name": "AGENTS.md", "kind": "RULE", "state": "active", "usedInRun": True, "badge": "ALWAYS", "scopeLabel": "Workspace", "filePath": "/mock/repo/AGENTS.md"},
            {"id": "eq:frontend-design", "name": "frontend-design", "kind": "SKILL", "state": "active", "usedInRun": True, "badge": "CALLED", "scopeLabel": "Workspace", "filePath": "/mock/repo/.agents/skills/frontend-design/SKILL.md"},
        ],
        "equipmentCounts": {"active": 2, "anomaly": 0, "idle": 1},
        "deliverables": [{"basename": mod_rel.split("/")[-1], "relPath": mod_rel, "fullPath": mod_full, "addLines": 14, "delLines": 3, "editCount": 2, "isArtifact": False, "live": is_running}],
        "tmpFiles": [],
    }


def get_mock_manage_inventory_payload() -> Dict[str, Any]:
    workspaces = _build_mock_workspaces()
    return {
        "defaultWorkspaceId": "ws-mock-repo",
        "storeDir": "/mock/.local/share/agent-lens/skill-store",
        "storeDisplayPath": "~/.local/share/agent-lens/skill-store",
        "configInfo": {
            "settingsPath": "~/.config/agent-lens/settings.json", "backupDisplayPath": "~/.tmp/agent-lens-backups",
            "storeDisplayPath": "~/.local/share/agent-lens/skill-store", "codeRootDisplayPath": "/mock",
        },
        "agentCapabilities": [
            {"id": "antigravity", "label": "Antigravity", "installed": True, "installHint": "", "supportedScopes": ["global", "workspace", "subdir"],
             "targetPath": {"global": "~/.gemini/config/skills.json", "workspace": ".agents/skills/<slug>", "subdir": "<subdir>/.agents/skills/<slug>"},
             "sharedWith": None, "sharedScopes": [], "bridgedGlobal": False},
            {"id": "claude", "label": "Claude Code", "installed": True, "installHint": "", "supportedScopes": ["global", "workspace", "subdir"],
             "targetPath": {"global": "~/.claude/skills/<slug>", "workspace": ".claude/skills/<slug>", "subdir": "<subdir>/.claude/skills/<slug>"},
             "sharedWith": None, "sharedScopes": [], "bridgedGlobal": True},
            {"id": "codex", "label": "Codex", "installed": False, "installHint": "Not detected locally (~/.codex or codex CLI not found)", "supportedScopes": ["global", "workspace", "subdir"],
             "targetPath": {"global": "~/.codex/skills/<slug>", "workspace": ".agents/skills/<slug>", "subdir": "<subdir>/.agents/skills/<slug>"},
             "sharedWith": "antigravity", "sharedScopes": ["workspace", "subdir"], "bridgedGlobal": False},
        ],
        "skills": [
            {"id": "skill:frontend-design", "slug": "frontend-design", "name": "Frontend Design",
             "description": "Design and build polished web interfaces with clean typography and layout.", "origin": "external", "originLabel": "External",
             "storeManaged": True, "hostBundled": False, "canonicalPath": "/mock/.local/share/agent-lens/skill-store/frontend-design",
             "sourceUrl": "https://github.com/example/frontend-design", "lines": 42, "tokens": 640, "preloadTokens": 28, "bodyTokens": 640,
             "excerpt": "Craft restrained, tactile interfaces without layout shift or horizontal overflow.",
             "fileUrl": "file:///mock/.local/share/agent-lens/skill-store/frontend-design/SKILL.md",
             "mounts": [{"scope": "workspace", "workspaceId": "ws-mock-repo", "workspaceLabel": "agent-lens", "relDir": "", "agent": "antigravity", "linkPath": "/mock/repo/.agents/skills/frontend-design", "sharedViaBridge": False, "viaManifest": False, "viaCopy": True, "copyDrifted": False, "copyDriftKind": ""}],
             "sourceKind": "github", "installedAt": "2026-12-01T08:00:00Z", "updatedAt": "2026-12-02T09:00:00Z",
             "remoteCommitSha": "a1b2c3d4", "remoteCommitDate": "2026-12-02T08:30:00Z", "contentSha256": "e3b0c44298fc1c149afbf4c8996fb924",
             "canCheckUpdate": True, "driftedCopyCount": 0, "localModifiedCopyCount": 0,
             "usage": {"globalSessions": 4, "globalCalls": 6, "lastUsedIso": "2026-12-02T10:12:00Z", "byWorkspace": {"ws-mock-repo": {"sessions": 1, "calls": 2, "lastUsedIso": "2026-12-02T09:50:00Z"}}}},
            {"id": "skill:run-workflow", "slug": "run-workflow", "name": "Run Workflow",
             "description": "Orchestrate multi-stage agent workflows with parallel fan-out.", "origin": "official", "originLabel": "Built-in",
             "storeManaged": False, "hostBundled": True, "canonicalPath": "/mock/.gemini/antigravity/builtin/skills/run-workflow", "sourceUrl": "", "lines": 24, "tokens": 380, "preloadTokens": 24, "bodyTokens": 380,
             "excerpt": "Use parallel stages only when tasks are cleanly isolated.",
             "fileUrl": "file:///mock/.gemini/antigravity/builtin/skills/run-workflow/SKILL.md",
             "mounts": [{"scope": "global", "workspaceId": "", "workspaceLabel": "Global", "relDir": "", "agent": "antigravity", "linkPath": "/mock/.gemini/antigravity/builtin/skills/run-workflow", "sharedViaBridge": False, "viaManifest": False, "viaCopy": False, "copyDrifted": False, "copyDriftKind": ""}],
             "sourceKind": "local", "canCheckUpdate": False, "driftedCopyCount": 0, "localModifiedCopyCount": 0,
             "usage": {"globalSessions": 0, "globalCalls": 0, "lastUsedIso": "", "byWorkspace": {}}},
        ],
        "rules": [
            {"id": "rule:global:gemini-md", "title": "Global · GEMINI.md", "scope": "global", "scopeLabel": "Global Rule", "workspaceId": "", "workspaceLabel": "Global", "origin": "custom", "originLabel": "Custom", "path": "/mock/.gemini/GEMINI.md", "displayPath": "~/.gemini/GEMINI.md", "lines": 5, "tokens": 120, "readOnlyOnDisk": True, "content": _MOCK_PREVIEW_FILES["/mock/.gemini/GEMINI.md"], "fileUrl": "file:///mock/.gemini/GEMINI.md"},
            {"id": "rule:ws:agents-md", "title": "agent-lens · AGENTS.md", "scope": "workspace", "scopeLabel": "Workspace Rule", "workspaceId": "ws-mock-repo", "workspaceLabel": "agent-lens", "origin": "custom", "originLabel": "Custom", "path": "/mock/repo/AGENTS.md", "displayPath": "agent-lens/AGENTS.md", "lines": 5, "tokens": 140, "readOnlyOnDisk": True, "content": _MOCK_PREVIEW_FILES["/mock/repo/AGENTS.md"], "fileUrl": "file:///mock/repo/AGENTS.md"},
        ],
        "hooks": [
            {"id": f"hook:workspace:ws-mock-repo:{i}", "name": f"repo-guard:{ev}", "scope": "workspace", "scopeLabel": "Workspace",
             "workspaceId": "ws-mock-repo", "workspaceLabel": "agent-lens", "agent": "antigravity", "eventName": ev,
             "filePath": "/mock/repo/.agents/hooks.json", "displayPath": "agent-lens/.agents/hooks.json",
             "commandSummary": cmd, "command": cmd, "matcher": "", "readOnly": True}
            for i, (ev, cmd) in enumerate((("PreToolUse", "python3 .harness/pre_tool_guard.py"), ("Stop", "./.harness/stage1_hook.sh")), start=1)
        ],
        "workspaces": [
            {"id": w["id"], "label": w["label"], "relPath": w["relPath"], "fullPath": w["fullPath"],
             "isCurrentRepo": w["id"] == "ws-mock-repo",
             "mountedCount": int(w.get("mountedCount") or 0), "sessionCount": int(w.get("sessionCount") or 0), "runningSessionCount": int(w.get("runningSessionCount") or 0),
             "lastActiveIso": _MOCK_SCANNED_AT,
             "isGitRepo": True, "agentsIgnored": False, "gitExcludePath": f"{w['fullPath']}/.git/info/exclude"}
            for w in workspaces
        ],
        "usageTelemetry": {"totalSessions": 6, "runningSessions": 2},
        "auditFindings": _build_mock_audit_findings(),
    }


def get_mock_bundle_export_payload() -> Dict[str, Any]:
    return {
        "ok": True, "filename": "agent-lens-bundle.json", "portableCount": 1, "linkedCount": 0,
        "bundle": {
            "schemaVersion": 1, "kind": "agent-lens-skill-bundle", "exportedAt": _MOCK_SCANNED_AT,
            "skills": [{"slug": "frontend-design", "source": "https://github.com/example/frontend-design", "sourceKind": "github", "scopes": {"global": False, "workspaceNames": ["agent-lens"], "subdirs": []}, "agents": ["antigravity"]}],
            "linkedLocalSkills": [],
        },
    }


def get_mock_preview_payload(raw_path: str, max_lines: int = 100, start_line: int = 1) -> Tuple[int, Dict[str, Any]]:
    if not raw_path or "\x00" in raw_path:
        return 400, {"ok": False, "error": "invalid_path"}
    if not raw_path.startswith("/"):
        return 400, {"ok": False, "error": "absolute_path_required"}
    if not raw_path.startswith("/mock/"):
        return 403, {"ok": False, "error": "path_outside_allowlist"}
    content = _MOCK_PREVIEW_FILES.get(raw_path) or f"# Mock Preview\n\nPath: {raw_path}\n\nServed from pure in-memory --mock-only fixtures.\n"
    all_lines = content.splitlines()
    eff_start = max(1, int(start_line))
    sliced = all_lines[eff_start - 1 : eff_start - 1 + max(1, min(int(max_lines), 500))]
    eff_end = (eff_start + len(sliced) - 1) if sliced else 0
    return 200, {
        "ok": True, "path": raw_path, "fileUrl": f"file://{raw_path}",
        "totalLines": len(all_lines), "startLine": eff_start, "endLine": eff_end,
        "truncated": eff_start > 1 or eff_end < len(all_lines), "content": "\n".join(sliced),
    }


def _build_mock_matters_catalog() -> Tuple[List[Dict[str, Any]], Dict[str, List[Dict[str, Any]]], List[Dict[str, Any]]]:
    t0 = 1764669600
    traces_by_code: Dict[str, List[Dict[str, Any]]] = {
        "m-8k2p": [
            {
                "id": "01JEC00000MOCKTRACE0000001",
                "idempotencyKey": "mock-tr-8k2p-1",
                "matterId": "01JEC00000MOCKMATTER000001",
                "actorSource": "human",
                "kind": "intent",
                "summary": "Keep ring-buffer producer wait-free while bounding tail latency under 2ms.",
                "rawRef": None,
                "scopeHint": "/mock/repo",
                "visibility": "normal",
                "createdAt": t0 - 172800,
                "occurredAt": t0 - 172800,
            },
            {
                "id": "01JEC00000MOCKTRACE0000002",
                "idempotencyKey": "mock-tr-8k2p-2",
                "matterId": "01JEC00000MOCKMATTER000001",
                "actorSource": "human",
                "kind": "dead_end",
                "summary": "Pure busy-spin CAS without yield starved lower-priority reader thread on 4-core target.",
                "rawRef": "session://sess-dlv-blocked-001#turn=1",
                "scopeHint": "/mock/repo",
                "visibility": "normal",
                "createdAt": t0 - 86400,
                "occurredAt": t0 - 86400,
            },
            {
                "id": "01JEC00000MOCKTRACE0000003",
                "idempotencyKey": "mock-tr-8k2p-3",
                "matterId": "01JEC00000MOCKMATTER000001",
                "actorSource": "human",
                "kind": "progress",
                "summary": "Switched full-queue fallback to bounded backoff + event pulse; p99 dropped to 0.8ms.",
                "rawRef": "session://sess-dlv-ready-001#turn=1",
                "scopeHint": "/mock/repo",
                "visibility": "normal",
                "createdAt": t0 - 3600,
                "occurredAt": t0 - 3600,
            },
        ],
        "m-4v9n": [],
        "m-7c3r": [
            {
                "id": "01JEC00000MOCKTRACE0000004",
                "idempotencyKey": "mock-tr-7c3r-1",
                "matterId": "01JEC00000MOCKMATTER000003",
                "actorSource": "human",
                "kind": "blocker",
                "summary": "Waiting on upstream BSP patch tag before running board regression.",
                "rawRef": None,
                "scopeHint": "/mock/repo",
                "visibility": "normal",
                "createdAt": t0 - 72000,
                "occurredAt": t0 - 72000,
            },
        ],
        "m-2h5w": [
            {
                "id": "01JEC00000MOCKTRACE0000005",
                "idempotencyKey": "mock-tr-2h5w-1",
                "matterId": "01JEC00000MOCKMATTER000004",
                "actorSource": "hook",
                "kind": "context",
                "summary": "Noticed duplicated TOML multiline array fixtures across two test modules.",
                "rawRef": None,
                "scopeHint": "/mock/repo",
                "visibility": "normal",
                "createdAt": t0 - 7200,
                "occurredAt": t0 - 7200,
            },
        ],
        "m-9d1x": [
            {
                "id": "01JEC00000MOCKTRACE0000006",
                "idempotencyKey": "mock-tr-9d1x-1",
                "matterId": "01JEC00000MOCKMATTER000005",
                "actorSource": "human",
                "kind": "dead_end",
                "summary": "Third-party CLI framework added 65ms import overhead; stdlib fast-path stays at 30ms.",
                "rawRef": None,
                "scopeHint": "/mock/repo",
                "visibility": "normal",
                "createdAt": t0 - 200000,
                "occurredAt": t0 - 200000,
            },
        ],
    }
    matters: List[Dict[str, Any]] = [
        {
            "id": "01JEC00000MOCKMATTER000003",
            "code": "m-7c3r",
            "displayTitle": "Verify upstream BSP timer patch release tag",
            "seedText": "Verify upstream BSP timer patch release tag",
            "currentBrief": "Check release tag notes and run 4-core timer regression.",
            "nextAction": "Check upstream BSP timer tag and trigger board regression",
            "doneWhen": "Board timer jitter stays under 50us across 1000 wake cycles.",
            "resumePoint": "session://sess-dlv-ready-001#turn=1",
            "briefLocked": True,
            "foldedTraceId": None,
            "statusGate": "active",
            "outcome": None,
            "isPinned": False,
            "isGrounded": True,
            "visibility": "normal",
            "wakeCondition": "after:2026-12-01",
            "scopeHint": "/mock/repo",
            "scopeLabel": "repo",
            "repos": ["/mock/repo"],
            "repoLabels": ["repo"],
            "category": "Engineering",
            "projectGroup": "Runtime",
            "playbookId": "builtin:default",
            "reviewDueDate": None,
            "reviewIntervalDays": None,
            "lastReviewedAt": None,
            "reviewCount": 0,
            "isReviewDue": False,
            "links": [
                {
                    "relation": "supports",
                    "direction": "incoming",
                    "targetId": "01JEC00000MOCKMATTER000001",
                    "targetCode": "m-8k2p",
                    "targetTitle": "Stabilize IPC ring-buffer backpressure under burst load",
                    "targetBrief": "Run 10m 4-core soak test on bounded backoff + event pulse.",
                    "targetStatusGate": "active",
                    "targetOutcome": None,
                    "targetCategory": "Engineering",
                    "createdAt": t0 - 110000,
                }
            ],
            "sources": [
                {"kind": "branch", "label": "repo:feat/bsp-timer", "branch": "feat/bsp-timer", "baseBranch": "main", "liveStatus": "unmerged", "statusLabel": "ahead 3 · a1b2c3d", "previewable": False},
            ],
            "linkedSessionCount": 1,
            "linkedSessions": [
                {"sessionId": "sess-dlv-ready-001", "agent": "Antigravity", "title": "[dlv-ready-001] Harden BSP timer validation", "updatedDate": "2026-12-02", "turnIndex": 1, "note": "Timer jitter reproduction", "rawRef": "session://sess-dlv-ready-001#turn=1", "resolvable": True},
            ],
            "baselineSessions": 0,
            "createdAt": t0 - 120000,
            "updatedAt": t0 - 72000,
            "traceCount": 1,
            "humanPushes": 1,
            "deadEndsHit": 0,
            "totalSessions": 1,
            "ageDays": 1.4,
            "idleDays": 0.8,
            "isStalePin": False,
            "isWakeDue": True,
            "hasOpenBlocker": True,
            "needsMeReason": "wake_due",
            "latestBlockerSummary": "Waiting on upstream BSP patch tag before running board regression.",
            "recentDeadEnds": [],
        },
        {
            "id": "01JEC00000MOCKMATTER000001",
            "code": "m-8k2p",
            "displayTitle": "Stabilize IPC ring-buffer backpressure under burst load",
            "seedText": "Stabilize IPC ring-buffer backpressure under burst load",
            "currentBrief": "Run 10m 4-core soak test on bounded backoff + event pulse.",
            "nextAction": "Run 10m 4-core soak test and confirm p99 stays under 2ms",
            "doneWhen": "p99 latency < 2ms with zero lower-priority reader starvation.",
            "resumePoint": "session://sess-dlv-ready-001#turn=1",
            "briefLocked": True,
            "foldedTraceId": "01JEC00000MOCKTRACE0000002",
            "statusGate": "active",
            "outcome": None,
            "isPinned": True,
            "isGrounded": True,
            "visibility": "normal",
            "wakeCondition": None,
            "scopeHint": "/mock/repo",
            "scopeLabel": "repo",
            "repos": ["/mock/repo"],
            "repoLabels": ["repo"],
            "category": "Engineering",
            "projectGroup": "IPC",
            "playbookId": "builtin:faded-scaffold",
            "reviewDueDate": "2026-12-01",
            "reviewIntervalDays": 2,
            "lastReviewedAt": t0 - 172800,
            "reviewCount": 1,
            "isReviewDue": True,
            "links": [
                {
                    "relation": "supports",
                    "direction": "outgoing",
                    "targetId": "01JEC00000MOCKMATTER000003",
                    "targetCode": "m-7c3r",
                    "targetTitle": "Verify upstream BSP timer patch release tag",
                    "targetBrief": "Check release tag notes and run 4-core timer regression.",
                    "targetStatusGate": "active",
                    "targetOutcome": None,
                    "targetCategory": "Engineering",
                    "createdAt": t0 - 110000,
                },
                {
                    "relation": "prereq",
                    "direction": "outgoing",
                    "targetId": "01JEC00000MOCKMATTER000005",
                    "targetCode": "m-9d1x",
                    "targetTitle": "Evaluate external CLI parser dependency for cold-start path",
                    "targetBrief": "Rejected external CLI parser because import cost exceeded 50ms budget.",
                    "targetStatusGate": "resolved",
                    "targetOutcome": "falsified",
                    "targetCategory": "Engineering",
                    "createdAt": t0 - 120000,
                },
            ],
            "sources": [
                {"kind": "doc", "label": "ipc-backpressure-rfc.md", "path": "/mock/repo/docs/ipc-backpressure-rfc.md", "liveStatus": "present", "statusLabel": "2026-12-02", "previewable": True},
            ],
            "linkedSessionCount": 1,
            "linkedSessions": [
                {"sessionId": "sess-dlv-ready-001", "agent": "Antigravity", "title": "[dlv-ready-001] Stabilize IPC ring-buffer", "updatedDate": "2026-12-02", "turnIndex": 1, "note": "Backpressure benchmark", "rawRef": "session://sess-dlv-ready-001#turn=1", "resolvable": True},
            ],
            "baselineSessions": 0,
            "createdAt": t0 - 172800,
            "updatedAt": t0 - 3600,
            "traceCount": 3,
            "humanPushes": 3,
            "deadEndsHit": 1,
            "totalSessions": 2,
            "ageDays": 2.0,
            "idleDays": 0.1,
            "isStalePin": False,
            "isWakeDue": False,
            "hasOpenBlocker": False,
            "needsMeReason": None,
            "latestBlockerSummary": None,
            "recentDeadEnds": [traces_by_code["m-8k2p"][1]],
        },
        {
            "id": "01JEC00000MOCKMATTER000002",
            "code": "m-4v9n",
            "displayTitle": "Audit legacy worktree cleanup notes imported from CSV",
            "seedText": "Audit legacy worktree cleanup notes imported from CSV",
            "currentBrief": None,
            "nextAction": "Verify worktree cleanup lock state against current repo",
            "doneWhen": None,
            "resumePoint": "lens_data/bounty/sandbox.py",
            "briefLocked": False,
            "foldedTraceId": None,
            "statusGate": "active",
            "outcome": None,
            "isPinned": True,
            "isGrounded": False,
            "visibility": "local_only",
            "wakeCondition": None,
            "scopeHint": "/mock/repo",
            "scopeLabel": "repo",
            "repos": ["/mock/repo"],
            "repoLabels": ["repo"],
            "category": "Ops",
            "projectGroup": "Cleanup",
            "playbookId": None,
            "reviewDueDate": None,
            "reviewIntervalDays": None,
            "lastReviewedAt": None,
            "reviewCount": 0,
            "isReviewDue": False,
            "links": [],
            "sources": [],
            "linkedSessionCount": 0,
            "linkedSessions": [],
            "baselineSessions": 3,
            "createdAt": t0 - 259200,
            "updatedAt": t0 - 90000,
            "traceCount": 0,
            "humanPushes": 0,
            "deadEndsHit": 0,
            "totalSessions": 3,
            "ageDays": 3.0,
            "idleDays": 1.0,
            "isStalePin": False,
            "isWakeDue": False,
            "hasOpenBlocker": False,
            "needsMeReason": None,
            "latestBlockerSummary": None,
            "recentDeadEnds": [],
        },
        {
            "id": "01JEC00000MOCKMATTER000004",
            "code": "m-2h5w",
            "displayTitle": "Consolidate TOML multiline array test fixtures",
            "seedText": "Consolidate TOML multiline array test fixtures",
            "currentBrief": None,
            "nextAction": None,
            "doneWhen": None,
            "resumePoint": None,
            "briefLocked": False,
            "foldedTraceId": None,
            "statusGate": "proposed",
            "outcome": None,
            "isPinned": False,
            "isGrounded": True,
            "visibility": "normal",
            "wakeCondition": None,
            "scopeHint": "/mock/repo",
            "scopeLabel": "repo",
            "repos": ["/mock/repo"],
            "repoLabels": ["repo"],
            "category": "Engineering",
            "projectGroup": "Tooling",
            "playbookId": "builtin:jit-drill",
            "reviewDueDate": None,
            "reviewIntervalDays": None,
            "lastReviewedAt": None,
            "reviewCount": 0,
            "isReviewDue": False,
            "links": [
                {
                    "relation": "related",
                    "direction": "symmetric",
                    "targetId": "01JEC00000MOCKMATTER000001",
                    "targetCode": "m-8k2p",
                    "targetTitle": "Stabilize IPC ring-buffer backpressure under burst load",
                    "targetBrief": "Run 10m 4-core soak test on bounded backoff + event pulse.",
                    "targetStatusGate": "active",
                    "targetOutcome": None,
                    "targetCategory": "Engineering",
                    "createdAt": t0 - 7000,
                }
            ],
            "sources": [],
            "linkedSessionCount": 0,
            "linkedSessions": [],
            "baselineSessions": 0,
            "createdAt": t0 - 7200,
            "updatedAt": t0 - 7200,
            "traceCount": 1,
            "humanPushes": 0,
            "deadEndsHit": 0,
            "totalSessions": 1,
            "ageDays": 0.1,
            "idleDays": 0.1,
            "isStalePin": False,
            "isWakeDue": False,
            "hasOpenBlocker": False,
            "needsMeReason": None,
            "latestBlockerSummary": None,
            "recentDeadEnds": [],
        },
        {
            "id": "01JEC00000MOCKMATTER000005",
            "code": "m-9d1x",
            "displayTitle": "Evaluate external CLI parser dependency for cold-start path",
            "seedText": "Evaluate external CLI parser dependency for cold-start path",
            "currentBrief": "Rejected external CLI parser because import cost exceeded 50ms budget.",
            "nextAction": None,
            "doneWhen": "Cold-start CLI latency stays < 50ms across all subcommands.",
            "resumePoint": "lens_data/matter_ledger/cli.py",
            "briefLocked": True,
            "foldedTraceId": "01JEC00000MOCKTRACE0000006",
            "statusGate": "resolved",
            "outcome": "falsified",
            "isPinned": False,
            "isGrounded": True,
            "visibility": "normal",
            "wakeCondition": None,
            "scopeHint": "/mock/repo",
            "scopeLabel": "repo",
            "repos": ["/mock/repo"],
            "repoLabels": ["repo"],
            "category": "Engineering",
            "projectGroup": "CLI",
            "playbookId": "builtin:reverse-feynman",
            "reviewDueDate": "2026-12-30",
            "reviewIntervalDays": 4,
            "lastReviewedAt": t0 - 86400,
            "reviewCount": 2,
            "isReviewDue": False,
            "links": [
                {
                    "relation": "prereq",
                    "direction": "incoming",
                    "targetId": "01JEC00000MOCKMATTER000001",
                    "targetCode": "m-8k2p",
                    "targetTitle": "Stabilize IPC ring-buffer backpressure under burst load",
                    "targetBrief": "Run 10m 4-core soak test on bounded backoff + event pulse.",
                    "targetStatusGate": "active",
                    "targetOutcome": None,
                    "targetCategory": "Engineering",
                    "createdAt": t0 - 120000,
                }
            ],
            "sources": [],
            "linkedSessionCount": 0,
            "linkedSessions": [],
            "baselineSessions": 0,
            "createdAt": t0 - 240000,
            "updatedAt": t0 - 200000,
            "traceCount": 1,
            "humanPushes": 1,
            "deadEndsHit": 1,
            "totalSessions": 1,
            "ageDays": 2.8,
            "idleDays": 2.3,
            "isStalePin": False,
            "isWakeDue": False,
            "hasOpenBlocker": False,
            "needsMeReason": None,
            "latestBlockerSummary": None,
            "recentDeadEnds": [],
        },
    ]
    unassigned: List[Dict[str, Any]] = [
        {
            "id": "01JEC00000MOCKTRACE0000099",
            "idempotencyKey": "mock-tr-unassigned-1",
            "matterId": None,
            "actorSource": "hook",
            "kind": "context",
            "summary": "Measured 31ms cold-start execution from secondary git worktree.",
            "rawRef": "session://sess-repo-main-001#turn=1",
            "scopeHint": "/mock/repo",
            "visibility": "normal",
            "createdAt": t0 - 1800,
            "occurredAt": t0 - 1800,
        }
    ]
    return matters, traces_by_code, unassigned


def get_mock_matters_payload(mock_state: Optional[str] = None, *, include_resolved: bool = True) -> Dict[str, Any]:
    state_key = _validate_mock_state(mock_state)
    if state_key == "empty":
        return {
            "ok": True,
            "mockState": state_key,
            "dbInitialized": True,
            "categories": [],
            "summary": {
                "needsMeCount": 0,
                "reviewDueCount": 0,
                "pinnedCount": 0,
                "maxPinned": 4,
                "activeCount": 0,
                "ungroundedCount": 0,
                "waitingCount": 0,
                "proposedCount": 0,
                "resolvedCount": 0,
                "unassignedTraceCount": 0,
            },
            "matters": [],
            "unassignedTraces": [],
        }
    matters, _traces_map, unassigned = _build_mock_matters_catalog()
    filtered = [copy.deepcopy(m) for m in matters if include_resolved or m["statusGate"] != "resolved"]
    return {
        "ok": True,
        "mockState": state_key,
        "dbInitialized": True,
        "categories": ["Engineering", "Ops"],
        "summary": {
            "needsMeCount": 1,
            "reviewDueCount": 1,
            "pinnedCount": 2,
            "maxPinned": 4,
            "activeCount": 2,
            "ungroundedCount": 1,
            "waitingCount": 1,
            "proposedCount": 1,
            "resolvedCount": 1 if include_resolved else 0,
            "unassignedTraceCount": len(unassigned),
        },
        "matters": filtered,
        "unassignedTraces": copy.deepcopy(unassigned),
    }


def get_mock_matter_detail_payload(code_or_id: str, mock_state: Optional[str] = None) -> Tuple[int, Dict[str, Any]]:
    state_key = _validate_mock_state(mock_state)
    if state_key == "empty":
        return 404, {"ok": False, "error": "ERR_MATTER_NOT_FOUND", "message": f"Matter not found: {code_or_id}"}
    matters, traces_map, _unassigned = _build_mock_matters_catalog()
    needle = (code_or_id or "").strip().lower()
    for item in matters:
        if item["code"].lower() == needle or item["id"].lower() == needle:
            traces = copy.deepcopy(traces_map.get(item["code"], []))
            folded_id = item.get("foldedTraceId")
            unfolded = sum(1 for tr in traces if not folded_id or tr["id"] > folded_id)
            return 200, {
                "ok": True,
                "mockState": state_key,
                "matter": copy.deepcopy(item),
                "traces": traces,
                "unfoldedCount": unfolded,
            }
    return 404, {"ok": False, "error": "ERR_MATTER_NOT_FOUND", "message": f"Matter not found: {code_or_id}"}


def get_mock_matters_discover_payload(query: str, mock_state: Optional[str] = None) -> Dict[str, Any]:
    state_key = _validate_mock_state(mock_state)
    kw = (query or "").strip()
    if state_key == "empty" or len(kw) < 2:
        return {"ok": True, "mockState": state_key, "query": kw, "branches": [], "docs": [], "sessions": []}
    return {
        "ok": True,
        "mockState": state_key,
        "query": kw,
        "branches": [
            {"kind": "branch", "label": "repo:feat/ipc-ring-v2", "path": "/mock/repo", "branch": "feat/ipc-ring-v2", "baseBranch": "main", "updatedDate": "2026-12-02", "note": "f1a2b3c · Bounded backoff experiment"},
        ],
        "docs": [
            {"kind": "doc", "label": "ipc-backpressure-rfc.md", "path": "/mock/repo/docs/ipc-backpressure-rfc.md", "updatedDate": "2026-12-02", "note": "~/code/repo/docs/ipc-backpressure-rfc.md"},
        ],
        "sessions": [
            {"sessionId": "sess-repo-main-001", "agent": "Antigravity", "title": "Deterministic repo-hash via realpath", "workspace": "agent-lens", "updatedDate": "2026-12-02", "recommended": True},
        ],
    }


def _build_mock_conversations() -> List[Dict[str, Any]]:
    base_ts = 1764669600
    return [
        {
            "id": "sess-dlv-ready-001",
            "app": "Antigravity",
            "title": "[dlv-ready-001] Linear cherry-pick fallback when repo HEAD advances",
            "updated": base_ts + 720,
            "turns": 1,
            "system": 0,
            "partial": 0,
            "summaries": 0,
            "messages": [
                {
                    "turn": 1,
                    "role": "user",
                    "body": f"Execute bounty dlv-ready-001 inside {_WT_BASE}/dlv-ready-001",
                    "stamp": "2026-12-02T10:10:00Z",
                },
                {
                    "turn": 1,
                    "role": "assistant",
                    "body": "Implemented linear cherry-pick fallback in lens_data/bounty/sandbox.py and verified merge_gate passes with 0 violations.",
                    "stamp": "2026-12-02T10:12:00Z",
                },
            ],
            "links": [
                {
                    "code": "m-8k2p",
                    "displayTitle": "Keep ring-buffer producer wait-free under burst load",
                    "turn": 1,
                },
            ],
        },
        {
            "id": "sess-exp-triage-002",
            "app": "Antigravity",
            "title": "[exp-triage-002] Spike compact 420px layout density tokens",
            "updated": base_ts + 780,
            "turns": 1,
            "system": 0,
            "partial": 0,
            "summaries": 0,
            "messages": [
                {
                    "turn": 1,
                    "role": "user",
                    "body": f"Execute bounty exp-triage-002 inside {_WT_BASE}/exp-triage-002",
                    "stamp": "2026-12-02T10:11:00Z",
                },
                {
                    "turn": 1,
                    "role": "assistant",
                    "body": "Captured compact 420px layout density token notes in notes.md and confirmed zero horizontal overflow.",
                    "stamp": "2026-12-02T10:13:00Z",
                },
            ],
            "links": [],
        },
        {
            "id": "sess-dlv-blocked-001",
            "app": "Antigravity CLI",
            "title": "[dlv-blocked-001] Strict schema validation for webhook payload decoders",
            "updated": base_ts + 312,
            "turns": 2,
            "system": 0,
            "partial": 0,
            "summaries": 0,
            "messages": [
                {
                    "turn": 1,
                    "role": "user",
                    "body": f"Execute bounty dlv-blocked-001 inside {_WT_BASE}/dlv-blocked-001",
                    "stamp": "2026-12-02T10:02:00Z",
                },
                {
                    "turn": 1,
                    "role": "assistant",
                    "body": "Added strict payload field checks in decoder.py and ran unit_tests.",
                    "stamp": "2026-12-02T10:03:30Z",
                },
                {
                    "turn": 2,
                    "role": "user",
                    "body": "Inspect the failing signature KeyError in test_decoder_strict_mode.",
                    "stamp": "2026-12-02T10:04:10Z",
                },
                {
                    "turn": 2,
                    "role": "assistant",
                    "body": "Blocked on strike 2: AssertionError 500 != 400 due to missing signature guard in decoder.py.",
                    "stamp": "2026-12-02T10:05:12Z",
                },
            ],
            "links": [
                {
                    "code": "m-8k2p",
                    "displayTitle": "Keep ring-buffer producer wait-free under burst load",
                    "turn": 1,
                },
            ],
        },
        {
            "id": "sess-dlv-run-001",
            "app": "Antigravity",
            "title": "[dlv-run-001] Restore worktree read-only locks before removal",
            "updated": base_ts + 895,
            "turns": 1,
            "system": 0,
            "partial": 0,
            "summaries": 0,
            "messages": [
                {
                    "turn": 1,
                    "role": "user",
                    "body": f"Execute bounty dlv-run-001 inside {_WT_BASE}/dlv-run-001",
                    "stamp": "2026-12-02T10:00:00Z",
                },
                {
                    "turn": 1,
                    "role": "assistant",
                    "body": "Refactoring worktree cleanup path in lens_data/bounty/sandbox.py to restore read-only locks.",
                    "stamp": "2026-12-02T10:14:55Z",
                },
            ],
            "links": [],
        },
        {
            "id": "sess-exp-run-002",
            "app": "Antigravity CLI",
            "title": "[exp-run-002] Prototype zero-copy diff streamer",
            "updated": base_ts + 880,
            "turns": 1,
            "system": 0,
            "partial": 0,
            "summaries": 0,
            "messages": [
                {
                    "turn": 1,
                    "role": "user",
                    "body": f"Execute bounty exp-run-002 inside {_WT_BASE}/exp-run-002",
                    "stamp": "2026-12-02T10:00:40Z",
                },
                {
                    "turn": 1,
                    "role": "assistant",
                    "body": "Prototyping zero-copy diff chunk streaming for large worktree patches.",
                    "stamp": "2026-12-02T10:14:40Z",
                },
            ],
            "links": [],
        },
        {
            "id": "sess-repo-main-001",
            "app": "Antigravity",
            "title": "[dlv-merged-003] Deterministic repo-hash via realpath",
            "updated": base_ts - 600,
            "turns": 2,
            "system": 0,
            "partial": 0,
            "summaries": 0,
            "messages": [
                {
                    "turn": 1,
                    "role": "user",
                    "body": "Normalize repo root with realpath before hashing in lens_data/bounty/models.py.",
                    "stamp": "2026-12-02T09:45:00Z",
                },
                {
                    "turn": 1,
                    "role": "assistant",
                    "body": "Updated repo hash helper to resolve symlinks via os.path.realpath before SHA-256.",
                    "stamp": "2026-12-02T09:47:30Z",
                },
                {
                    "turn": 2,
                    "role": "user",
                    "body": "Run merge_gate and verify deterministic repo-hash unit tests.",
                    "stamp": "2026-12-02T09:48:10Z",
                },
                {
                    "turn": 2,
                    "role": "assistant",
                    "body": "All checks passed and commit a1b2c3d4 merged cleanly into main.",
                    "stamp": "2026-12-02T09:50:00Z",
                },
            ],
            "links": [],
        },
        {
            "id": "sess-auto-audit-001",
            "app": "Antigravity CLI",
            "title": "Automated nightly config drift verification",
            "updated": base_ts - 1800,
            "turns": 1,
            "system": 1,
            "partial": 0,
            "summaries": 0,
            "messages": [
                {
                    "turn": 1,
                    "role": "user",
                    "body": "Run automated read-only workspace config drift check.",
                    "stamp": "2026-12-02T09:30:00Z",
                },
                {
                    "turn": 1,
                    "role": "assistant",
                    "body": "Completed read-only scan with 1 informational copy check finding.",
                    "stamp": "2026-12-02T09:30:18Z",
                },
            ],
            "links": [],
        },
    ]


def get_mock_conversations_payload(
    *,
    query: str = "",
    app: str = "",
    system: bool = False,
    offset: int = 0,
    sid: str = "",
    turn: int = 1,
) -> Dict[str, Any]:
    rows = _build_mock_conversations()
    if sid:
        found = next((r for r in rows if r["id"] == sid), None)
        if found is None:
            return {"ready": True, "item": None}
        total_turns = max(1, int(found["turns"]))
        first = max(1, min(int(turn or 1), total_turns))
        msgs = [
            copy.deepcopy(m)
            for m in found["messages"]
            if first <= int(m["turn"]) < first + 20
        ]
        item = {
            "id": found["id"],
            "app": found["app"],
            "title": found["title"],
            "updated": found["updated"],
            "turns": found["turns"],
            "system": found["system"],
            "partial": found["partial"],
            "summaries": found["summaries"],
        }
        return {
            "ready": True,
            "item": item,
            "first": first,
            "messages": msgs,
            "links": copy.deepcopy(found["links"]),
        }

    sys_flag = 1 if system else 0
    scoped = [r for r in rows if r["system"] == sys_flag and r["turns"] > 0]
    apps = sorted({r["app"] for r in scoped})
    needle = (query or "").strip().lower()
    matched: List[Dict[str, Any]] = []
    for r in scoped:
        if app and r["app"] != app:
            continue
        hit: Optional[int] = None
        if needle:
            title_hit = needle in r["title"].lower()
            for m in r["messages"]:
                if needle in m["body"].lower():
                    hit = int(m["turn"])
                    break
            if not title_hit and hit is None:
                continue
        matched.append({
            "id": r["id"],
            "app": r["app"],
            "title": r["title"],
            "updated": r["updated"],
            "turns": r["turns"],
            "summaries": r["summaries"],
            "hit": hit,
        })
    matched.sort(key=lambda item: (-int(item["updated"]), item["id"]))
    start_idx = max(0, int(offset or 0))
    page = matched[start_idx : start_idx + 60]
    return {
        "ready": True,
        "items": page,
        "total": len(matched),
        "apps": apps,
    }


def get_mock_attention_payload(state: str = "ready_race") -> Dict[str, Any]:
    from ..command_risk import analyze_command_risk

    state_key = _validate_mock_state(state)
    bounty_pay = get_mock_bounties_payload(state_key)
    risk = analyze_command_risk("cd /mock/repo && rm -rf build_cache && cmake --preset debug | tee build.log")

    items: List[Dict[str, Any]] = []
    for b in bounty_pay["bounties"]:
        st = str(b.get("status") or "")
        if st in ("MERGED", "PURGED", "REVERTED"):
            continue
        bid = str(b["id"])
        is_running = st == "RUNNING"
        is_blocked = st == "GATE_BLOCKED"
        is_paused = st == "PAUSED"
        is_ready = st == "READY_TO_MERGE"
        items.append(
            {
                "compositeKey": f"bounty:deadbeef0001:{bid}",
                "kind": "bounty",
                "id": bid,
                "bountyId": bid,
                "attentionId": f"mock-att-{bid}" if not is_running else f"live-{bid}",
                "repoId": "deadbeef0001",
                "repoPath": "/mock/repo",
                "repoName": "agent-lens",
                "revision": f"rev-mock-{bid}",
                "agent": "task",
                "workspaceId": "deadbeef0001",
                "workspaceLabel": "agent-lens",
                "title": str(b["title"]),
                "detail": str(b["summaryLine"]),
                "category": (
                    "running" if is_running
                    else "gate_blocked" if is_blocked
                    else "paused" if is_paused
                    else "ready_for_decision"
                ),
                "ruleId": "gate_blocked" if is_blocked else "",
                "bountyStatus": st,
                "mode": str(b["mode"]),
                "attention": (
                    "none" if is_running
                    else "needs_input" if is_paused
                    else "review_required"
                ),
                "execution": (
                    "working" if is_running
                    else "failed" if is_blocked
                    else "completed" if is_ready
                    else "paused"
                ),
                "freshness": "verified" if is_running else "recent",
                "signalSource": "bounty_runner",
                "severity": "high" if (is_blocked or is_paused) else "normal",
                "openIncidentCount": 0 if is_running else 1,
                "updatedAt": str(b["updatedAt"]),
                "sessionId": f"sess-{bid}",
                "commandRisk": None if is_running else risk,
                "allowedActions": (
                    ["inspect"] if is_running
                    else ["inspect", "inspect_gate"] if is_blocked
                    else ["inspect", "steer"] if is_paused
                    else (["inspect", "review_merge"] if (is_ready and b["mode"] == "deliver") else ["inspect"])
                ),
            }
        )

    if state_key == "ready_race":
        items.append(
            {
                "compositeKey": "session:sess-dlv-ready-001",
                "kind": "session",
                "id": "sess-dlv-ready-001",
                "sessionId": "sess-dlv-ready-001",
                "revision": "rev-mock-sess-1",
                "agent": "codex",
                "workspaceId": "deadbeef0001",
                "workspaceLabel": "agent-lens",
                "repoPath": "/mock/repo",
                "title": "Cross-compile build cleanup check",
                "detail": "run_command · error (exit 1) · ×3",
                "attention": "loop_risk",
                "execution": "failed",
                "freshness": "recent",
                "signalSource": "jsonl_poll",
                "severity": "high",
                "streak": 3,
                "failures": 3,
                "openIncidentCount": 3,
                "updatedAt": "2026-12-24T20:41:24Z",
                "archivedAt": 1766608800,
                "activity": {
                    "state": "failure",
                    "streak": 3,
                    "partial": False,
                    "failures": 3,
                    "total": 4,
                    "latest": {"key": "0.3", "tool": "run_command", "at": "2026-12-24T20:41:24Z", "result": "error", "code": 1},
                    "latestFailure": {"key": "0.3", "tool": "run_command", "at": "2026-12-24T20:41:24Z", "result": "error", "code": 1},
                    "events": [
                        {"key": "0.0", "tool": "read_file", "at": "2026-12-24T20:41:02Z", "result": "returned"},
                        {"key": "0.1", "tool": "run_command", "at": "2026-12-24T20:41:10Z", "result": "error", "code": 1},
                        {"key": "0.2", "tool": "run_command", "at": "2026-12-24T20:41:18Z", "result": "error", "code": 1},
                        {"key": "0.3", "tool": "run_command", "at": "2026-12-24T20:41:24Z", "result": "error", "code": 1},
                    ],
                },
                "commandRisk": risk,
                "allowedActions": ["inspect_session"],
            }
        )

    return {
        "ok": True,
        "scannedAt": "2026-12-24T20:42:00Z",
        "counts": {
            "needsInput": sum(1 for it in items if it["attention"] == "needs_input"),
            "loopRisk": sum(1 for it in items if it["attention"] == "loop_risk"),
            "reviewRequired": sum(1 for it in items if it["attention"] == "review_required"),
            "working": sum(1 for it in items if it["attention"] == "none" and it["execution"] == "working"),
            "totalAttention": sum(1 for it in items if it["attention"] != "none"),
            "total": len(items),
        },
        "metrics": bounty_pay["metrics"],
        "workspaces": [{"id": "deadbeef0001", "label": "agent-lens"}] if items else [],
        "sourceStatus": {
            "bounty": {"available": True, "error": ""},
            "activity": {"available": True, "error": ""},
            "liveInbox": {
                "available": False,
                "error": "",
                "initialized": False,
                "pendingCount": 0,
                "processingCount": 0,
                "quarantineCount": 0,
                "storedEvents": 0,
            },
        },
        "items": items,
    }


def get_mock_postmortem_draft_payload(kind: str, target_id: str) -> Dict[str, Any]:
    from ..postmortem import build_bounty_postmortem_draft, build_session_postmortem_draft

    clean_kind = str(kind or "").strip().lower()
    if clean_kind == "bounty":
        return build_bounty_postmortem_draft({
            **get_mock_inspect_payload(target_id),
            "repoId": "deadbeef0001",
            "repoName": "agent-lens",
        })
    if clean_kind == "session":
        detail = get_mock_session_detail_payload(target_id)
        if detail is None:
            raise BountyError("session_not_found", f"Mock session '{target_id}' not found.", status_code=404)
        return build_session_postmortem_draft(detail)
    raise BountyError("invalid_postmortem_kind", f"Unsupported postmortem kind {kind!r}; expected 'session' or 'bounty'.", status_code=400)


def get_mock_observer_status_payload() -> Dict[str, Any]:
    return {
        "ok": True,
        "agents": [
            {
                "agent": "pi",
                "label": "Pi",
                "detected": True,
                "installed": False,
                "targetPath": "~/.pi/agent/extensions/backread-observer.ts",
                "displayPath": "~/.pi/agent/extensions/backread-observer.ts",
                "revision": "absent",
                "events": ["ui_prompt_start", "ui_prompt_end", "turn_stop"],
                "notes": "Recommended pilot: native ui_prompt_start / ui_prompt_end waiting intervals without blocking Pi.",
            },
            {
                "agent": "claude",
                "label": "Claude Code",
                "detected": True,
                "installed": False,
                "targetPath": "~/.claude/settings.json",
                "displayPath": "~/.claude/settings.json",
                "revision": "mock-rev-claude",
                "events": ["SessionStart", "PermissionRequest", "Notification(permission_prompt)", "PostToolUseFailure", "Stop", "SessionEnd"],
                "notes": "Async command hooks; omits high-volume PreToolUse by default and emits no tool decisions.",
            },
            {
                "agent": "codex",
                "label": "Codex",
                "detected": True,
                "installed": False,
                "targetPath": "~/.codex/hooks.json",
                "displayPath": "~/.codex/hooks.json",
                "revision": "mock-rev-codex",
                "events": ["PermissionRequest", "PostToolUse", "Stop"],
                "notes": "Codex requires its own hook trust approval before non-managed hooks become active.",
            },
        ],
        "liveInbox": {
            "initialized": False,
            "pendingCount": 0,
            "processingCount": 0,
            "quarantineCount": 0,
            "storedEvents": 0,
            "path": "~/.agent-lens/live_inbox",
        },
    }


def get_mock_bridge_capabilities_payload() -> Dict[str, Any]:
    return {
        "ok": True,
        "zeroPtyOwnership": True,
        "keystrokeInjection": False,
        "adapters": {
            "tmux": {"installed": True, "mirrorSupported": True, "focusSupported": True, "activePaneCount": 1},
            "terminalApp": {"installed": True, "mirrorSupported": False, "focusSupported": True},
            "ghostty": {"installed": False, "mirrorSupported": False, "focusSupported": False},
            "iterm2": {"installed": False, "mirrorSupported": False, "focusSupported": False},
        },
        "panes": [
            {
                "paneId": "%1",
                "sessionName": "dev",
                "windowIndex": "0",
                "paneIndex": "0",
                "pid": 12345,
                "command": "codex",
                "cwd": "/mock/repo",
                "title": "codex — /mock/repo",
            }
        ],
    }


def get_mock_bridge_snapshot_payload(pane_id: str = "%1") -> Dict[str, Any]:
    return {
        "ok": True,
        "readOnlyMirror": True,
        "transient": True,
        "capturedAt": "2026-12-24T20:42:05Z",
        "pane": {
            "paneId": pane_id,
            "sessionName": "dev",
            "windowIndex": "0",
            "paneIndex": "0",
            "pid": 12345,
            "command": "codex",
            "cwd": "/mock/repo",
            "title": "codex — /mock/repo",
        },
        "truncated": False,
        "content": "codex /mock/repo\n• Read-only screen snapshot mirror (zero PTY ownership, no keystroke injection).\n",
    }


def get_mock_usage_payload(
    mock_state: Optional[str] = None,
    *,
    range_key: str = "7d",
    agent: str = "",
) -> Dict[str, Any]:
    state_key = _validate_mock_state(mock_state)
    rk = (range_key or "7d").strip().lower()
    if rk not in ("today", "24h", "7d", "14d", "30d", "all", "custom"):
        rk = "7d"
    from datetime import date, timedelta
    today = date(2026, 12, 25)
    heatmap = []
    days_since_sun = (today.weekday() + 1) % 7
    start_hm = today - timedelta(days=52 * 7 + days_since_sun)
    cur = start_hm
    idx = 0
    while cur <= today:
        ds = cur.isoformat()
        if state_key == "empty" or (today - cur).days > 45:
            req = 0
            tok = 0
            cost = 0.0
            hr = 0.0
        else:
            wave = (idx * 7 + cur.day * 3) % 11
            req = 0 if wave == 0 else 18 + wave * 9
            tok = req * 42_000
            cost = round(req * 0.042, 4)
            hr = 88.4 if req else 0.0
        heatmap.append(
            {
                "date": ds,
                "requests": req,
                "inputTokens": int(tok * 0.09),
                "outputTokens": int(tok * 0.03),
                "cacheReadTokens": int(tok * 0.87),
                "cacheWriteTokens": int(tok * 0.01),
                "totalTokens": tok,
                "costUsd": cost,
                "cacheHitRate": hr,
            }
        )
        cur += timedelta(days=1)
        idx += 1

    if state_key == "empty":
        return {
            "ok": True,
            "mockState": state_key,
            "scannedAt": "2026-12-25T17:10:00Z",
            "cacheStats": {"scanMs": 1.2, "filesTotal": 0, "filesReparsed": 0, "totalEvents": 0},
            "range": rk,
            "startDate": (today - timedelta(days=6)).isoformat(),
            "endDate": today.isoformat(),
            "granularity": "hour" if rk in ("today", "24h") else "day",
            "currency": "USD",
            "exchangeRates": {"USD": 1.0, "CNY": 7.25, "EUR": 0.92, "JPY": 152.0},
            "pricingCatalog": [],
            "summary": {
                "totalCostUsd": 0.0,
                "totalRequests": 0,
                "inputTokens": 0,
                "outputTokens": 0,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "reasoningTokens": 0,
                "totalTokens": 0,
                "cacheHitRate": 0.0,
                "activeSessions": 0,
                "activeDays": 0,
                "avgCostPerDayUsd": 0.0,
                "avgTokensPerRequest": 0,
                "todayCostUsd": 0.0,
                "todayTokens": 0,
                "todayRequests": 0,
                "avgEffectiveTps": None,
                "timedRequests": 0,
            },
            "liveSummary": {"runningCount": 0, "recentCount": 0, "liveEffectiveTps": None},
            "liveSessions": [],
            "quotas": [],
            "activeBlock": None,
            "blocks": [],
            "heatmap": heatmap,
            "trends": [],
            "byModel": [],
            "byAgent": [],
            "byWorkspace": [],
            "logs": {"total": 0, "limit": 50, "offset": 0, "items": []},
            "filterOptions": {
                "agents": [
                    {"id": "antigravity", "label": "Antigravity"},
                    {"id": "claude", "label": "Claude Code"},
                    {"id": "codex", "label": "Codex"},
                    {"id": "pi", "label": "Pi"},
                ],
                "models": [],
                "workspaces": [],
            },
        }

    trends = [
        {
            "bucket": (today - timedelta(days=6 - i)).isoformat(),
            "label": (today - timedelta(days=6 - i)).isoformat()[5:],
            "requests": 45 + i * 11,
            "inputTokens": 420_000 + i * 80_000,
            "outputTokens": 110_000 + i * 19_000,
            "cacheReadTokens": 4_200_000 + i * 710_000,
            "cacheWriteTokens": 42_000,
            "totalTokens": 4_772_000 + i * 809_000,
            "costUsd": round(3.85 + i * 0.72, 4),
            "byAgent": {
                "antigravity": {"tokens": 2_400_000 + i * 420_000, "costUsd": round(1.95 + i * 0.35, 4), "requests": 24 + i * 5},
                "claude": {"tokens": 1_250_000 + i * 210_000, "costUsd": round(1.12 + i * 0.22, 4), "requests": 11 + i * 3},
                "codex": {"tokens": 922_000 + i * 150_000, "costUsd": round(0.68 + i * 0.13, 4), "requests": 8 + i * 2},
                "pi": {"tokens": 200_000 + i * 29_000, "costUsd": round(0.10 + i * 0.02, 4), "requests": 2 + i},
            },
        }
        for i in range(7)
    ]
    return {
        "ok": True,
        "mockState": state_key,
        "scannedAt": "2026-12-25T17:10:00Z",
        "cacheStats": {"scanMs": 14.2, "filesTotal": 18, "filesReparsed": 0, "totalEvents": 546},
        "range": rk,
        "startDate": (today - timedelta(days=6)).isoformat(),
        "endDate": today.isoformat(),
        "granularity": "hour" if rk in ("today", "24h") else "day",
        "currency": "USD",
        "exchangeRates": {"USD": 1.0, "CNY": 7.25, "EUR": 0.92, "JPY": 152.0},
        "pricingCatalog": [
            {"model": "gemini-4-neon-high", "input": 1.25, "output": 10.0, "cacheRead": 0.3125, "cacheWrite": 0.0, "matchKind": "exact", "isCustom": False},
            {"model": "claude-opus-5-5", "input": 5.0, "output": 25.0, "cacheRead": 0.5, "cacheWrite": 6.25, "matchKind": "exact", "isCustom": False},
            {"model": "gpt-6.3-astra", "input": 2.5, "output": 15.0, "cacheRead": 0.25, "cacheWrite": 0.0, "matchKind": "exact", "isCustom": False},
        ],
        "summary": {
            "totalCostUsd": 42.07,
            "totalRequests": 546,
            "inputTokens": 4_620_000,
            "outputTokens": 1_169_000,
            "cacheReadTokens": 44_310_000,
            "cacheWriteTokens": 294_000,
            "reasoningTokens": 182_000,
            "totalTokens": 50_393_000,
            "cacheHitRate": 90.02,
            "activeSessions": 24,
            "activeDays": 7,
            "avgCostPerDayUsd": 6.01,
            "avgTokensPerRequest": 92_295,
            "todayCostUsd": 8.17,
            "todayTokens": 9_626_000,
            "todayRequests": 111,
            "avgEffectiveTps": 61.4,
            "timedRequests": 412,
        },
        "liveSummary": {"runningCount": 2, "recentCount": 2, "liveEffectiveTps": 68.2},
        "liveSessions": [
            {
                "sessionId": "sess-repo-main-001",
                "agent": "antigravity",
                "agentLabel": "Antigravity",
                "model": "gemini-4-neon-high",
                "workspaceId": "agent-lens",
                "workspaceLabel": "agent-lens",
                "title": "Build usage dashboard and live tok/s monitor",
                "status": "running",
                "phase": "tool_use",
                "lastActivityIso": "2026-12-25T17:09:56Z",
                "ageSeconds": 4,
                "requests": 38,
                "totalTokens": 5_420_000,
                "outputTokens": 42_600,
                "costUsd": 4.28,
                "recentTps": 76.4,
            },
            {
                "sessionId": "codex:sess-mock-002",
                "agent": "codex",
                "agentLabel": "Codex",
                "model": "gpt-6.3-astra",
                "workspaceId": "api-service",
                "workspaceLabel": "api-service",
                "title": "Verify strict local origin checks on bounty routes",
                "status": "running",
                "phase": "reasoning",
                "lastActivityIso": "2026-12-25T17:09:49Z",
                "ageSeconds": 11,
                "requests": 19,
                "totalTokens": 2_180_000,
                "outputTokens": 18_400,
                "costUsd": 1.62,
                "recentTps": 60.0,
            },
        ],
        "quotas": [
            {
                "id": "codex-primary",
                "agent": "codex",
                "agentLabel": "Codex",
                "windowLabel": "7d",
                "windowMinutes": 10080,
                "usedPercent": 41.0,
                "remainingPercent": 59.0,
                "resetsAtIso": "2026-12-28T07:30:00Z",
                "resetsInSeconds": 224400,
                "observedAtIso": "2026-12-25T17:05:00Z",
                "stale": False,
                "available": True,
            }
        ],
        "activeBlock": {
            "id": "block-mock-active",
            "startIso": "2026-12-25T15:00:00Z",
            "endIso": "2026-12-25T20:00:00Z",
            "isActive": True,
            "remainingMinutes": 170,
            "progressPct": 43.3,
            "requests": 64,
            "inputTokens": 480_000,
            "outputTokens": 118_000,
            "cacheReadTokens": 5_100_000,
            "cacheWriteTokens": 32_000,
            "totalTokens": 5_730_000,
            "cacheHitRate": 90.88,
            "costUsd": 4.92,
            "burnRateTokensPerHour": 2_644_615,
            "burnRateCostPerHour": 2.27,
            "models": ["gemini-4-neon-high", "claude-opus-5-5", "gpt-6.3-astra"],
            "agents": ["antigravity", "claude", "codex"],
        },
        "blocks": [
            {
                "id": "block-mock-active",
                "startIso": "2026-12-25T15:00:00Z",
                "endIso": "2026-12-25T20:00:00Z",
                "isActive": True,
                "remainingMinutes": 170,
                "progressPct": 43.3,
                "requests": 64,
                "inputTokens": 480_000,
                "outputTokens": 118_000,
                "cacheReadTokens": 5_100_000,
                "cacheWriteTokens": 32_000,
                "totalTokens": 5_730_000,
                "cacheHitRate": 90.88,
                "costUsd": 4.92,
                "burnRateTokensPerHour": 2_644_615,
                "burnRateCostPerHour": 2.27,
                "models": ["gemini-4-neon-high", "claude-opus-5-5", "gpt-6.3-astra"],
                "agents": ["antigravity", "claude", "codex"],
            }
        ],
        "heatmap": heatmap,
        "trends": trends,
        "byModel": [
            {"model": "gemini-4-neon-high", "agent": "antigravity", "agents": ["antigravity"], "requests": 273, "inputTokens": 2_310_000, "outputTokens": 590_000, "cacheReadTokens": 22_900_000, "cacheWriteTokens": 0, "reasoningTokens": 60_000, "totalTokens": 25_800_000, "cacheHitRate": 90.84, "avgEffectiveTps": 74.2, "costUsd": 21.15, "shareCost": 50.3, "shareTokens": 51.2, "pricingMatch": "exact"},
            {"model": "claude-opus-5-5", "agent": "claude", "agents": ["claude"], "requests": 140, "inputTokens": 1_240_000, "outputTokens": 310_000, "cacheReadTokens": 11_800_000, "cacheWriteTokens": 294_000, "reasoningTokens": 82_000, "totalTokens": 13_644_000, "cacheHitRate": 88.49, "avgEffectiveTps": 48.6, "costUsd": 12.64, "shareCost": 30.0, "shareTokens": 27.1, "pricingMatch": "exact"},
            {"model": "gpt-6.3-astra", "agent": "codex", "agents": ["codex"], "requests": 105, "inputTokens": 870_000, "outputTokens": 225_000, "cacheReadTokens": 8_210_000, "cacheWriteTokens": 0, "reasoningTokens": 40_000, "totalTokens": 9_305_000, "cacheHitRate": 90.42, "avgEffectiveTps": 56.1, "costUsd": 7.12, "shareCost": 16.9, "shareTokens": 18.5, "pricingMatch": "exact"},
        ],
        "byAgent": [
            {"agent": "antigravity", "label": "Antigravity", "requests": 273, "sessions": 12, "inputTokens": 2_310_000, "outputTokens": 590_000, "cacheReadTokens": 22_900_000, "cacheWriteTokens": 0, "reasoningTokens": 60_000, "totalTokens": 25_800_000, "cacheHitRate": 90.84, "avgEffectiveTps": 74.2, "costUsd": 21.15, "shareCost": 50.3, "shareTokens": 51.2, "topModel": "gemini-4-neon-high"},
            {"agent": "claude", "label": "Claude Code", "requests": 140, "sessions": 6, "inputTokens": 1_240_000, "outputTokens": 310_000, "cacheReadTokens": 11_800_000, "cacheWriteTokens": 294_000, "reasoningTokens": 82_000, "totalTokens": 13_644_000, "cacheHitRate": 88.49, "avgEffectiveTps": 48.6, "costUsd": 12.64, "shareCost": 30.0, "shareTokens": 27.1, "topModel": "claude-opus-5-5"},
            {"agent": "codex", "label": "Codex", "requests": 105, "sessions": 4, "inputTokens": 870_000, "outputTokens": 225_000, "cacheReadTokens": 8_210_000, "cacheWriteTokens": 0, "reasoningTokens": 40_000, "totalTokens": 9_305_000, "cacheHitRate": 90.42, "avgEffectiveTps": 56.1, "costUsd": 7.12, "shareCost": 16.9, "shareTokens": 18.5, "topModel": "gpt-6.3-astra"},
            {"agent": "pi", "label": "Pi", "requests": 28, "sessions": 2, "inputTokens": 200_000, "outputTokens": 44_000, "cacheReadTokens": 1_400_000, "cacheWriteTokens": 0, "reasoningTokens": 0, "totalTokens": 1_644_000, "cacheHitRate": 87.5, "avgEffectiveTps": 44.0, "costUsd": 1.16, "shareCost": 2.8, "shareTokens": 3.2, "topModel": "gemini-4-neon"},
        ],
        "byWorkspace": [
            {"workspaceId": "agent-lens", "workspaceLabel": "agent-lens", "requests": 392, "sessions": 16, "totalTokens": 36_800_000, "costUsd": 31.4, "shareCost": 74.6, "topAgent": "antigravity", "topModel": "gemini-4-neon-high"},
            {"workspaceId": "api-service", "workspaceLabel": "api-service", "requests": 154, "sessions": 8, "totalTokens": 13_593_000, "costUsd": 10.67, "shareCost": 25.4, "topAgent": "claude", "topModel": "claude-opus-5-5"},
        ],
        "logs": {
            "total": 2,
            "limit": 50,
            "offset": 0,
            "items": [
                {"id": 101, "tsIso": "2026-12-25T17:04:12Z", "tsMs": 1798218252000, "agent": "antigravity", "agentLabel": "Antigravity", "model": "gemini-4-neon-high", "sessionId": "sess-repo-main-001", "workspaceId": "agent-lens", "workspaceLabel": "agent-lens", "inputTokens": 12_400, "outputTokens": 2_180, "cacheReadTokens": 118_500, "cacheWriteTokens": 0, "reasoningTokens": 620, "durationMs": 28400, "effectiveTps": 76.8, "totalTokens": 133_080, "cacheHitRate": 90.53, "costUsd": 0.0743, "sourceKind": "planner_response", "pricingMatch": "exact"},
                {"id": 102, "tsIso": "2026-12-25T16:58:40Z", "tsMs": 1798217920000, "agent": "codex", "agentLabel": "Codex", "model": "gpt-6.3-astra", "sessionId": "codex:sess-mock-002", "workspaceId": "agent-lens", "workspaceLabel": "agent-lens", "inputTokens": 8_200, "outputTokens": 1_420, "cacheReadTokens": 64_000, "cacheWriteTokens": 0, "reasoningTokens": 410, "durationMs": 23600, "effectiveTps": 60.2, "totalTokens": 73_620, "cacheHitRate": 88.64, "costUsd": 0.0578, "sourceKind": "token_count", "pricingMatch": "exact"},
            ],
        },
        "filterOptions": {
            "agents": [
                {"id": "antigravity", "label": "Antigravity"},
                {"id": "claude", "label": "Claude Code"},
                {"id": "codex", "label": "Codex"},
                {"id": "pi", "label": "Pi"},
            ],
            "models": ["claude-opus-5-5", "gemini-4-neon-high", "gpt-6.3-astra"],
            "workspaces": [
                {"id": "agent-lens", "label": "agent-lens"},
                {"id": "api-service", "label": "api-service"},
            ],
        },
    }


def get_mock_usage_day_payload(
    start_date: str,
    end_date: str = "",
    mock_state: Optional[str] = None,
) -> Dict[str, Any]:
    state_key = _validate_mock_state(mock_state)
    end_clean = end_date or start_date
    single = end_clean == start_date
    if state_key == "empty":
        return {
            "ok": True,
            "startDate": start_date,
            "endDate": end_clean,
            "granularity": "hour" if single else "day",
            "summary": {"totalCostUsd": 0.0, "totalRequests": 0, "inputTokens": 0, "outputTokens": 0, "cacheReadTokens": 0, "cacheWriteTokens": 0, "reasoningTokens": 0, "totalTokens": 0, "cacheHitRate": 0.0, "activeSessions": 0, "activeDays": 0, "avgCostPerDayUsd": 0.0, "avgTokensPerRequest": 0},
            "trends": [],
            "topModels": [],
            "byAgent": [],
        }
    trends = [
        {
            "bucket": f"{start_date} {h:02d}:00",
            "label": f"{h:02d}:00",
            "requests": 0 if h < 9 or h > 21 else 4 + (h % 5) * 3,
            "inputTokens": 0 if h < 9 or h > 21 else 45_000 + (h % 4) * 12_000,
            "outputTokens": 0 if h < 9 or h > 21 else 11_000 + (h % 3) * 3_000,
            "cacheReadTokens": 0 if h < 9 or h > 21 else 420_000 + (h % 5) * 90_000,
            "cacheWriteTokens": 0,
            "totalTokens": 0 if h < 9 or h > 21 else 476_000 + (h % 5) * 105_000,
            "costUsd": 0.0 if h < 9 or h > 21 else round(0.32 + (h % 5) * 0.14, 4),
            "byAgent": {
                "antigravity": {"tokens": 0 if h < 9 or h > 21 else 280_000, "costUsd": 0.2, "requests": 3},
                "claude": {"tokens": 0 if h < 9 or h > 21 else 120_000, "costUsd": 0.12, "requests": 2},
                "codex": {"tokens": 0 if h < 9 or h > 21 else 76_000, "costUsd": 0.08, "requests": 1},
                "pi": {"tokens": 0, "costUsd": 0.0, "requests": 0},
            },
        }
        for h in range(24)
    ]
    return {
        "ok": True,
        "startDate": start_date,
        "endDate": end_clean,
        "granularity": "hour" if single else "day",
        "summary": {
            "totalCostUsd": 8.17,
            "totalRequests": 111,
            "inputTokens": 890_000,
            "outputTokens": 215_000,
            "cacheReadTokens": 8_480_000,
            "cacheWriteTokens": 41_000,
            "reasoningTokens": 38_000,
            "totalTokens": 9_626_000,
            "cacheHitRate": 90.11,
            "activeSessions": 6,
            "activeDays": 1,
            "avgCostPerDayUsd": 8.17,
            "avgTokensPerRequest": 86_721,
        },
        "trends": trends,
        "topModels": [
            {"model": "gemini-4-neon-high", "agent": "antigravity", "agents": ["antigravity"], "requests": 62, "inputTokens": 480_000, "outputTokens": 120_000, "cacheReadTokens": 4_900_000, "cacheWriteTokens": 0, "reasoningTokens": 18_000, "totalTokens": 5_500_000, "cacheHitRate": 91.08, "costUsd": 4.35, "shareCost": 53.2, "shareTokens": 57.1, "pricingMatch": "exact"},
        ],
        "byAgent": [
            {"agent": "antigravity", "label": "Antigravity", "requests": 62, "sessions": 3, "inputTokens": 480_000, "outputTokens": 120_000, "cacheReadTokens": 4_900_000, "cacheWriteTokens": 0, "reasoningTokens": 18_000, "totalTokens": 5_500_000, "cacheHitRate": 91.08, "costUsd": 4.35, "shareCost": 53.2, "shareTokens": 57.1, "topModel": "gemini-4-neon-high"},
        ],
    }


def get_mock_usage_summary_payload(mock_state: Optional[str] = None) -> Dict[str, Any]:
    dash = get_mock_usage_payload(mock_state, range_key="7d")
    return {
        "ok": True,
        "mockState": dash.get("mockState"),
        "scannedAt": dash["scannedAt"],
        "cacheStats": dash["cacheStats"],
        "currency": dash["currency"],
        "exchangeRates": dash["exchangeRates"],
        "today": dash["summary"],
        "last7d": dash["summary"],
        "last30d": dash["summary"],
        "liveSummary": dash["liveSummary"],
        "liveSessions": dash["liveSessions"],
        "quotas": dash["quotas"],
        "activeBlock": dash["activeBlock"],
        "recentBlocksCount": len(dash["blocks"]),
        "daily7": [
            {"date": t["bucket"], "label": t["label"], "tokens": t["totalTokens"], "costUsd": t["costUsd"], "requests": t["requests"]}
            for t in dash["trends"]
        ],
        "byAgentToday": dash["byAgent"],
        "byAgent7d": dash["byAgent"],
        "byAgent30d": dash["byAgent"],
        "topModelsToday": dash["byModel"][:5],
        "topModels7d": dash["byModel"][:5],
        "topModels30d": dash["byModel"][:5],
    }
