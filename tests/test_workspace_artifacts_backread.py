#!/usr/bin/env python3
"""Hermetic unit tests for read-only `.agent-artifacts/` parser, 4-CLI correlation, and Backread integrations."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.checkup.scanners import (  # noqa: E402
    ANTIGRAVITY_RULE_MAX_BYTES,
    CODEX_PROJECT_DOC_MAX_BYTES,
    TEMP_ARTIFACT_DIR_NAMES,
    scan_static_rule_governance,
    scan_workspace_artifact_contracts,
    scan_workspace_rot,
)
from lens_data.goals import (  # noqa: E402
    bind_readonly_goal,
    build_goal_effects_projection,
)
from lens_data.matter_ledger.discovery import discover_local_candidates  # noqa: E402
from lens_data.matter_ledger.store import SqliteLedgerStore  # noqa: E402
from lens_data.server import dispatch_request  # noqa: E402
from lens_data.session_store import SessionStore  # noqa: E402
from lens_data.workspace_artifacts import (  # noqa: E402
    EVIDENCE_HASH_KEYS,
    MAX_ARTIFACT_FILE_BYTES,
    VERIFIER_PRODUCER,
    build_workspace_artifacts_snapshot,
    compute_evidence_output_sha256,
    correlate_workspace_artifacts,
    discover_workspace_artifacts,
    verify_evidence_record,
)


def _sha256_file(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _init_git_repo(repo: pathlib.Path, branch: str = "main") -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", branch], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "artifacts@example.invalid"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Artifacts Test"], cwd=str(repo), check=True)
    (repo / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial commit"], cwd=str(repo), check=True)
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _make_evidence_payload(
    *,
    task_id: str = "task-alpha",
    run_id: str = "run-001",
    ts: str = "2026-12-26T08:00:00Z",
    producer: str = VERIFIER_PRODUCER,
    command: Optional[List[str]] = None,
    command_str: Optional[str] = None,
    cwd: str = "/Users/example/code/demo-repo",
    branch: str = "feat/demo",
    head_sha: str = "1234567890abcdef1234567890abcdef12345678",
    dirty_files_count: int = 0,
    exit_code: int = 0,
    passed: bool = True,
    duration_ms: int = 125,
    stdout_tail: str = "Ran 3 tests in 0.02s\nOK\n",
    stderr_tail: str = "",
    agent: str = "codex",
    session_id: str = "codex-sess-1",
    tamper_hash: Optional[str] = None,
) -> Dict[str, Any]:
    cmd = list(command) if command is not None else ["python3", "-m", "unittest", "tests/test_core.py"]
    payload: Dict[str, Any] = {
        "schemaVersion": 1,
        "runId": run_id,
        "taskId": task_id,
        "ts": ts,
        "producer": producer,
        "command": cmd,
        "commandStr": command_str if command_str is not None else " ".join(cmd),
        "cwd": cwd,
        "branch": branch,
        "headSha": head_sha,
        "dirtyFilesCount": dirty_files_count,
        "exitCode": exit_code,
        "passed": passed,
        "durationMs": duration_ms,
        "stdoutTail": stdout_tail,
        "stderrTail": stderr_tail,
        "agent": agent,
        "sessionId": session_id,
    }
    canonical = {k: payload[k] for k in EVIDENCE_HASH_KEYS}
    expected_sha = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    payload["outputSha256"] = tamper_hash if tamper_hash is not None else expected_sha
    return payload


def _seed_workspace_artifacts(
    ws: pathlib.Path,
    *,
    active_task_id: str = "task-alpha",
    handoffs: Optional[List[Any]] = None,
    evidence_items: Optional[List[Dict[str, Any]]] = None,
    spec_text: str = "# Task Alpha Spec\n\nImplement deterministic parser.\n",
    plan_text: str = "# Task Alpha Plan\n\n## Steps\n- Parse manifest\n- Verify SHA-256\n",
) -> pathlib.Path:
    art = ws / ".agent-artifacts"
    task_dir = art / "tasks" / active_task_id
    deliv_dir = task_dir / "deliverables"
    deliv_dir.mkdir(parents=True, exist_ok=True)
    (art / "manifest.json").write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "workspaceId": ws.name,
                "workspaceRoot": ".",
                "artifactDir": ".agent-artifacts",
                "gitMode": "local-exclude",
                "gateMode": "cli+git",
                "activeTaskId": active_task_id,
                "canonicalDeliverables": {"report": f".agent-artifacts/tasks/{active_task_id}/deliverables/report.md"},
                "createdAt": "2026-12-26T07:00:00Z",
                "updatedAt": "2026-12-26T09:00:00Z",
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (task_dir / "spec.md").write_text(spec_text, encoding="utf-8")
    (task_dir / "plan.md").write_text(plan_text, encoding="utf-8")
    (deliv_dir / "report.md").write_text("# Report\nAll clean.\n", encoding="utf-8")

    ho_lines: List[str] = []
    for item in handoffs or ():
        if isinstance(item, str):
            ho_lines.append(item)
        else:
            ho_lines.append(json.dumps(item, ensure_ascii=False))
    (art / "handoffs.jsonl").write_text("\n".join(ho_lines) + ("\n" if ho_lines else ""), encoding="utf-8")

    for ev in evidence_items or ():
        tid = str(ev.get("taskId") or active_task_id)
        rid = str(ev.get("runId") or "run-001")
        ev_file = art / "evidence" / tid / f"{rid}.json"
        ev_file.parent.mkdir(parents=True, exist_ok=True)
        ev_file.write_text(json.dumps(ev, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return art


class TestDiscoverWorkspaceArtifacts(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="backread-wa-disc-")
        self.addCleanup(self._td.cleanup)
        self.root = pathlib.Path(self._td.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.ws = self.root / "ws-demo"
        self.head_sha = _init_git_repo(self.ws)

    def test_absent_artifact_dir_is_strictly_readonly(self) -> None:
        # Verify cold import order works cleanly without circular imports
        proc = subprocess.run(
            [sys.executable, "-c", "import lens_data.workspace_artifacts as wa; assert wa.VERIFIER_PRODUCER == 'agent-artifacts/verify'"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        res = discover_workspace_artifacts(self.ws, home_dir=self.home)
        self.assertTrue(res["ok"])
        self.assertFalse(res["present"])
        self.assertTrue(res["isGitRepo"])
        self.assertTrue(res["repoCommonDir"])
        self.assertIsNone(res["manifest"])
        self.assertEqual(res["tasks"], [])
        self.assertFalse((self.ws / ".agent-artifacts").exists())
        self.assertFalse((self.home / ".agent-lens").exists())

    def test_valid_discovery_malformed_jsonl_tamper_redaction_and_symlinks(self) -> None:
        valid_ev = _make_evidence_payload(
            task_id="task-alpha",
            run_id="run-pass",
            cwd=str(self.ws),
            head_sha=self.head_sha,
            exit_code=0,
            passed=True,
            stdout_tail="OK token=sk-ant-api03-secretvalue1234567890abcdef\n",
            command=["python3", "-m", "unittest"],
            command_str="Authorization: Bearer supersecretvalue9999 python3 -m unittest",
        )
        tampered_ev = _make_evidence_payload(
            task_id="task-alpha",
            run_id="run-tampered",
            cwd=str(self.ws),
            head_sha=self.head_sha,
            exit_code=0,
            passed=True,
        )
        tampered_ev["stdoutTail"] = "HAND EDITED PASS"

        untrusted_ev = _make_evidence_payload(
            task_id="task-alpha",
            run_id="run-fake-producer",
            producer="manual/fake",
            cwd=str(self.ws),
            head_sha=self.head_sha,
            exit_code=0,
            passed=True,
        )

        inconsistent_ev = _make_evidence_payload(
            task_id="task-alpha",
            run_id="run-bad-exit",
            cwd=str(self.ws),
            head_sha=self.head_sha,
            exit_code=1,
            passed=True,
        )

        good_handoff = {
            "schemaVersion": 1,
            "id": "ho-1",
            "ts": "2026-12-26T08:15:00Z",
            "taskId": "task-alpha",
            "agent": "codex",
            "sessionId": "codex-sess-1",
            "repoCommonDir": "",
            "worktree": str(self.ws),
            "branch": "main",
            "baseSha": self.head_sha,
            "headSha": self.head_sha,
            "status": "ready_for_handoff",
            "summary": "Completed parser with api_key=sk-ant-1234567890abcdefghij1234",
            "deliverables": [".agent-artifacts/tasks/task-alpha/deliverables/report.md"],
            "evidenceRefs": [".agent-artifacts/evidence/task-alpha/run-pass.json"],
            "nextOwner": "claude",
            "nextSteps": ["Review evidence"],
            "openQuestions": [],
        }

        art = _seed_workspace_artifacts(
            self.ws,
            active_task_id="task-alpha",
            spec_text="# Spec\nDo not leak GITHUB_TOKEN=ghp_1234567890abcdefghijklmnop1234\n",
            handoffs=[
                good_handoff,
                "{not valid json",
                json.dumps({"schemaVersion": True, "taskId": "task-alpha"}),
                json.dumps({"schemaVersion": 1, "id": "ho-missing-task"}),
            ],
            evidence_items=[valid_ev, tampered_ev, untrusted_ev, inconsistent_ev],
        )

        # Add secret deliverable and symlink traps
        outside_file = self.root / "outside.md"
        outside_file.write_text("SECRET OUTSIDE\n", encoding="utf-8")
        deliv_dir = art / "tasks" / "task-alpha" / "deliverables"
        (deliv_dir / ".env").write_text("SECRET_KEY=abcdefgh1234567890\n", encoding="utf-8")
        os.symlink(str(outside_file), str(deliv_dir / "linked.md"))
        os.symlink(str(outside_file), str(art / "evidence" / "task-alpha" / "run-symlink.json"))

        res = discover_workspace_artifacts(self.ws, home_dir=self.home)
        self.assertTrue(res["ok"])
        self.assertTrue(res["present"])
        self.assertEqual(res["manifest"]["activeTaskId"], "task-alpha")

        # Malformed handoffs reported without crashing
        self.assertEqual(len(res["handoffs"]), 1)
        self.assertEqual(res["diagnostics"]["malformedLines"], 3)
        self.assertEqual(len(res["diagnostics"]["malformedDetails"]), 3)

        # Secret redaction verified across spec, handoff, and verified evidence
        task = res["tasks"][0]
        self.assertNotIn("ghp_1234567890", task["spec"]["excerpt"])
        self.assertIn("<REDACTED", task["spec"]["excerpt"])
        self.assertNotIn("sk-ant-1234567890", res["handoffs"][0]["summary"])

        # Deliverables inventory skips both symlink and secret path
        deliv_names = [d["name"] for d in task["deliverables"]]
        self.assertEqual(deliv_names, ["report.md"])
        self.assertTrue(any("linked.md" in s for s in res["diagnostics"]["symlinkRejections"]))
        self.assertTrue(any("run-symlink.json" in s for s in res["diagnostics"]["symlinkRejections"]))
        self.assertTrue(any(".env" in s for s in res["diagnostics"]["secretPathRejections"]))

        # Evidence integrity verification
        by_run = {ev["runId"]: ev for ev in res["evidence"]}
        self.assertTrue(by_run["run-pass"]["integrityValid"])
        self.assertTrue(by_run["run-pass"]["hashValid"])
        self.assertTrue(by_run["run-pass"]["producerValid"])
        self.assertTrue(by_run["run-pass"]["passed"])
        self.assertNotIn("sk-ant-api03-secretvalue", by_run["run-pass"]["stdoutTail"])
        self.assertNotIn("supersecretvalue9999", by_run["run-pass"]["commandStr"])

        self.assertFalse(by_run["run-tampered"]["integrityValid"])
        self.assertFalse(by_run["run-tampered"]["hashValid"])
        self.assertTrue(by_run["run-tampered"]["tampered"])
        self.assertFalse(by_run["run-tampered"]["passed"])

        self.assertFalse(by_run["run-fake-producer"]["integrityValid"])
        self.assertFalse(by_run["run-fake-producer"]["producerValid"])
        self.assertFalse(by_run["run-fake-producer"]["passed"])

        self.assertFalse(by_run["run-bad-exit"]["integrityValid"])
        self.assertFalse(by_run["run-bad-exit"]["passed"])

        self.assertEqual(task["verifiedEvidenceCount"], 1)
        self.assertEqual(task["verifiedPassedCount"], 1)
        self.assertEqual(task["tamperedEvidenceCount"], 3)

    def test_symlinked_root_artifact_dir_and_oversized_file_rejected(self) -> None:
        real_art = self.root / "external-art"
        real_art.mkdir()
        os.symlink(str(real_art), str(self.ws / ".agent-artifacts"))
        res_sym = discover_workspace_artifacts(self.ws, home_dir=self.home)
        self.assertFalse(res_sym["present"])
        self.assertIn(".agent-artifacts", res_sym["diagnostics"]["symlinkRejections"])

        # Replace with real directory containing an oversized plan.md (> 256 KiB)
        (self.ws / ".agent-artifacts").unlink()
        _seed_workspace_artifacts(
            self.ws,
            plan_text="x" * (MAX_ARTIFACT_FILE_BYTES + 1024),
        )
        res_big = discover_workspace_artifacts(self.ws, home_dir=self.home)
        self.assertTrue(res_big["present"])
        self.assertFalse(res_big["tasks"][0]["plan"]["exists"])
        self.assertEqual(res_big["tasks"][0]["plan"]["error"], "file_too_large")

    def test_parse_cache_caches_valid_only_and_never_caches_errors(self) -> None:
        (self.home / ".agent-lens").mkdir(parents=True, exist_ok=True)
        valid_ev = _make_evidence_payload(task_id="task-alpha", run_id="run-cache", cwd=str(self.ws))
        art = _seed_workspace_artifacts(
            self.ws,
            handoffs=["{broken json line"],
            evidence_items=[valid_ev],
        )
        res1 = discover_workspace_artifacts(self.ws, home_dir=self.home)
        self.assertEqual(res1["diagnostics"]["malformedLines"], 1)
        self.assertTrue(res1["evidence"][0]["integrityValid"])

        # Tamper evidence file on disk -> stat sig changes -> MUST detect tamper immediately!
        ev_file = art / "evidence" / "task-alpha" / "run-cache.json"
        raw = json.loads(ev_file.read_text(encoding="utf-8"))
        raw["stdoutTail"] = "tampered after cache"
        ev_file.write_text(json.dumps(raw), encoding="utf-8")

        res2 = discover_workspace_artifacts(self.ws, home_dir=self.home)
        self.assertFalse(res2["evidence"][0]["integrityValid"])
        self.assertTrue(res2["evidence"][0]["tampered"])
        self.assertFalse(res2["evidence"][0]["passed"])

        # Extra check: compute_evidence_output_sha256 ignores non-canonical keys like commandStr/agent/sessionId
        ev_a = _make_evidence_payload(command_str="cmd A", agent="codex", session_id="s1")
        ev_b = dict(ev_a, commandStr="cmd B", agent="claude", sessionId="s2")
        sha_a, miss_a = compute_evidence_output_sha256(ev_a)
        sha_b, miss_b = compute_evidence_output_sha256(ev_b)
        self.assertEqual(miss_a, [])
        self.assertEqual(miss_b, [])
        self.assertEqual(sha_a, sha_b)
        self.assertTrue(verify_evidence_record(ev_b)["integrityValid"])


class TestCorrelateWorkspaceArtifacts(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="backread-wa-corr-")
        self.addCleanup(self._td.cleanup)
        self.root = pathlib.Path(self._td.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.repo = self.root / "repo-main"
        self.head_sha = _init_git_repo(self.repo, branch="main")
        # Create a real sibling git worktree sharing repoCommonDir
        self.wt_dir = self.root / "repo-wt-feat"
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "add", "-q", "-b", "feat/handoff", str(self.wt_dir)],
            check=True,
        )
        self.wt_sha = subprocess.run(
            ["git", "-C", str(self.wt_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def test_layered_provenance_and_candidate_quarantine_across_4_clis(self) -> None:
        handoff_ts = "2026-12-26T08:30:00Z"
        handoff_epoch = 1798273800.0
        _seed_workspace_artifacts(
            self.repo,
            active_task_id="task-sync",
            handoffs=[
                {
                    "schemaVersion": 1,
                    "id": "ho-100",
                    "ts": handoff_ts,
                    "taskId": "task-sync",
                    "agent": "claude",
                    "sessionId": "cl-linked-1",
                    "repoCommonDir": "",
                    "worktree": str(self.wt_dir),
                    "branch": "feat/handoff",
                    "baseSha": self.head_sha,
                    "headSha": self.wt_sha,
                    "status": "ready_for_handoff",
                    "summary": "Handoff to codex",
                    "deliverables": [],
                    "evidenceRefs": [".agent-artifacts/evidence/task-sync/run-1.json"],
                    "nextOwner": "codex",
                    "nextSteps": [],
                    "openQuestions": [],
                }
            ],
        )

        sessions = [
            # 1. LINKED via explicit sessionId in handoffs.jsonl (Claude)
            {
                "provider": "claude",
                "sessionId": "claude:cl-linked-1",
                "title": "Claude handoff work",
                "cwd": str(self.wt_dir),
                "firstTs": handoff_epoch - 600,
                "lastTs": handoff_epoch,
            },
            # 2. LINKED via [task:task-sync] tag in prompt (Antigravity)
            {
                "sourceApp": "antigravity",
                "id": "agy-task-tag",
                "title": "[task:task-sync] Architecture review",
                "cwd": str(self.repo),
                "firstTs": handoff_epoch - 300,
                "lastTs": handoff_epoch + 100,
            },
            # 3. OBSERVED via files_read touching `.agent-artifacts/tasks/task-sync/plan.md` (Pi)
            {
                "provider": "pi",
                "sessionId": "pi:pi-obs-file",
                "title": "Pi read plan",
                "cwd": str(self.repo),
                "files_read": [str(self.repo / ".agent-artifacts" / "tasks" / "task-sync" / "plan.md")],
                "firstTs": handoff_epoch - 100,
                "lastTs": handoff_epoch + 300,
            },
            # 4. OBSERVED via exact (worktree, branch) within handoff window (Codex)
            {
                "provider": "codex",
                "sessionId": "codex:cx-obs-wt",
                "title": "Codex on same worktree & branch",
                "cwd": str(self.wt_dir),
                "gitBranch": "feat/handoff",
                "firstTs": handoff_epoch + 120,
                "lastTs": handoff_epoch + 900,
            },
            # 5. CANDIDATE via same git repoCommonDir (in sibling worktree, different branch, no tags/touches)
            {
                "provider": "codex",
                "sessionId": "codex:cx-cand-same-repo",
                "title": "Unanchored session in sibling worktree",
                "cwd": str(self.wt_dir),
                "gitBranch": "other-branch",
                "firstTs": handoff_epoch + 200,
                "lastTs": handoff_epoch + 400,
            },
            # 6. EXCLUDED: same repo but WAY outside time window (10 days prior)
            {
                "provider": "claude",
                "sessionId": "claude:cl-old-out-of-window",
                "title": "Old unrelated session",
                "cwd": str(self.repo),
                "firstTs": handoff_epoch - 10 * 86400,
                "lastTs": handoff_epoch - 10 * 86400 + 300,
            },
            # 7. EXCLUDED: unrelated repo
            {
                "provider": "pi",
                "sessionId": "pi:pi-other-repo",
                "title": "Unrelated repo session",
                "cwd": str(self.root / "completely-different-repo"),
                "firstTs": handoff_epoch,
                "lastTs": handoff_epoch + 60,
            },
        ]

        corr = correlate_workspace_artifacts(self.repo, sessions, home_dir=self.home)
        self.assertTrue(corr["ok"])

        linked_ids = {s["sessionId"] for s in corr["linked"]}
        observed_ids = {s["sessionId"] for s in corr["observed"]}
        cand_ids = {s["sessionId"] for s in corr["candidates"]}

        self.assertEqual(linked_ids, {"claude:cl-linked-1", "agy-task-tag"})
        self.assertEqual(observed_ids, {"pi:pi-obs-file", "codex:cx-obs-wt"})
        self.assertEqual(cand_ids, {"codex:cx-cand-same-repo"})

        # Strict candidate quarantine check: attributedCount = linked + observed ONLY (excludes candidates!)
        self.assertEqual(corr["summary"]["linkedCount"], 2)
        self.assertEqual(corr["summary"]["observedCount"], 2)
        self.assertEqual(corr["summary"]["attributedCount"], 4)
        self.assertEqual(corr["summary"]["candidateCount"], 1)
        self.assertEqual(corr["byTask"]["task-sync"]["confirmedCount"], 4)
        self.assertEqual(corr["byTask"]["task-sync"]["candidateCount"], 1)

    def test_nongit_workspace_candidate_correlation(self) -> None:
        nongit = self.root / "work-ops-nongit"
        nongit.mkdir(parents=True, exist_ok=True)
        _seed_workspace_artifacts(nongit, active_task_id="ops-1")
        now_ts = 1798273800.0
        sessions = [
            {
                "provider": "claude",
                "sessionId": "claude:ops-cand",
                "title": "Work ops notes",
                "cwd": str(nongit),
                "firstTs": now_ts,
                "lastTs": now_ts + 120,
            }
        ]
        corr = correlate_workspace_artifacts(nongit, sessions, home_dir=self.home)
        self.assertFalse(corr["isGitRepo"])
        self.assertEqual(corr["summary"]["attributedCount"], 0)
        self.assertEqual(corr["summary"]["candidateCount"], 1)
        self.assertEqual(corr["candidates"][0]["sessionId"], "claude:ops-cand")


class TestGoalsAndDiscoveryIntegrations(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="backread-wa-goals-")
        self.addCleanup(self._td.cleanup)
        self.root = pathlib.Path(self._td.name).resolve()
        self.home = self.root / "home"
        self.xdg_data = self.root / "xdg_data"
        self.xdg_config = self.root / "xdg_config"
        self.lens_home = self.root / "agent_lens_home"
        self.code_root = self.home / "code"
        self.repo = self.code_root / "person" / "demo-artifacts-repo"
        for d in (self.home, self.xdg_data, self.xdg_config):
            d.mkdir(parents=True, exist_ok=True)
        self.head_sha = _init_git_repo(self.repo, branch="feat/artifacts")
        self._env_patcher = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "XDG_DATA_HOME": str(self.xdg_data),
                "XDG_CONFIG_HOME": str(self.xdg_config),
                "AGENT_LENS_HOME": str(self.lens_home),
                "AGENT_LENS_NO_PARSE_CACHE": "1",
            },
            clear=False,
        )
        self._env_patcher.start()
        self.addCleanup(self._env_patcher.stop)

    def _seed_matter(self, title: str) -> str:
        db_path = self.xdg_data / "agent-lens" / "ledger.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        store = SqliteLedgerStore(db_path)
        matter = store.seed_matter(
            title,
            category="Core",
            next_action="Verify evidence",
            done_when="All tests pass",
            scope_hint=str(self.repo),
        )
        return matter.code

    def test_goals_attribution_task_anchor_git_branch_and_script_evidence(self) -> None:
        matter_code = self._seed_matter("Workspace artifact verification")

        valid_ev = _make_evidence_payload(
            task_id="task-ship",
            run_id="run-valid-1",
            cwd=str(self.repo),
            branch="feat/artifacts",
            head_sha=self.head_sha,
            command=["python3", "-m", "unittest", "tests/test_core.py"],
            exit_code=0,
            passed=True,
            agent="codex",
            session_id="codex-1",
        )
        tampered_ev = _make_evidence_payload(
            task_id="task-ship",
            run_id="run-tampered-1",
            cwd=str(self.repo),
            branch="feat/artifacts",
            head_sha=self.head_sha,
            exit_code=0,
            passed=True,
            tamper_hash="0" * 64,
        )
        art = _seed_workspace_artifacts(
            self.repo,
            active_task_id="task-ship",
            evidence_items=[valid_ev, tampered_ev],
        )

        # Bind readonly goal to a repo markdown file
        goal_md = self.repo / "GOAL.md"
        goal_md.write_text(
            "# Ship Artifacts\n\n## Verify\n```sh\npython3 -m unittest tests/test_core.py\n```\n",
            encoding="utf-8",
        )
        bind_readonly_goal(
            matter_code,
            str(goal_md),
            allowed_repos=[str(self.repo)],
            home_dir=self.home,
            code_root=self.code_root,
            gemini_dir=self.home / ".gemini",
            agent_lens_home=self.lens_home,
        )

        # Write a Claude session with [task:task-ship] anchor and gitBranch
        claude_sess = self.home / ".claude" / "projects" / "demo-artifacts-repo" / "cl-task-anchor.jsonl"
        claude_sess.parent.mkdir(parents=True, exist_ok=True)
        now_iso = "2026-12-26T08:20:00Z"
        claude_events = [
            {
                "type": "user",
                "timestamp": now_iso,
                "cwd": str(self.repo),
                "gitBranch": "feat/artifacts",
                "message": {"role": "user", "content": "[task:task-ship] Please verify the parser."},
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-26T08:21:00Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "tu-1", "name": "Bash", "input": {"command": "python3 -m unittest tests/test_core.py"}},
                    ],
                },
            },
            {
                "type": "user",
                "timestamp": "2026-12-26T08:21:05Z",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "tu-1", "content": "exit code 0\nOK"}],
                },
            },
        ]
        claude_sess.write_text("\n".join(json.dumps(e) for e in claude_events) + "\n", encoding="utf-8")

        # Write a Codex session that touches `.agent-artifacts/tasks/task-ship/plan.md` and carries git branch in session_meta
        codex_uuid = "019b5835-1111-7222-8333-444455556666"
        codex_sess = self.home / ".codex" / "sessions" / "2026" / "12" / "26" / f"rollout-2026-12-26T08-25-00-{codex_uuid}.jsonl"
        codex_sess.parent.mkdir(parents=True, exist_ok=True)
        codex_events = [
            {
                "type": "session_meta",
                "timestamp": "2026-12-26T08:25:00Z",
                "payload": {
                    "id": codex_uuid,
                    "cwd": str(self.repo),
                    "git": {"branch": "feat/artifacts", "commit_hash": self.head_sha},
                },
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-26T08:25:05Z",
                "payload": {"type": "user_message", "message": "Inspect the plan file"},
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-26T08:25:10Z",
                "payload": {
                    "type": "function_call",
                    "name": "read_file",
                    "call_id": "fc-1",
                    "arguments": json.dumps({"path": str(art / "tasks" / "task-ship" / "plan.md")}),
                },
            },
        ]
        codex_sess.write_text("\n".join(json.dumps(e) for e in codex_events) + "\n", encoding="utf-8")

        ledger_db = self.xdg_data / "agent-lens" / "ledger.db"
        ledger_sha_before = _sha256_file(ledger_db)

        proj = build_goal_effects_projection(
            matter_code,
            home_dir=self.home,
            agent_lens_home=self.lens_home,
        )

        # Ledger DB must remain 100% untouched (read-only boundary)
        self.assertEqual(_sha256_file(ledger_db), ledger_sha_before)

        sess_by_id = {s["sessionId"]: s for s in proj["sessions"]}
        self.assertIn("claude:cl-task-anchor", sess_by_id)
        self.assertEqual(sess_by_id["claude:cl-task-anchor"]["level"], "linked")
        self.assertEqual(sess_by_id["claude:cl-task-anchor"]["gitBranch"], "feat/artifacts")

        codex_hit = next((s for s in proj["sessions"] if s["provider"] == "codex"), None)
        self.assertIsNotNone(codex_hit)
        assert codex_hit is not None
        self.assertEqual(codex_hit["level"], "observed")
        self.assertEqual(codex_hit["gitBranch"], "feat/artifacts")
        self.assertIn(".agent-artifacts/tasks/task-ship/plan.md", codex_hit["reason"])

        verif = proj["verification"]
        script_runs = verif["scriptEvidence"]
        self.assertEqual(len(script_runs), 1)
        self.assertEqual(script_runs[0]["runId"], "run-valid-1")
        self.assertEqual(script_runs[0]["provenance"], "script_evidence")
        self.assertTrue(script_runs[0]["integrityValid"])
        self.assertTrue(script_runs[0]["passed"])
        self.assertTrue(script_runs[0]["matchesSuggested"])

        # Tampered evidence MUST NOT appear in scriptEvidence or observedRuns, only flaggedEvidence with passed=False!
        obs_run_ids = [r.get("runId") for r in verif["observedRuns"]]
        self.assertIn("run-valid-1", obs_run_ids)
        self.assertNotIn("run-tampered-1", obs_run_ids)
        self.assertTrue(any(r.get("provenance") == "session_observed_cmd" for r in verif["observedRuns"]))

        flagged = verif["flaggedEvidence"]
        self.assertEqual(len(flagged), 1)
        self.assertEqual(flagged[0]["runId"], "run-tampered-1")
        self.assertEqual(flagged[0]["provenance"], "unverified_script_evidence")
        self.assertFalse(flagged[0]["integrityValid"])
        self.assertFalse(flagged[0]["passed"])
        self.assertTrue(flagged[0]["tampered"])

    def test_matter_ledger_discovery_surfaces_active_artifacts_and_verified_evidence_only(self) -> None:
        valid_ev = _make_evidence_payload(task_id="task-ship", run_id="run-good", cwd=str(self.repo), exit_code=0, passed=True)
        tampered_ev = _make_evidence_payload(task_id="task-ship", run_id="run-bad", cwd=str(self.repo), tamper_hash="f" * 64)
        _seed_workspace_artifacts(
            self.repo,
            active_task_id="task-ship",
            handoffs=[
                {
                    "schemaVersion": 1,
                    "id": "ho-1",
                    "ts": "2026-12-26T08:00:00Z",
                    "taskId": "task-ship",
                    "agent": "codex",
                    "sessionId": "s1",
                    "status": "in_progress",
                    "summary": "Initial work",
                }
            ],
            evidence_items=[valid_ev, tampered_ev],
        )

        res = discover_local_candidates("", repos=[str(self.repo)], home_dir=self.home)
        self.assertTrue(res["ok"])
        docs = res["docs"]
        labels = [d["label"] for d in docs]
        self.assertIn("task-ship/spec.md", labels)
        self.assertIn("task-ship/plan.md", labels)
        self.assertIn("handoffs.jsonl", labels)
        self.assertIn("task-ship/run-good.json", labels)
        # Tampered evidence MUST NOT be surfaced as a verified candidate
        self.assertNotIn("task-ship/run-bad.json", labels)

        ev_cand = next(d for d in docs if d["label"] == "task-ship/run-good.json")
        self.assertEqual(ev_cand["kind"], "evidence")
        self.assertTrue(ev_cand["integrityValid"])
        self.assertEqual(ev_cand["provenance"], "script_evidence")


class TestCheckupScannersIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="backread-wa-checkup-")
        self.addCleanup(self._td.cleanup)
        self.root = pathlib.Path(self._td.name).resolve()
        self.home = self.root / "home"
        self.gemini = self.home / ".gemini"
        self.global_agents = self.home / ".agents"
        self.code_root = self.home / "code"
        self.ws = self.code_root / "person" / "checkup-repo"
        for d in (self.home, self.gemini, self.global_agents, self.ws):
            d.mkdir(parents=True, exist_ok=True)
        _init_git_repo(self.ws)
        self.ws_node = {
            "id": "ws-checkup-repo",
            "label": "checkup-repo",
            "relPath": "person/checkup-repo",
            "fullPath": str(self.ws),
        }

    def test_artifact_dir_not_flagged_as_temp_clutter(self) -> None:
        self.assertNotIn(".agent-artifacts", TEMP_ARTIFACT_DIR_NAMES)
        art = _seed_workspace_artifacts(self.ws, active_task_id="t1")
        (art / "tasks" / "t1" / "deliverables" / "big.txt").write_text("a" * 4096, encoding="utf-8")
        rot_findings = scan_workspace_rot(
            self.home,
            self.code_root,
            [self.ws_node],
            now_ts=time.time(),
            dir_size_threshold_bytes=1,
        )
        large_dirs = [f for f in rot_findings if f.get("category") == "large_temp_or_cache_dir"]
        self.assertFalse(any(".agent-artifacts" in str(f.get("path") or "") for f in large_dirs))

    def test_artifact_drift_agents_md_budgets_and_claude_shadowing(self) -> None:
        # 1. Seed malformed handoffs + tampered evidence
        tampered = _make_evidence_payload(task_id="t1", run_id="r-bad", cwd=str(self.ws), tamper_hash="a" * 64)
        _seed_workspace_artifacts(
            self.ws,
            active_task_id="t1",
            handoffs=["{malformed json"],
            evidence_items=[tampered],
        )

        # 2. Seed global ~/.codex/AGENTS.md (10,000 B) + root AGENTS.md (24,500 B > 24,000 B Antigravity cap; combined > 32,768 B Codex cap)
        (self.home / ".codex").mkdir(parents=True, exist_ok=True)
        (self.home / ".codex" / "AGENTS.md").write_text("g" * 10_000, encoding="utf-8")
        (self.ws / "AGENTS.md").write_text("a" * (ANTIGRAVITY_RULE_MAX_BYTES + 500), encoding="utf-8")

        # 3. Seed CLAUDE.md and CLAUDE.local.md lacking @AGENTS.md
        (self.ws / "CLAUDE.md").write_text("# Local Claude rules without import\n", encoding="utf-8")
        (self.ws / "CLAUDE.local.md").write_text("# Personal overrides without import\n", encoding="utf-8")

        findings = scan_static_rule_governance(self.home, self.gemini, self.global_agents, [self.ws_node])
        cats = {f["category"] for f in findings}
        self.assertIn("workspace_artifact_malformed_handoffs", cats)
        self.assertIn("workspace_artifact_tampered_evidence", cats)
        self.assertIn("agents_md_byte_budget", cats)
        self.assertIn("agents_md_codex_chain_budget", cats)
        self.assertIn("claude_shadows_agents_md", cats)

        shadow_files = {
            f["evidence"]["relativePath"]
            for f in findings
            if f["category"] == "claude_shadows_agents_md"
        }
        self.assertEqual(shadow_files, {"CLAUDE.md", "CLAUDE.local.md"})

        # Adding @AGENTS.md to CLAUDE.md eliminates shadowing for CLAUDE.md while keeping CLAUDE.local.md flagged
        (self.ws / "CLAUDE.md").write_text("@AGENTS.md\n# Extra notes\n", encoding="utf-8")
        findings_after_include = scan_workspace_artifact_contracts(self.home, self.gemini, [self.ws_node])
        shadow_after = {
            f["evidence"]["relativePath"]
            for f in findings_after_include
            if f["category"] == "claude_shadows_agents_md"
        }
        self.assertEqual(shadow_after, {"CLAUDE.local.md"})

        # Setting instructionFiles=claude-md-and-agents-md in ~/.claude/settings.json eliminates all shadowing warnings
        (self.home / ".claude").mkdir(parents=True, exist_ok=True)
        (self.home / ".claude" / "settings.json").write_text(
            json.dumps({
                "pluginConfigs": {
                    "cc-plugin-agents-md@builtin": {
                        "options": {"instructionFiles": "claude-md-and-agents-md"},
                    }
                }
            }),
            encoding="utf-8",
        )
        findings_opt_in = scan_workspace_artifact_contracts(self.home, self.gemini, [self.ws_node])
        self.assertFalse(any(f["category"] == "claude_shadows_agents_md" for f in findings_opt_in))

        # Check combined Codex chain budget independently when root AGENTS.md is under 24 KB (e.g. 16 KB + 10 KB global + 8 KB nested > 32,768 B)
        (self.ws / "AGENTS.md").write_text("a" * 16_000, encoding="utf-8")
        nested = self.ws / "packages" / "core"
        nested.mkdir(parents=True, exist_ok=True)
        (nested / "AGENTS.md").write_text("n" * 8_000, encoding="utf-8")
        findings_chain = scan_workspace_artifact_contracts(self.home, self.gemini, [self.ws_node])
        chain_cats = {f["category"] for f in findings_chain}
        self.assertNotIn("agents_md_byte_budget", chain_cats)
        self.assertIn("agents_md_codex_chain_budget", chain_cats)
        chain_finding = next(f for f in findings_chain if f["category"] == "agents_md_codex_chain_budget")
        self.assertGreater(chain_finding["evidence"]["combinedBytes"], CODEX_PROJECT_DOC_MAX_BYTES)


class TestServerWorkspaceArtifactsApi(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="backread-wa-http-")
        self.addCleanup(self._td.cleanup)
        self.root = pathlib.Path(self._td.name).resolve()
        self.home = self.root / "home"
        self.code_root = self.home / "code"
        self.ws = self.code_root / "person" / "allowed-ws"
        self.outside_ws = self.root / "outside-ws"
        self.lens_home = self.root / "lens-home"
        for d in (self.home, self.ws, self.outside_ws):
            d.mkdir(parents=True, exist_ok=True)
        _init_git_repo(self.ws)
        _init_git_repo(self.outside_ws)
        valid_ev = _make_evidence_payload(task_id="t-api", run_id="r-api-1", cwd=str(self.ws))
        _seed_workspace_artifacts(self.ws, active_task_id="t-api", evidence_items=[valid_ev])
        _seed_workspace_artifacts(self.outside_ws, active_task_id="t-secret")

        self.store = SessionStore(
            home_dir=self.home,
            code_root=self.code_root,
            global_agents_dir=self.home / ".agents",
            gemini_dir=self.home / ".gemini",
        )

    def test_get_workspace_artifacts_allowlist_and_no_store(self) -> None:
        # 1. Allowed workspace -> 200, Cache-Control: no-store, no CORS header
        st, hdrs, raw = dispatch_request(
            "GET",
            f"/api/workspace-artifacts?workspace={self.ws}",
            self.store,
            host="127.0.0.1:4318",
            origin="http://127.0.0.1:4318",
            repo_path=self.ws,
            agent_lens_home=self.lens_home,
        )
        self.assertEqual(st, 200, raw.decode("utf-8"))
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")
        self.assertNotIn("Access-Control-Allow-Origin", hdrs)
        body = json.loads(raw.decode("utf-8"))
        self.assertTrue(body["ok"])
        self.assertTrue(body["present"])
        self.assertEqual(body["manifest"]["activeTaskId"], "t-api")
        self.assertEqual(len(body["evidence"]), 1)
        self.assertTrue(body["evidence"][0]["integrityValid"])

        # 2. Outside allowlist -> 403 workspace_outside_allowlist + Cache-Control: no-store
        st_out, hdrs_out, raw_out = dispatch_request(
            "GET",
            f"/api/workspace-artifacts?workspace={self.outside_ws}",
            self.store,
            host="127.0.0.1:4318",
            origin="http://127.0.0.1:4318",
            repo_path=self.ws,
            agent_lens_home=self.lens_home,
        )
        self.assertEqual(st_out, 403)
        self.assertEqual(hdrs_out.get("Cache-Control"), "no-store")
        self.assertEqual(json.loads(raw_out.decode("utf-8"))["error"], "workspace_outside_allowlist")

        # 3. Secret path -> 403 secret_path_blocked
        ssh_dir = self.home / ".ssh"
        ssh_dir.mkdir(exist_ok=True)
        st_sec, _, raw_sec = dispatch_request(
            "GET",
            f"/api/workspace-artifacts?workspace={ssh_dir}",
            self.store,
            host="127.0.0.1:4318",
            origin="http://127.0.0.1:4318",
            repo_path=self.ws,
            agent_lens_home=self.lens_home,
        )
        self.assertEqual(st_sec, 403)
        self.assertEqual(json.loads(raw_sec.decode("utf-8"))["error"], "secret_path_blocked")

        # 4. Missing or relative workspace -> 400
        st_rel, _, raw_rel = dispatch_request(
            "GET",
            "/api/workspace-artifacts?workspace=relative/path",
            self.store,
            host="127.0.0.1:4318",
            origin="http://127.0.0.1:4318",
            repo_path=self.ws,
            agent_lens_home=self.lens_home,
        )
        self.assertEqual(st_rel, 400)
        self.assertEqual(json.loads(raw_rel.decode("utf-8"))["error"], "absolute_path_required")

        # 5. Cross-port origin -> 403
        st_cp, hdrs_cp, _ = dispatch_request(
            "GET",
            f"/api/workspace-artifacts?workspace={self.ws}",
            self.store,
            host="127.0.0.1:4318",
            origin="http://127.0.0.1:9999",
            repo_path=self.ws,
            agent_lens_home=self.lens_home,
        )
        self.assertEqual(st_cp, 403)
        self.assertNotIn("Access-Control-Allow-Origin", hdrs_cp)

        # 6. POST is strictly forbidden (405 Method Not Allowed)
        st_post, hdrs_post, raw_post = dispatch_request(
            "POST",
            "/api/workspace-artifacts",
            self.store,
            host="127.0.0.1:4318",
            origin="http://127.0.0.1:4318",
            body=b"{}",
            repo_path=self.ws,
            agent_lens_home=self.lens_home,
        )
        self.assertEqual(st_post, 405)
        self.assertEqual(hdrs_post.get("Cache-Control"), "no-store")
        self.assertEqual(json.loads(raw_post.decode("utf-8"))["error"], "method_not_allowed")

        # 7. Snapshot helper returns clean payload directly too
        snap = build_workspace_artifacts_snapshot(self.ws, home_dir=self.home, gemini_dir=self.home / ".gemini")
        self.assertTrue(snap["ok"])
        self.assertTrue(snap["present"])
        self.assertEqual(snap["schemaVersion"], 1)


if __name__ == "__main__":
    unittest.main()
