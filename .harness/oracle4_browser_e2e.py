#!/usr/bin/env python3
"""Oracle 4 Live Browser E2E Verification for Agent Lens.

Runs completely isolated against a live `lens_data.server` (NO --mock-only, NO ?mockState=)
bound to a seeded temporary git repository, isolated AGENT_LENS_HOME, and isolated user home.

Executes all 6 positive headless Playwright browser journeys via real clicks while failing
immediately on ANY `pageerror`, `console.error`, or localhost HTTP >= 400 response, plus
out-of-band negative HTTP/CLI checks and exact SQLite ledger/metrics recomputation:
  1. Explore bounty (`exp-1`): create -> live poll AWAITING_TRIAGE -> merge disabled & 403
     -> drawer diff/logs -> jump to /sessions worktree filter (2 -> 1 -> 2) -> Purge
  2. Deliver bounty (`del-1`): create -> Strike 0 fail -> Strike 1 reads GATE_DIAGNOSTICS_FILE
     & fixes -> READY_TO_MERGE -> Merge -> app.py == "fixed" -> duplicate ID 409 & CLI error
  3. Blocked deliver (`imp-impossible-1`): create -> GATE_BLOCKED -> IMPOSSIBLE.md archived
  4. Session -> Run cockpit (`/sessions`): focus target_repo -> Runs -> sess-main-001
     -> cardiogram spike micro-inspector -> turn stepping -> awakened skill inspector drawer
     (/api/preview) -> deliverable wafer file-preview-sheet (/api/preview) -> equipment chip
     -> Open Config -> /manage
  5. Manage workbench (`/manage`): Skills code-review source preview + offline check-all-updates
     -> Rules edit/save Global GEMINI.md with backup -> Health fix dangling symlink -> 0 Config Drift
  6. Revert -> 100.0% Entry Lock: revert del-1 -> app.py restored -> Revert Rate 100.0%,
     .bh-lock-indicator & .bh-lock-banner visible, new-bounty disabled
  7. Out-of-band negative HTTP 423 + CLI revert_rate_locked + duplicate REVERTED guard +
     exact SQLite ledger.db, decisionLatencySec recomputation, gate_runs & zero in-repo DB
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


def _ensure_playwright() -> None:
    try:
        import playwright.sync_api  # noqa: F401
        return
    except ImportError:
        sys_py = "/usr/bin/python3"
        if Path(sys_py).exists() and os.path.realpath(sys.executable) != os.path.realpath(sys_py):
            os.execv(sys_py, [sys_py, *sys.argv])
        raise


_ensure_playwright()
from playwright.sync_api import sync_playwright  # noqa: E402


GOOGLE_FONTS_RE = re.compile(r"^https?://fonts\.(?:googleapis|gstatic)\.com/")


def _needs_build(repo_root: Path, force_build: bool) -> bool:
    if force_build:
        return True
    dist_index = repo_root / "web" / "dist" / "index.html"
    if not dist_index.is_file():
        return True
    dist_mtime = dist_index.stat().st_mtime
    watch_paths: List[Path] = []
    web_src = repo_root / "web" / "src"
    if web_src.is_dir():
        for root, _dirs, files in os.walk(web_src):
            for fname in files:
                watch_paths.append(Path(root) / fname)
    for extra in ("index.html", "vite.config.ts", "vite.config.js"):
        candidate = repo_root / "web" / extra
        if candidate.is_file():
            watch_paths.append(candidate)
    return any(path.stat().st_mtime > dist_mtime for path in watch_paths)


def _build_frontend(repo_root: Path) -> None:
    web_dir = repo_root / "web"
    if not (web_dir / "package.json").is_file():
        raise RuntimeError(f"Missing web/package.json under {repo_root}")
    proc = subprocess.run(
        ["npm", "--prefix", str(web_dir), "run", "build"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Frontend build failed (rc={proc.returncode}):\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}"
        )


def _create_summaries_db(db_path: Path, rows: Sequence[Dict[str, Any]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    try:
        con.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id text PRIMARY KEY,
                title text NOT NULL DEFAULT "",
                preview text NOT NULL DEFAULT "",
                step_count integer NOT NULL DEFAULT 0,
                last_modified_time datetime NOT NULL,
                workspace_uris text NOT NULL,
                status text NOT NULL DEFAULT "",
                source text NOT NULL DEFAULT "",
                project_id text NOT NULL DEFAULT "",
                agent_name text NOT NULL DEFAULT "",
                parent_conversation_id text NOT NULL DEFAULT "",
                nesting_depth integer NOT NULL DEFAULT 0,
                killed numeric NOT NULL DEFAULT false,
                app_data_dir text NOT NULL DEFAULT "",
                raw_summary blob
            )
            """
        )
        for row in rows:
            con.execute(
                """
                INSERT INTO conversation_summaries (
                    conversation_id, title, preview, step_count, last_modified_time,
                    workspace_uris, status, source, project_id, agent_name,
                    parent_conversation_id, nesting_depth, killed, app_data_dir, raw_summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["conversation_id"],
                    row.get("title", ""),
                    row.get("preview", ""),
                    row.get("step_count", 0),
                    row["last_modified_time"],
                    row.get("workspace_uris", "[]"),
                    row.get("status", "CASCADE_RUN_STATUS_IDLE"),
                    row.get("source", ""),
                    row.get("project_id", ""),
                    row.get("agent_name", ""),
                    row.get("parent_conversation_id", ""),
                    row.get("nesting_depth", 0),
                    row.get("killed", 0),
                    row.get("app_data_dir", "antigravity"),
                    row.get("raw_summary", b""),
                ),
            )
        con.commit()
    finally:
        con.close()


def _write_transcript(brain_dir: Path, events: Sequence[Dict[str, Any]]) -> Path:
    log_path = brain_dir / ".system_generated" / "logs" / "transcript.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        "\n".join(json.dumps(ev, ensure_ascii=False) for ev in events) + "\n",
        encoding="utf-8",
    )
    return log_path


def _seed_environment(repo_root: Path, work_dir: Path) -> Dict[str, Path]:
    work_dir.mkdir(parents=True, exist_ok=True)
    work_real = Path(os.path.realpath(str(work_dir)))

    target_repo = work_real / "target_repo"
    e2e_home = work_real / "e2e_home"
    e2e_user_home = work_real / "e2e_user_home"
    code_root = e2e_user_home / "code"
    store_dir = e2e_user_home / ".local" / "share" / "agent-lens" / "skill-store"
    upstream_dir = e2e_user_home / ".local" / "share" / "agent-lens" / "upstream" / "code-review"
    backup_root = e2e_user_home / ".tmp" / "agent-lens-backups"
    agents_dir = e2e_user_home / ".agents"
    gemini_dir = e2e_user_home / ".gemini"

    for d in (
        target_repo / "tests",
        target_repo / ".harness",
        target_repo / ".agents" / "skills" / "code-review",
        e2e_home,
        code_root,
        store_dir / "code-review",
        upstream_dir,
        backup_root,
        agents_dir / "skills",
        gemini_dir / "config",
        gemini_dir / "antigravity" / "brain",
        gemini_dir / "antigravity-cli" / "brain",
    ):
        d.mkdir(parents=True, exist_ok=True)

    # Canonical code-review skill (identical in upstream, skill-store, and target_repo managed copy)
    skill_md_text = (
        "---\n"
        "name: code-review\n"
        "description: Review Python modules and unit tests for correctness and invariants.\n"
        "---\n\n"
        "# Code Review Skill\n\n"
        "Check `app.py` and ensure all `unittest` suites pass before merging.\n"
    )
    (upstream_dir / "SKILL.md").write_text(skill_md_text, encoding="utf-8")
    (store_dir / "code-review" / "SKILL.md").write_text(skill_md_text, encoding="utf-8")
    (store_dir / "code-review" / ".agent-lens-source.json").write_text(
        json.dumps(
            {
                "slug": "code-review",
                "kind": "local",
                "source": str(upstream_dir),
                "installedAt": "2026-12-01T08:00:00Z",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # Target repo baseline files (committed)
    (target_repo / "app.py").write_text(
        'def get_status() -> str:\n    return "initial"\n',
        encoding="utf-8",
    )
    (target_repo / "tests" / "test_app.py").write_text(
        "import unittest\n"
        "import app\n\n\n"
        "class TestTargetApp(unittest.TestCase):\n"
        "    def test_status_is_fixed(self) -> None:\n"
        '        self.assertEqual(app.get_status(), "fixed")\n\n\n'
        'if __name__ == "__main__":\n'
        "    unittest.main()\n",
        encoding="utf-8",
    )
    (target_repo / ".gitignore").write_text(
        "__pycache__/\n*.pyc\n.gate_artifacts/\n.tmp/\n",
        encoding="utf-8",
    )
    (target_repo / "AGENTS.md").write_text(
        "# Target Repo Rules\n\nKeep `app.py` clean and verified with `unittest`.\n",
        encoding="utf-8",
    )
    (target_repo / ".agents" / "skills" / "code-review" / "SKILL.md").write_text(
        skill_md_text,
        encoding="utf-8",
    )
    (target_repo / ".agents" / "skills" / "code-review" / ".agent-lens-managed.json").write_text(
        json.dumps(
            {
                "slug": "code-review",
                "sourcePath": os.path.realpath(str(store_dir / "code-review")),
                "installedAt": "2026-12-01T08:00:00Z",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    for script_name in ("stage1_hook.sh", "merge_gate.sh"):
        src = repo_root / ".harness" / script_name
        dst = target_repo / ".harness" / script_name
        shutil.copy2(src, dst)
        dst.chmod(0o755)

    (target_repo / ".harness" / "manifest.json").write_text(
        json.dumps(
            {
                "protected_paths": [
                    "tests/test_app.py",
                    ".harness/manifest.json",
                    ".harness/stage1_hook.sh",
                    ".harness/merge_gate.sh",
                ],
                "spike_smoke_cmd": "python3 -c 'import app; assert app.get_status()'",
                "fast_gate_cmd": "python3 -m unittest discover -s tests -p 'test_*.py'",
                "merge_gate_cmd": "./.harness/merge_gate.sh",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    git_cmds = (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "e2e@agent-lens.local"],
        ["git", "config", "user.name", "Agent Lens E2E"],
        ["git", "add", "-A"],
        ["git", "commit", "-q", "-m", "initial target baseline"],
    )
    for cmd in git_cmds:
        subprocess.run(cmd, cwd=str(target_repo), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    # Untracked gitignored draft file in target_repo/.tmp/
    draft_plan = target_repo / ".tmp" / "draft-plan.md"
    draft_plan.parent.mkdir(parents=True, exist_ok=True)
    draft_plan.write_text(
        "# Draft Plan\n\n1. Inspect failing assertion in test_app.py.\n2. Update app.get_status().\n",
        encoding="utf-8",
    )

    # E2E_USER_HOME global rule, skills.json, and auto-fixable dangling symlink
    (gemini_dir / "GEMINI.md").write_text(
        "# Global Antigravity Rules\n\nAlways verify unit tests before merging changes.\n",
        encoding="utf-8",
    )
    (gemini_dir / "config" / "skills.json").write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "path": os.path.realpath(str(store_dir)),
                        "include_only": ["code-review"],
                    }
                ]
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    stale_link = agents_dir / "skills" / "stale-broken-skill"
    if stale_link.is_symlink() or stale_link.exists():
        stale_link.unlink()
    os.symlink("/nonexistent/stale-broken-skill", str(stale_link))

    # Seed human session sess-main-001 + @verifier swarm child sess-main-worker-1
    target_real = os.path.realpath(str(target_repo))
    ws_uri_json = json.dumps([Path(target_real).as_uri()])
    ws_skill_md = os.path.realpath(str(target_repo / ".agents" / "skills" / "code-review" / "SKILL.md"))
    app_py_real = os.path.realpath(str(target_repo / "app.py"))
    draft_plan_real = os.path.realpath(str(draft_plan))

    main_events = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "created_at": "2026-12-01T09:00:00Z",
            "workspacePaths": [target_real],
            "content": "<USER_REQUEST>Review app.py and run unit tests</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-01T09:00:15Z",
            "model": "gemini-2.5-pro",
            "tool_calls": [
                {"name": "read_file", "args": {"Path": json.dumps(ws_skill_md)}},
                {"name": "edit_file", "args": {"Path": json.dumps(app_py_real)}},
                {"name": "write_file", "args": {"Path": json.dumps(draft_plan_real)}},
                {
                    "name": "swarm",
                    "args": {
                        "action": '"add"',
                        "name": '"verifier"',
                        "brief": '"Verify unit tests in target_repo"',
                    },
                },
            ],
        },
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-01T09:00:35Z",
            "model": "gemini-2.5-pro",
            "tool_calls": [
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": '"python3 -m unittest discover -s tests -p test_*.py"',
                        "Cwd": json.dumps(target_real),
                    },
                }
            ],
        },
        {
            "step_index": 3,
            "type": "GENERIC",
            "status": "ERROR",
            "created_at": "2026-12-01T09:00:50Z",
            "content": "Command exited with code 1\nAssertionError: 'initial' != 'fixed'",
        },
        {
            "step_index": 4,
            "type": "USER_INPUT",
            "created_at": "2026-12-01T09:01:20Z",
            "workspacePaths": [target_real],
            "content": "<USER_REQUEST>Record fix plan for app.get_status</USER_REQUEST>",
        },
        {
            "step_index": 5,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-01T09:01:35Z",
            "model": "gemini-2.5-pro",
            "tool_calls": [
                {"name": "write_file", "args": {"Path": json.dumps(draft_plan_real)}},
            ],
        },
        {
            "step_index": 6,
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-01T09:01:45Z",
            "content": "Updated .tmp/draft-plan.md",
        },
    ]
    _write_transcript(gemini_dir / "antigravity" / "brain" / "sess-main-001", main_events)

    worker_events = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "created_at": "2026-12-01T09:00:20Z",
            "workspacePaths": [target_real],
            "content": "<USER_REQUEST>Verify target_repo tests</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-01T09:00:45Z",
            "content": "Reported unittest failure to @coordinator",
        },
    ]
    _write_transcript(gemini_dir / "antigravity" / "brain" / "sess-main-worker-1", worker_events)

    _create_summaries_db(
        gemini_dir / "antigravity" / "conversation_summaries.db",
        [
            {
                "conversation_id": "sess-main-001",
                "title": "Review app.py and unittest failure",
                "preview": "Review app.py and run unit tests",
                "step_count": 7,
                "last_modified_time": "2026-12-01T09:01:45Z",
                "workspace_uris": ws_uri_json,
                "status": "CASCADE_RUN_STATUS_IDLE",
                "source": "swarm",
                "agent_name": "coordinator",
                "parent_conversation_id": "",
                "nesting_depth": 0,
                "app_data_dir": "antigravity",
            },
            {
                "conversation_id": "sess-main-worker-1",
                "title": "Verifier worker",
                "preview": "Verify target_repo tests",
                "step_count": 2,
                "last_modified_time": "2026-12-01T09:00:45Z",
                "workspace_uris": ws_uri_json,
                "status": "CASCADE_RUN_STATUS_IDLE",
                "source": "swarm",
                "agent_name": "verifier",
                "parent_conversation_id": "sess-main-001",
                "nesting_depth": 1,
                "app_data_dir": "antigravity",
            },
        ],
    )

    # Mock runner: handles explore, deliver Strike 0->1 self-heal, *impossible*, AND emits CLI transcript
    mock_runner = work_real / "mock_runner.sh"
    mock_runner.write_text(
        r"""#!/usr/bin/env bash
set -euo pipefail

if [[ -z "${BOUNTY_FILE:-}" || ! -f "$BOUNTY_FILE" ]]; then
  echo "[mock_runner] ERROR: BOUNTY_FILE missing" >&2
  exit 91
fi

MODE="$(grep -E '^mode:' "$BOUNTY_FILE" | head -n1 | awk '{print $2}' | tr -d '"\r')"
BID="$(grep -E '^id:' "$BOUNTY_FILE" | head -n1 | awk '{print $2}' | tr -d '"\r')"
STRIKE="${BOUNTY_STRIKE:-0}"
WORKTREE_DIR="$(pwd -P)"

echo "[mock_runner] id=${BID} mode=${MODE} strike=${STRIKE} cwd=${WORKTREE_DIR}"

if [[ -n "${E2E_GEMINI_DIR:-}" ]]; then
  TRANSCRIPT_DIR="${E2E_GEMINI_DIR}/antigravity-cli/brain/bounty-${BID}/.system_generated/logs"
  mkdir -p "$TRANSCRIPT_DIR"
  /usr/bin/python3 - "${TRANSCRIPT_DIR}/transcript.jsonl" "$BID" "$MODE" "$STRIKE" "$WORKTREE_DIR" <<'PY'
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

out_path = Path(sys.argv[1])
bid, mode, strike, cwd = sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]
now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
events = [
    {
        "step_index": 0,
        "type": "USER_INPUT",
        "created_at": now,
        "workspacePaths": [cwd],
        "content": f"<USER_REQUEST>Execute bounty {bid} ({mode}) strike {strike}</USER_REQUEST>",
    },
    {
        "step_index": 1,
        "type": "PLANNER_RESPONSE",
        "created_at": now,
        "model": "gemini-2.5-pro",
        "tool_calls": [
            {
                "name": "run_command",
                "args": {
                    "CommandLine": json.dumps(f"echo mock-runner {bid} strike {strike}"),
                    "Cwd": json.dumps(cwd),
                },
            }
        ],
    },
    {
        "step_index": 2,
        "type": "GENERIC",
        "status": "DONE",
        "created_at": now,
        "content": f"Completed bounty {bid} strike {strike}",
    },
]
out_path.write_text("\n".join(json.dumps(ev) for ev in events) + "\n", encoding="utf-8")
PY
fi

if [[ "$MODE" == "explore" ]]; then
  printf 'explore spike output for %s\n' "$BID" > spike_notes.txt
  exit 0
fi

if [[ "$BID" == *impossible* ]]; then
  cat > app.py <<'PYEOF'
def get_status() -> str:
    return "permanently_broken"
PYEOF
  exit 0
fi

if [[ "$STRIKE" -eq 0 ]]; then
  cat > app.py <<'PYEOF'
def get_status() -> str:
    return "broken_on_strike_0"
PYEOF
  exit 0
else
  if [[ -z "${GATE_DIAGNOSTICS_FILE:-}" || ! -s "$GATE_DIAGNOSTICS_FILE" ]]; then
    echo "[mock_runner] ERROR: GATE_DIAGNOSTICS_FILE missing or empty on strike ${STRIKE}" >&2
    exit 92
  fi
  echo "[mock_runner] Read diagnostics ($(wc -c < "$GATE_DIAGNOSTICS_FILE") bytes); applying fix."
  cat > app.py <<'PYEOF'
def get_status() -> str:
    return "fixed"
PYEOF
  exit 0
fi
""",
        encoding="utf-8",
    )
    mock_runner.chmod(0o755)

    return {
        "work_dir": work_real,
        "target_repo": target_repo,
        "e2e_home": e2e_home,
        "e2e_user_home": e2e_user_home,
        "code_root": code_root,
        "store_dir": store_dir,
        "upstream_dir": upstream_dir,
        "backup_root": backup_root,
        "agents_dir": agents_dir,
        "gemini_dir": gemini_dir,
        "stale_link": stale_link,
        "mock_runner": mock_runner,
    }


def _stop_server(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        proc.terminate()
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.wait(timeout=3.0)


def _start_live_server(
    repo_root: Path,
    paths: Dict[str, Path],
) -> Tuple[subprocess.Popen[str], int, Dict[str, str], List[str]]:
    env = os.environ.copy()
    env["AGENT_LENS_HOME"] = str(paths["e2e_home"])
    env["AGENT_LENS_RUNNER_CMD"] = str(paths["mock_runner"])
    env["E2E_GEMINI_DIR"] = str(paths["gemini_dir"])
    env["PYTHONUNBUFFERED"] = "1"
    existing_pypath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{existing_pypath}" if existing_pypath else str(repo_root)

    cmd = [
        sys.executable,
        "-m",
        "lens_data.server",
        "--host",
        "127.0.0.1",
        "--port",
        "0",
        "--repo",
        str(paths["target_repo"]),
        "--agent-lens-home",
        str(paths["e2e_home"]),
        "--home",
        str(paths["e2e_user_home"]),
        "--code-root",
        str(paths["code_root"]),
        "--store-dir",
        str(paths["store_dir"]),
        "--backup-root",
        str(paths["backup_root"]),
        "--agents-dir",
        str(paths["agents_dir"]),
        "--gemini-dir",
        str(paths["gemini_dir"]),
    ]

    proc = subprocess.Popen(
        cmd,
        cwd=str(repo_root),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        start_new_session=True,
    )

    lines_q: "queue.Queue[str]" = queue.Queue()
    server_logs: List[str] = []

    def _reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            server_logs.append(line.rstrip("\n"))
            lines_q.put(line)

    threading.Thread(target=_reader, daemon=True).start()

    port_re = re.compile(r"(?:127\.0\.0\.1|localhost):(\d+)")
    bound_port: Optional[int] = None
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        try:
            line = lines_q.get(timeout=0.2)
        except queue.Empty:
            continue
        match = port_re.search(line)
        if match and int(match.group(1)) > 0:
            bound_port = int(match.group(1))
            break

    if bound_port is None:
        _stop_server(proc)
        raise RuntimeError("Failed to bind live E2E server port.\n" + "\n".join(server_logs[-40:]))

    ready_url = f"http://127.0.0.1:{bound_port}/api/bounties"
    ready = False
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(ready_url, timeout=2.0) as resp:
                if resp.status == 200:
                    ready = True
                    break
        except (urllib.error.URLError, OSError):
            time.sleep(0.15)

    if not ready:
        _stop_server(proc)
        raise RuntimeError(
            f"Live E2E server on port {bound_port} never became ready.\n" + "\n".join(server_logs[-40:])
        )

    return proc, bound_port, env, server_logs


def _api_call(
    base_url: str,
    method: str,
    path: str,
    body: Optional[Dict[str, Any]] = None,
) -> Tuple[int, Dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else (b"{}" if method == "POST" else None)
    headers = {"Origin": base_url}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"raw": raw}
        return exc.code, parsed


def _is_localhost_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    return parsed.hostname in ("127.0.0.1", "localhost")


def _create_bounty_via_modal(
    page: Any,
    *,
    mode: str,
    objective: str,
    invariants: str,
    max_strikes: int,
    bounty_id: str,
) -> None:
    page.locator('[data-action="new-bounty"]').click(timeout=10000)
    modal = page.locator('[data-slot="new-bounty-modal"]')
    modal.wait_for(state="visible", timeout=10000)

    modal.locator('[data-launch-mode="background"]').click(timeout=5000)
    modal.locator(f'[data-mode-option="{mode}"]').click(timeout=5000)
    modal.locator('[data-field="objective"]').fill(objective, timeout=5000)
    modal.locator('[data-field="invariants"]').fill(invariants, timeout=5000)
    modal.locator('[data-field="max-strikes"]').fill(str(max_strikes), timeout=5000)

    bounty_id_input = modal.locator('[data-field="bounty-id"]')
    if not bounty_id_input.is_visible():
        modal.locator('[data-action="toggle-advanced"]').click(timeout=5000)
        bounty_id_input.wait_for(state="visible", timeout=5000)
    bounty_id_input.fill(bounty_id, timeout=5000)

    with page.expect_response(
        lambda resp: "/api/bounties" in resp.url and resp.request.method == "POST",
        timeout=15000,
    ) as resp_info:
        modal.locator('[data-action="submit-bounty"]').click(timeout=5000)
    resp = resp_info.value
    assert resp.status in (200, 201, 202), f"POST /api/bounties for {bounty_id} returned HTTP {resp.status}"
    modal.wait_for(state="detached", timeout=10000)


def _wait_card_status(page: Any, bounty_id: str, expected_status: str, timeout_ms: int = 40000) -> Any:
    selector = f'[data-slot="bounty-card"][data-bounty-id="{bounty_id}"][data-status="{expected_status}"]'
    card = page.locator(selector).first
    card.wait_for(state="visible", timeout=timeout_ms)
    return card


def run_oracle4_e2e(repo_root: Path, work_dir: Optional[Path] = None, skip_build: bool = False) -> int:
    if not skip_build and _needs_build(repo_root, force_build=False):
        print(f"[oracle4] Building frontend in {repo_root / 'web'} ...", flush=True)
        _build_frontend(repo_root)

    managed_tmp: Optional[tempfile.TemporaryDirectory[str]] = None
    if work_dir is None:
        managed_tmp = tempfile.TemporaryDirectory(prefix="agent-lens-oracle4-e2e-")
        active_work_dir = Path(managed_tmp.name)
    else:
        active_work_dir = work_dir

    try:
        paths = _seed_environment(repo_root, active_work_dir)
        target_repo = paths["target_repo"]
        e2e_home = paths["e2e_home"]
        backup_root = paths["backup_root"]
        gemini_dir = paths["gemini_dir"]
        stale_link = paths["stale_link"]
        repo_hash = hashlib.sha256(os.path.realpath(str(target_repo)).encode("utf-8")).hexdigest()[:12]

        proc, port, env, server_logs = _start_live_server(repo_root, paths)
        base_url = f"http://127.0.0.1:{port}"
        browser_errors: List[str] = []

        def assert_clean(step: str) -> None:
            if browser_errors:
                joined = "\n  - ".join(browser_errors)
                raise AssertionError(f"[{step}] Browser error guard triggered:\n  - {joined}")

        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                context = browser.new_context(viewport={"width": 1440, "height": 900})
                # Stub external Google Fonts ONLY; all localhost traffic must hit the real live server
                context.route(
                    GOOGLE_FONTS_RE,
                    lambda route: route.fulfill(status=200, content_type="text/css", body=""),
                )
                page = context.new_page()

                page.on("pageerror", lambda exc: browser_errors.append(f"pageerror: {exc}"))
                page.on(
                    "console",
                    lambda msg: browser_errors.append(f"console.error: {msg.text}")
                    if msg.type == "error"
                    else None,
                )
                page.on(
                    "requestfailed",
                    lambda req: browser_errors.append(f"requestfailed: {req.method} {req.url} ({req.failure})")
                    if _is_localhost_url(req.url)
                    else None,
                )
                page.on(
                    "response",
                    lambda resp: browser_errors.append(f"HTTP {resp.status} {resp.request.method} {resp.url}")
                    if _is_localhost_url(resp.url) and resp.status >= 400
                    else None,
                )

                try:
                    # ================================================================
                    # JOURNEY 1: Explore (`exp-1`) -> Triage -> Drawer -> /sessions -> Purge
                    # ================================================================
                    with page.expect_response(lambda r: "/api/bounties" in r.url, timeout=15000):
                        page.goto(f"{base_url}/", wait_until="domcontentloaded", timeout=15000)
                    page.locator('[data-slot="topbar"]').wait_for(state="visible", timeout=10000)
                    page.locator('[data-slot="bounty-hall"]').wait_for(state="visible", timeout=10000)

                    rev_init = page.locator('[data-metric="revert-rate"] .bh-metric-value').inner_text().strip()
                    lat_init = page.locator('[data-metric="decision-latency"] .bh-metric-value').inner_text().strip()
                    prg_init = page.locator('[data-metric="purge-ratio"] .bh-metric-value').inner_text().strip()
                    assert rev_init == "0.0%", f"Expected initial revert-rate '0.0%', got {rev_init!r}"
                    assert lat_init in ("--", "0.0s"), f"Expected initial decision-latency '--' or '0.0s', got {lat_init!r}"
                    assert prg_init == "0.0%", f"Expected initial purge-ratio '0.0%', got {prg_init!r}"
                    assert_clean("J1:initial-load")

                    _create_bounty_via_modal(
                        page,
                        mode="explore",
                        objective="Explore prototype spike",
                        invariants="Explore must never merge",
                        max_strikes=1,
                        bounty_id="exp-1",
                    )
                    exp_card = _wait_card_status(page, "exp-1", "AWAITING_TRIAGE", timeout_ms=30000)
                    exp_merge_btn = exp_card.locator('button[data-action="merge"]')
                    assert exp_merge_btn.is_disabled(), "Expected merge button disabled on explore bounty exp-1"
                    assert_clean("J1:exp-1-triage")

                    # Out-of-band negative 403 check on merging explore bounty
                    st_merge_exp, res_merge_exp = _api_call(base_url, "POST", "/api/bounties/exp-1/merge", {})
                    assert st_merge_exp == 403, f"Expected HTTP 403 merging explore exp-1, got {st_merge_exp}: {res_merge_exp}"

                    # Open Bounty drawer, inspect diff & logs, then jump to /sessions
                    with page.expect_response(lambda r: "/api/bounties/exp-1/inspect" in r.url, timeout=15000):
                        exp_card.locator(".bh-card-headline").click(timeout=5000)
                    drawer = page.locator('[data-slot="bounty-drawer"]')
                    drawer.wait_for(state="visible", timeout=10000)
                    jump_btn = drawer.locator('[data-action="jump-session"]')
                    page.wait_for_function(
                        "() => { const b = document.querySelector('[data-slot=\"bounty-drawer\"] [data-action=\"jump-session\"]'); return Boolean(b) && !b.disabled; }",
                        timeout=10000,
                    )

                    drawer.locator('[data-drawer-tab="diff"]').click(timeout=5000)
                    page.wait_for_function(
                        "() => (document.querySelector('[data-slot=\"bounty-drawer\"]')?.innerText || '').includes('spike_notes.txt')",
                        timeout=10000,
                    )
                    drawer.locator('[data-drawer-tab="logs"]').click(timeout=5000)
                    page.wait_for_function(
                        "() => (document.querySelector('[data-slot=\"bounty-drawer\"]')?.innerText || '').includes('mock_runner')",
                        timeout=10000,
                    )
                    assert_clean("J1:exp-1-drawer")

                    jump_btn.click(timeout=5000)
                    page.wait_for_function(
                        "() => window.location.pathname === '/sessions' && new URLSearchParams(window.location.search).get('bounty') === 'exp-1' && Boolean(new URLSearchParams(window.location.search).get('worktree'))",
                        timeout=10000,
                    )
                    page.locator('[data-slot="worktree-filter"]').wait_for(state="visible", timeout=10000)
                    page.wait_for_function(
                        "() => { const el = document.querySelector('.bh-worktree-filter-count'); return Boolean(el) && !el.textContent.includes('Loading') && el.textContent.trim() === '1 session'; }",
                        timeout=15000,
                    )
                    filtered_opts = page.evaluate(
                        "() => Array.from(document.querySelectorAll('.bh-session-picker option')).map((o) => ({ value: o.value, text: o.textContent || '' }))"
                    )
                    assert len(filtered_opts) == 1, f"Expected 1 filtered session for exp-1, got {filtered_opts}"
                    assert "exp-1" in (filtered_opts[0]["value"] + " " + filtered_opts[0]["text"]).lower(), (
                        f"Filtered session does not reference exp-1: {filtered_opts}"
                    )
                    page.locator(".ws-action-bar").first.wait_for(state="visible", timeout=10000)
                    assert_clean("J1:sessions-worktree-filter")

                    # Clear worktree filter (1 -> 2 sessions)
                    page.locator('[data-action="clear-worktree-filter"]').click(timeout=5000)
                    page.locator('[data-slot="worktree-filter"]').wait_for(state="detached", timeout=10000)
                    page.wait_for_function(
                        "() => document.querySelectorAll('.bh-session-picker option').length >= 2",
                        timeout=10000,
                    )
                    unfiltered_count = int(
                        page.evaluate("() => document.querySelectorAll('.bh-session-picker option').length")
                    )
                    assert unfiltered_count == 2, f"Expected 2 unfiltered sessions (sess-main-001 + bounty-exp-1), got {unfiltered_count}"
                    assert_clean("J1:clear-worktree-filter")

                    # Return to Bounties and Purge exp-1
                    page.locator('[data-nav-tab="bounties"]').click(timeout=5000)
                    page.locator('[data-slot="bounty-hall"]').wait_for(state="visible", timeout=10000)
                    exp_card_back = _wait_card_status(page, "exp-1", "AWAITING_TRIAGE", timeout_ms=10000)
                    time.sleep(0.05)
                    with page.expect_response(lambda r: "/api/bounties/exp-1/purge" in r.url, timeout=15000):
                        exp_card_back.locator('button[data-action="purge"]').click(timeout=5000)
                    _wait_card_status(page, "exp-1", "PURGED", timeout_ms=15000)
                    wt_exp = e2e_home / "worktrees" / repo_hash / "exp-1"
                    assert not wt_exp.exists(), f"Explore worktree still exists after Purge: {wt_exp}"
                    assert_clean("J1:exp-1-purged")
                    print("[oracle4:J1] explore exp-1 -> drawer -> /sessions filter (2->1->2) -> Purge OK", flush=True)

                    # ================================================================
                    # JOURNEY 2: Deliver (`del-1`) Strike 0 fail -> Strike 1 fix -> Merge
                    # ================================================================
                    _create_bounty_via_modal(
                        page,
                        mode="deliver",
                        objective="Fix app.get_status to return fixed",
                        invariants="Do not modify tests/test_app.py",
                        max_strikes=2,
                        bounty_id="del-1",
                    )
                    del_card = _wait_card_status(page, "del-1", "READY_TO_MERGE", timeout_ms=45000)
                    time.sleep(0.05)
                    with page.expect_response(lambda r: "/api/bounties/del-1/merge" in r.url, timeout=30000):
                        del_card.locator('button[data-action="merge"]').click(timeout=5000)
                    _wait_card_status(page, "del-1", "MERGED", timeout_ms=20000)
                    assert '"fixed"' in (target_repo / "app.py").read_text(encoding="utf-8"), (
                        "Target repo app.py not updated to 'fixed' after Merge"
                    )
                    assert_clean("J2:del-1-merged")

                    # Out-of-band duplicate del-1 checks (HTTP 409 + CLI non-zero)
                    st_dup, res_dup = _api_call(
                        base_url,
                        "POST",
                        "/api/bounties",
                        {
                            "id": "del-1",
                            "mode": "deliver",
                            "objective": "Duplicate id must fail with 409",
                            "sync": True,
                        },
                    )
                    assert st_dup == 409, f"Expected HTTP 409 on duplicate del-1, got {st_dup}: {res_dup}"
                    cli_dup = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "lens_data.bounty",
                            "run",
                            "--repo",
                            str(target_repo),
                            "--bounty",
                            str(target_repo / ".bounties" / "del-1.bounty.md"),
                            "--json",
                        ],
                        cwd=str(repo_root),
                        env=env,
                        capture_output=True,
                        text=True,
                    )
                    assert cli_dup.returncode != 0, f"CLI allowed duplicate del-1: {cli_dup.stdout}"
                    print("[oracle4:J2] deliver del-1 -> Strike 0->1 self-heal -> Merge + dup 409/CLI guard OK", flush=True)

                    # ================================================================
                    # JOURNEY 3: GATE_BLOCKED -> IMPOSSIBLE (`imp-impossible-1`)
                    # ================================================================
                    _create_bounty_via_modal(
                        page,
                        mode="deliver",
                        objective="Impossible failing task",
                        invariants="Must block after max_strikes",
                        max_strikes=2,
                        bounty_id="imp-impossible-1",
                    )
                    imp_card = _wait_card_status(page, "imp-impossible-1", "GATE_BLOCKED", timeout_ms=45000)
                    assert imp_card.locator('button[data-action="resume"]').is_visible(), (
                        "Blocked card must expose primary Resume action"
                    )
                    imp_card.locator(".bh-card-headline").click(timeout=5000)
                    drawer = page.locator('[data-slot="bounty-drawer"][data-open="true"]')
                    drawer.wait_for(state="visible", timeout=10000)
                    imp_btn = drawer.locator('button[data-action="impossible"]')
                    imp_btn.wait_for(state="visible", timeout=10000)
                    with page.expect_response(lambda r: "/api/bounties/imp-impossible-1/impossible" in r.url, timeout=15000):
                        imp_btn.click(timeout=5000)
                    page.wait_for_function(
                        "() => { const b = document.querySelector('[data-slot=\"bounty-drawer\"] button[data-action=\"impossible\"]'); return Boolean(b) && b.disabled; }",
                        timeout=10000,
                    )
                    drawer.locator('button[aria-label="Close drawer"]').click(timeout=5000)
                    drawer.wait_for(state="hidden", timeout=5000)
                    impossible_md = target_repo / "IMPOSSIBLE.md"
                    assert impossible_md.is_file(), "IMPOSSIBLE.md was not created"
                    assert "imp-impossible-1" in impossible_md.read_text(encoding="utf-8"), (
                        "IMPOSSIBLE.md missing imp-impossible-1"
                    )
                    assert_clean("J3:imp-impossible-1")
                    print("[oracle4:J3] GATE_BLOCKED -> drawer IMPOSSIBLE.md archive OK", flush=True)

                    # ================================================================
                    # JOURNEY 4: Session -> Run Cockpit (`/sessions`)
                    # ================================================================
                    page.locator('[data-nav-tab="sessions"]').click(timeout=5000)
                    page.wait_for_function("() => window.location.pathname === '/sessions'", timeout=10000)
                    page.locator('[data-slot="spatial-canvas"]').wait_for(state="visible", timeout=10000)

                    ws_target_btn = page.locator('button[data-workspace-id*="target"]').first
                    ws_target_btn.wait_for(state="visible", timeout=10000)
                    ws_target_btn.click(timeout=5000)

                    ws_runs_btn = page.locator('[data-action="ws-open-runs"]').first
                    ws_runs_btn.wait_for(state="visible", timeout=10000)
                    ws_runs_btn.click(timeout=5000)

                    page.locator('[data-slot="session-board"]').wait_for(state="visible", timeout=10000)
                    picker = page.locator(".bh-session-picker").first
                    if picker.input_value() != "sess-main-001":
                        with page.expect_response(lambda r: "/api/sessions/sess-main-001" in r.url, timeout=15000):
                            picker.select_option("sess-main-001")
                    page.locator('[data-slot="run-cardiogram"]').wait_for(state="visible", timeout=10000)
                    assert_clean("J4:session-board-loaded")

                    # Cardiogram spike -> micro-inspector shows failed unittest command -> close
                    spike_pill = page.locator('[data-slot="run-cardiogram"] .tp-spike-pill').first
                    spike_pill.wait_for(state="visible", timeout=10000)
                    spike_pill.click(timeout=5000)
                    micro = page.locator('[data-slot="micro-inspector"]')
                    micro.wait_for(state="visible", timeout=10000)
                    micro_text = micro.inner_text().lower()
                    assert any(tok in micro_text for tok in ("unittest", "assertionerror", "exit", "python3")), (
                        f"Micro-inspector did not display failed unittest command: {micro_text!r}"
                    )
                    page.keyboard.press("Escape")
                    micro.wait_for(state="detached", timeout=5000)
                    assert_clean("J4:spike-inspector")

                    # Turn pill 1 -> step next turn -> clear turn filter
                    turn1_btn = page.locator('button[data-turn-index="1"]').first
                    turn1_btn.wait_for(state="visible", timeout=10000)
                    turn1_btn.click(timeout=5000)
                    step_next_btn = page.locator('[data-action="step-next-turn"]').first
                    step_next_btn.wait_for(state="visible", timeout=5000)
                    step_next_btn.click(timeout=5000)
                    clear_turn_btn = page.locator('[data-action="clear-turn-filter"]').first
                    if clear_turn_btn.count() > 0 and clear_turn_btn.is_visible():
                        clear_turn_btn.click(timeout=5000)
                    assert_clean("J4:turn-stepper")

                    # Awakened skill node -> InspectorDrawer loads live /api/preview -> close
                    awakened_node = page.locator(".obsidian-node.is-awakened", has_text="code-review").first
                    if awakened_node.count() == 0:
                        awakened_node = page.locator(".obsidian-node.is-awakened").first
                    awakened_node.wait_for(state="visible", timeout=10000)
                    with page.expect_response(lambda r: "/api/preview" in r.url, timeout=15000) as insp_prev_info:
                        awakened_node.click(timeout=5000)
                    insp_prev_resp = insp_prev_info.value
                    assert insp_prev_resp.status == 200, f"Inspector /api/preview returned HTTP {insp_prev_resp.status}"
                    insp_prev_json = insp_prev_resp.json()
                    insp_content = str(insp_prev_json.get("content") or "").strip()
                    assert insp_prev_json.get("ok") is True and len(insp_content) > 0, (
                        f"Inspector /api/preview returned empty payload: {insp_prev_json}"
                    )
                    insp_drawer = page.locator('[data-slot="inspector-drawer"]')
                    insp_drawer.wait_for(state="visible", timeout=10000)
                    expected_snippet = next((ln.strip() for ln in insp_content.splitlines() if ln.strip()), "")
                    page.wait_for_function(
                        "(needle) => (document.querySelector('[data-slot=\"inspector-drawer\"]')?.innerText || '').includes(needle)",
                        arg=expected_snippet,
                        timeout=10000,
                    )
                    page.keyboard.press("Escape")
                    insp_drawer.wait_for(state="detached", timeout=5000)
                    assert_clean("J4:awakened-inspector-preview")

                    # Deliverable wafer -> ReviewSlideSheet loads live /api/preview -> close
                    wafer_btn = page.locator('[data-slot="deliverables-bay"] .tp-wafer').first
                    wafer_btn.wait_for(state="visible", timeout=10000)
                    with page.expect_response(lambda r: "/api/preview" in r.url, timeout=15000):
                        wafer_btn.click(timeout=5000)
                    preview_sheet = page.locator('[data-slot="file-preview-sheet"]')
                    preview_sheet.wait_for(state="visible", timeout=10000)
                    page.wait_for_function(
                        "() => (document.querySelector('[data-slot=\"file-preview-sheet\"]')?.innerText || '').includes('get_status')",
                        timeout=10000,
                    )
                    page.keyboard.press("Escape")
                    preview_sheet.wait_for(state="detached", timeout=5000)
                    assert_clean("J4:deliverable-preview")

                    # Equipment chip -> micro-open-manage -> lands on /manage
                    equip_chip = page.locator('[data-slot="equipment-bay"] .tp-chip').first
                    equip_chip.wait_for(state="visible", timeout=10000)
                    equip_chip.click(timeout=5000)
                    micro.wait_for(state="visible", timeout=10000)
                    micro.locator('[data-action="micro-open-manage"]').click(timeout=5000)
                    page.wait_for_function("() => window.location.pathname === '/manage'", timeout=10000)
                    page.locator('[data-slot="manage-view"]').wait_for(state="visible", timeout=10000)
                    assert_clean("J4:equipment-to-manage")
                    print("[oracle4:J4] /sessions -> Run cockpit (spike, turns, awakened preview, wafer preview, equipment->manage) OK", flush=True)

                    # ================================================================
                    # JOURNEY 5: Manage Workbench (`/manage`)
                    # ================================================================
                    page.locator('[data-manage-tab="skills"]').click(timeout=5000)
                    skill_item = page.locator('[data-skill-slug="code-review"]').first
                    skill_item.wait_for(state="visible", timeout=10000)
                    skill_item.click(timeout=5000)

                    with page.expect_response(lambda r: "/api/preview" in r.url, timeout=15000):
                        page.locator('[data-skill-subtab="source"]').click(timeout=5000)
                    page.wait_for_function(
                        "() => (document.querySelector('[data-slot=\"manage-view\"]')?.innerText || '').includes('Code Review Skill')",
                        timeout=10000,
                    )
                    with page.expect_response(lambda r: "/api/skills/check-update" in r.url, timeout=15000):
                        page.locator('[data-action="check-all-updates"]').click(timeout=5000)
                    assert_clean("J5:skills-source-and-update-check")

                    # Rules tab -> select Global GEMINI.md (outside TARGET_REPO!) -> edit & save -> verify backup
                    page.locator('[data-manage-tab="rules"]').click(timeout=5000)
                    global_rule_item = page.locator('[data-rule-id]', has_text="GEMINI.md").first
                    global_rule_item.wait_for(state="visible", timeout=10000)
                    global_rule_item.click(timeout=5000)

                    page.locator('[data-action="edit-rule"]').click(timeout=5000)
                    editor = page.locator("#manage-rule-editor")
                    editor.wait_for(state="visible", timeout=5000)
                    updated_rule_text = (
                        "# Global Antigravity Rules\n\n"
                        "Always verify unit tests before merging changes.\n"
                        "- Verified via Oracle 4 live browser E2E.\n"
                    )
                    editor.fill(updated_rule_text, timeout=5000)
                    with page.expect_response(lambda r: "/api/manage/inventory" in r.url, timeout=15000):
                        with page.expect_response(lambda r: "/api/rules/save" in r.url, timeout=15000):
                            page.locator('[data-action="save-rule"]').click(timeout=5000)
                    editor.wait_for(state="detached", timeout=10000)

                    saved_gemini_text = (gemini_dir / "GEMINI.md").read_text(encoding="utf-8")
                    assert "Oracle 4 live browser E2E" in saved_gemini_text, (
                        f"Global GEMINI.md did not persist edited rule: {saved_gemini_text!r}"
                    )
                    backup_files = [p for p in backup_root.rglob("*") if p.is_file()]
                    assert len(backup_files) >= 1, f"Expected timestamped backup under {backup_root}, found none"
                    assert_clean("J5:rules-edit-save-backup")

                    # Health tab -> fix dangling symlink -> verify removed & 0 Config Drift
                    page.locator('[data-manage-tab="health"]').click(timeout=5000)
                    fix_btn = page.locator('[data-action="fix-finding"]').first
                    fix_btn.wait_for(state="visible", timeout=10000)
                    fix_btn.click(timeout=5000)
                    confirm_fix_btn = page.locator(".manage-fix-confirm-btn").first
                    confirm_fix_btn.wait_for(state="visible", timeout=5000)
                    with page.expect_response(lambda r: "/api/health/fix" in r.url, timeout=15000):
                        confirm_fix_btn.click(timeout=5000)
                    page.wait_for_function(
                        "() => (document.querySelector('[data-slot=\"manage-view\"]')?.innerText || '').includes('0 Config Drift')",
                        timeout=15000,
                    )
                    assert not stale_link.is_symlink() and not stale_link.exists(), (
                        f"Dangling symlink was not removed by health fix: {stale_link}"
                    )
                    assert_clean("J5:health-fix-zero-drift")
                    print("[oracle4:J5] /manage -> Skills preview/update-check + Global GEMINI.md edit/backup + Health fix (0 Config Drift) OK", flush=True)

                    # ================================================================
                    # JOURNEY 6: Revert `del-1` -> 100.0% Revert Rate Entry Lock
                    # ================================================================
                    page.locator('[data-nav-tab="bounties"]').click(timeout=5000)
                    page.locator('[data-slot="bounty-hall"]').wait_for(state="visible", timeout=10000)
                    del_merged_card = _wait_card_status(page, "del-1", "MERGED", timeout_ms=10000)
                    with page.expect_response(lambda r: "/api/bounties/del-1/revert" in r.url, timeout=30000):
                        del_merged_card.locator('button[data-action="revert"]').click(timeout=5000)
                    _wait_card_status(page, "del-1", "REVERTED", timeout_ms=20000)

                    assert '"initial"' in (target_repo / "app.py").read_text(encoding="utf-8"), (
                        "Target repo app.py was not restored to 'initial' after Revert"
                    )
                    page.wait_for_function(
                        "() => (document.querySelector('[data-metric=\"revert-rate\"] .bh-metric-value')?.textContent || '').trim() === '100.0%'",
                        timeout=10000,
                    )
                    page.locator(".bh-lock-indicator").wait_for(state="visible", timeout=10000)
                    page.locator(".bh-lock-banner").wait_for(state="visible", timeout=10000)
                    assert page.locator('[data-action="new-bounty"]').is_disabled(), (
                        "Expected [data-action='new-bounty'] disabled when Revert Rate == 100.0%"
                    )
                    assert_clean("J6:revert-entry-lock")
                    print("[oracle4:J6] Revert del-1 -> app.py restored + 100.0% Revert Rate Entry Lock UI OK", flush=True)
                finally:
                    context.close()
                    browser.close()

            # ====================================================================
            # OUT-OF-BAND NEGATIVE LOCK, CLI GUARD & EXACT SQLITE LEDGER VERIFICATION
            # ====================================================================
            st_list, list_payload = _api_call(base_url, "GET", "/api/bounties")
            assert st_list == 200, f"GET /api/bounties failed: {st_list} {list_payload}"
            metrics = list_payload["metrics"]
            assert abs(float(metrics["revertRate"]) - 1.0) < 1e-6, f"Expected revertRate=1.0, got {metrics}"
            assert abs(float(metrics["purgeRatio"]) - 0.5) < 1e-6, f"Expected purgeRatio=0.5, got {metrics}"
            assert metrics["entryLocked"] is True, f"Expected entryLocked=True, got {metrics}"

            del_item = next((b for b in list_payload.get("bounties", []) if b.get("id") == "del-1"), None)
            assert del_item is not None, f"Missing del-1 in /api/bounties: {list_payload}"
            merge_sha = str(del_item.get("mergeCommitSha") or "")
            assert re.fullmatch(r"[0-9a-f]{40}", merge_sha), f"Invalid mergeCommitSha on del-1: {merge_sha!r}"

            head_msg = subprocess.check_output(
                ["git", "-C", str(target_repo), "log", "-1", "--pretty=%B"], text=True
            )
            assert "Revert" in head_msg or merge_sha[:7] in head_msg, f"Unexpected revert commit message: {head_msg}"

            # HTTP 423 lock
            st_lock, res_lock = _api_call(
                base_url,
                "POST",
                "/api/bounties",
                {"id": "locked-1", "mode": "deliver", "objective": "Must be rejected while revert rate > 10%"},
            )
            assert st_lock == 423, f"Expected HTTP 423 revert_rate_locked, got {st_lock}: {res_lock}"

            # CLI revert_rate_locked guard
            cli_locked_file = target_repo / ".bounties" / "cli-locked-1.bounty.md"
            cli_locked_file.parent.mkdir(parents=True, exist_ok=True)
            cli_locked_file.write_text(
                "---\nid: cli-locked-1\nmode: deliver\nmax_strikes: 1\n---\n\n# Objective\nMust fail while revert rate > 10%\n",
                encoding="utf-8",
            )
            try:
                cli_lock = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "lens_data.bounty",
                        "run",
                        "--repo",
                        str(target_repo),
                        "--bounty",
                        str(cli_locked_file),
                        "--json",
                    ],
                    cwd=str(repo_root),
                    env=env,
                    capture_output=True,
                    text=True,
                )
                assert cli_lock.returncode != 0, f"CLI bypassed entryLocked: {cli_lock.stdout}"
                combined_lock = f"{cli_lock.stdout}\n{cli_lock.stderr}"
                assert "revert_rate_locked" in combined_lock, (
                    f"Expected revert_rate_locked from CLI, got: {combined_lock}"
                )
            finally:
                if cli_locked_file.exists():
                    cli_locked_file.unlink()

            # Duplicate ID against REVERTED del-1 (HTTP 409/423 + CLI non-zero)
            st_dup_rev, res_dup_rev = _api_call(
                base_url,
                "POST",
                "/api/bounties",
                {"id": "del-1", "mode": "deliver", "objective": "Must not overwrite REVERTED del-1"},
            )
            assert st_dup_rev in (409, 423), f"Expected HTTP 409/423 on duplicate REVERTED del-1, got {st_dup_rev}: {res_dup_rev}"

            cli_dup_rev = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "lens_data.bounty",
                    "run",
                    "--repo",
                    str(target_repo),
                    "--bounty",
                    str(target_repo / ".bounties" / "del-1.bounty.md"),
                    "--json",
                ],
                cwd=str(repo_root),
                env=env,
                capture_output=True,
                text=True,
            )
            assert cli_dup_rev.returncode != 0, f"CLI allowed re-running REVERTED del-1: {cli_dup_rev.stdout}"

            # External SQLite ledger.db & zero DB inside TARGET_REPO
            assert not (target_repo / "ledger.db").exists(), "ledger.db must NOT exist inside target repo"
            ledger_db = e2e_home / "ledger.db"
            assert ledger_db.is_file(), f"Missing external ledger.db at {ledger_db}"

            conn = sqlite3.connect(str(ledger_db))
            try:
                rows = {
                    r[0]: {
                        "mode": r[1],
                        "status": r[2],
                        "strikes": r[3],
                        "merge_commit_sha": r[4],
                        "impossible_archived": r[5],
                        "ready_at": r[6],
                        "decided_at": r[7],
                    }
                    for r in conn.execute(
                        "SELECT id, mode, status, strikes, merge_commit_sha, impossible_archived, ready_at, decided_at FROM bounties"
                    ).fetchall()
                }
                assert "cli-locked-1" not in rows, f"Locked CLI bounty should not exist in ledger.db: {rows.keys()}"
                assert rows["exp-1"]["status"] == "PURGED", rows["exp-1"]
                assert rows["del-1"]["status"] == "REVERTED", rows["del-1"]
                assert rows["del-1"]["merge_commit_sha"] == merge_sha, rows["del-1"]
                assert rows["imp-impossible-1"]["status"] == "GATE_BLOCKED", rows["imp-impossible-1"]
                assert int(rows["imp-impossible-1"]["impossible_archived"]) == 1, rows["imp-impossible-1"]

                decided_rows = conn.execute(
                    """
                    SELECT id, ready_at, decided_at
                    FROM bounties
                    WHERE status IN ('MERGED', 'PURGED', 'REVERTED')
                      AND ready_at IS NOT NULL
                      AND decided_at IS NOT NULL
                    """
                ).fetchall()
                assert len(decided_rows) == 2, f"Expected 2 decided bounties (exp-1, del-1), got {decided_rows}"

                def _parse_iso(ts: str) -> float:
                    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()

                latencies = [max(0.0, _parse_iso(dec_ts) - _parse_iso(rdy_ts)) for (_bid, rdy_ts, dec_ts) in decided_rows]
                expected_latency = sum(latencies) / len(latencies)
                sql_avg_row = conn.execute(
                    """
                    SELECT AVG(MAX(0.0, (julianday(decided_at) - julianday(ready_at)) * 86400.0))
                    FROM bounties
                    WHERE status IN ('MERGED', 'PURGED', 'REVERTED')
                      AND ready_at IS NOT NULL
                      AND decided_at IS NOT NULL
                    """
                ).fetchone()
                assert sql_avg_row is not None and sql_avg_row[0] is not None, "SQLite AVG latency returned NULL"
                sql_expected_latency = float(sql_avg_row[0])
                reported_latency = float(metrics["decisionLatencySec"])
                assert abs(reported_latency - expected_latency) < 0.05, (
                    f"decisionLatencySec mismatch: reported={reported_latency} vs expected={expected_latency:.4f}"
                )
                assert abs(reported_latency - sql_expected_latency) < 0.05, (
                    f"decisionLatencySec SQLite mismatch: reported={reported_latency} vs sql={sql_expected_latency:.4f}"
                )

                del_runs = conn.execute(
                    "SELECT strike, exit_code FROM gate_runs WHERE bounty_id = 'del-1' ORDER BY run_id ASC"
                ).fetchall()
                assert len(del_runs) >= 2, f"Expected >= 2 gate_runs for del-1, got {del_runs}"
                assert del_runs[0][1] != 0 and del_runs[-1][1] == 0, (
                    f"Expected Strike 0 fail & Strike 1 pass in gate_runs: {del_runs}"
                )
            finally:
                conn.close()

            print(
                f"[oracle4:SQLite] Exact metrics (revertRate={metrics['revertRate']}, "
                f"purgeRatio={metrics['purgeRatio']}, latency={reported_latency:.3f}s vs {expected_latency:.3f}s) "
                f"+ HTTP 423/CLI lock + gate_runs Strike 0->1 verified OK",
                flush=True,
            )
            return 0
        except Exception:
            if server_logs:
                print("\n[oracle4] --- Live server log tail ---", file=sys.stderr)
                for line in server_logs[-60:]:
                    print(f"  {line}", file=sys.stderr)
            raise
        finally:
            _stop_server(proc)
    finally:
        if managed_tmp is not None:
            managed_tmp.cleanup()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Oracle 4 Live Browser E2E Verification")
    parser.add_argument(
        "--repo",
        default=str(Path(__file__).resolve().parent.parent),
        help="Path to agent-lens repository root",
    )
    parser.add_argument(
        "--work-dir",
        default=None,
        help="Optional working directory for isolated seeded repo/home (cleaned by caller)",
    )
    parser.add_argument(
        "--skip-build",
        action="store_true",
        help="Skip frontend rebuild check",
    )
    args = parser.parse_args(argv)
    work_path = Path(args.work_dir).resolve() if args.work_dir else None
    return run_oracle4_e2e(Path(args.repo).resolve(), work_dir=work_path, skip_build=args.skip_build)


if __name__ == "__main__":
    raise SystemExit(main())
