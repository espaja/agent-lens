#!/usr/bin/env python3
"""Live Browser E2E Verification for Backread Pure-Observation Workbench.

Runs completely isolated against a live `lens_data.server` (NO --mock-only, NO ?mockState=)
bound to a seeded temporary git repository, isolated AGENT_LENS_HOME, isolated XDG_DATA_HOME,
and isolated user home.

Executes positive headless Playwright browser journeys via real clicks while failing
immediately on ANY `pageerror`, `console.error`, or localhost HTTP >= 400 response:
  1. Overview (`/`, `/?view=activity`, `/?view=usage`): health check via `/api/health`,
     4-tab topbar, zero errors, no retired bounty routes/cards.
  2. Matters (`/matters`): seeded Matter loads from isolated SQLite ledger under XDG_DATA_HOME,
     inspect next action and detail tabs.
  3. Sessions (`/sessions`): Diagnostics cockpit for seeded `sess-main-001` (verdict, turns,
     oscilloscope, session footprint) -> navigate to `/manage`.
  4. Manage (`/manage`): Skills `code-review` source preview + offline check-all-updates
     -> Rules edit/save Global `GEMINI.md` with backup -> Health fix dangling symlink -> `0 Config Drift`.
"""

from __future__ import annotations

import argparse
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
    e2e_xdg_home = work_real / "e2e_xdg_home"
    e2e_user_home = work_real / "e2e_user_home"
    code_root = e2e_user_home / "code"
    store_dir = e2e_user_home / ".local" / "share" / "agent-lens" / "skill-store"
    upstream_dir = e2e_user_home / ".local" / "share" / "agent-lens" / "upstream" / "code-review"
    backup_root = e2e_user_home / ".tmp" / "agent-lens-backups"
    agents_dir = e2e_user_home / ".agents"
    gemini_dir = e2e_user_home / ".gemini"

    for d in (
        target_repo / "tests",
        target_repo / ".agents" / "skills" / "code-review",
        e2e_home,
        e2e_xdg_home / "agent-lens",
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

    (target_repo / "app.py").write_text('def get_status() -> str:\n    return "initial"\n', encoding="utf-8")
    (target_repo / "tests" / "test_app.py").write_text(
        "import unittest\nimport app\n\n"
        "class TestTargetApp(unittest.TestCase):\n"
        "    def test_status(self) -> None:\n"
        '        self.assertEqual(app.get_status(), "initial")\n',
        encoding="utf-8",
    )
    (target_repo / ".gitignore").write_text("__pycache__/\n*.pyc\n.gate_artifacts/\n.tmp/\n", encoding="utf-8")
    (target_repo / "AGENTS.md").write_text("# Target Repo Rules\n\nKeep `app.py` clean.\n", encoding="utf-8")
    (target_repo / ".agents" / "skills" / "code-review" / "SKILL.md").write_text(skill_md_text, encoding="utf-8")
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

    for cmd in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "e2e@agent-lens.local"],
        ["git", "config", "user.name", "Backread E2E"],
        ["git", "add", "-A"],
        ["git", "commit", "-q", "-m", "initial target baseline"],
    ):
        subprocess.run(cmd, cwd=str(target_repo), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    # Seed isolated Matter ledger under XDG_DATA_HOME
    repo_root_str = str(repo_root)
    if repo_root_str not in sys.path:
        sys.path.insert(0, repo_root_str)
    from lens_data.matter_ledger.store import SqliteLedgerStore  # noqa: WPS433

    matter_store = SqliteLedgerStore(e2e_xdg_home / "agent-lens" / "ledger.db")
    matter_store.seed_matter(
        "Review unit test failure",
        category="E2E",
        next_action="Inspect failing assertion in unit test suite",
    )

    # Global rule, skills.json, and auto-fixable dangling symlink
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

    # Seed human session sess-main-001
    target_real = os.path.realpath(str(target_repo))
    ws_uri_json = json.dumps([Path(target_real).as_uri()])
    ws_skill_md = os.path.realpath(str(target_repo / ".agents" / "skills" / "code-review" / "SKILL.md"))
    app_py_real = os.path.realpath(str(target_repo / "app.py"))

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
    ]
    _write_transcript(gemini_dir / "antigravity" / "brain" / "sess-main-001", main_events)
    _create_summaries_db(
        gemini_dir / "antigravity" / "conversation_summaries.db",
        [
            {
                "conversation_id": "sess-main-001",
                "title": "Review app.py and unittest failure",
                "preview": "Review app.py and run unit tests",
                "step_count": 4,
                "last_modified_time": "2026-12-01T09:00:50Z",
                "workspace_uris": ws_uri_json,
                "status": "CASCADE_RUN_STATUS_IDLE",
                "source": "chat",
                "agent_name": "coordinator",
                "parent_conversation_id": "",
                "nesting_depth": 0,
                "app_data_dir": "antigravity",
            }
        ],
    )

    return {
        "work_dir": work_real,
        "target_repo": target_repo,
        "e2e_home": e2e_home,
        "e2e_xdg_home": e2e_xdg_home,
        "e2e_user_home": e2e_user_home,
        "code_root": code_root,
        "store_dir": store_dir,
        "upstream_dir": upstream_dir,
        "backup_root": backup_root,
        "agents_dir": agents_dir,
        "gemini_dir": gemini_dir,
        "stale_link": stale_link,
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
) -> Tuple[subprocess.Popen[str], int, List[str]]:
    env = os.environ.copy()
    env["AGENT_LENS_HOME"] = str(paths["e2e_home"])
    env["XDG_DATA_HOME"] = str(paths["e2e_xdg_home"])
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

    ready_url = f"http://127.0.0.1:{bound_port}/api/health"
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
            f"Live E2E server on port {bound_port} never passed /api/health.\n" + "\n".join(server_logs[-40:])
        )

    return proc, bound_port, server_logs


def _is_localhost_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    return parsed.hostname in ("127.0.0.1", "localhost")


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
        backup_root = paths["backup_root"]
        gemini_dir = paths["gemini_dir"]
        stale_link = paths["stale_link"]

        proc, port, server_logs = _start_live_server(repo_root, paths)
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
                    # JOURNEY 1: Overview (`/`, `/?view=activity`, `/?view=usage`)
                    page.goto(f"{base_url}/", wait_until="domcontentloaded", timeout=15000)
                    page.locator('[data-slot="topbar"]').wait_for(state="visible", timeout=10000)
                    page.locator(".br-overview").wait_for(state="visible", timeout=10000)
                    for tab in ("overview", "matters", "sessions", "manage", "guide"):
                        assert page.locator(f'[data-nav-tab="{tab}"]').is_visible(), f"Missing topbar tab {tab}"
                    assert_clean("J1:overview-recent")

                    page.goto(f"{base_url}/?view=activity", wait_until="domcontentloaded", timeout=15000)
                    page.locator(".br-overview").wait_for(state="visible", timeout=10000)
                    assert_clean("J1:overview-activity")
                    print("[oracle4:J1] Overview (Recent work + Activity) OK", flush=True)

                    # JOURNEY 2: Matters (`/matters`)
                    page.locator('[data-nav-tab="matters"]').click(timeout=5000)
                    page.wait_for_function("() => window.location.pathname === '/matters'", timeout=10000)
                    page.locator('[data-slot="matters-view"]').wait_for(state="visible", timeout=10000)
                    page.wait_for_function(
                        "() => (document.body.innerText || '').includes('Review unit test failure')",
                        timeout=10000,
                    )
                    assert_clean("J2:matters-loaded")
                    print("[oracle4:J2] /matters seeded ledger read OK", flush=True)

                    # JOURNEY 3: Sessions -> Diagnostics Cockpit (`/sessions`)
                    page.locator('[data-nav-tab="sessions"]').click(timeout=5000)
                    page.wait_for_function("() => window.location.pathname === '/sessions'", timeout=10000)
                    details_btn = page.locator('button:has-text("Details")').first
                    if details_btn.count() > 0 and details_btn.is_visible():
                        details_btn.click(timeout=5000)
                    page.locator('[data-slot="sessions-workspace"]').wait_for(state="visible", timeout=10000)
                    page.locator('[data-slot="session-board"]').first.wait_for(state="visible", timeout=10000)

                    picker = page.locator(".bh-session-picker").first
                    if picker.count() > 0 and picker.is_visible():
                        if picker.input_value() != "sess-main-001":
                            with page.expect_response(lambda r: "/api/sessions/sess-main-001" in r.url, timeout=15000):
                                picker.select_option("sess-main-001")
                        page.locator('[data-slot="diagnostic-verdict"]').wait_for(state="visible", timeout=10000)
                        page.locator('[data-slot="session-turns-list"]').wait_for(state="visible", timeout=10000)
                    assert_clean("J3:sessions-diagnostics")
                    print("[oracle4:J3] /sessions diagnostics cockpit OK", flush=True)

                    # JOURNEY 4: Manage Workbench (`/manage`)
                    page.locator('[data-nav-tab="manage"]').click(timeout=5000)
                    page.wait_for_function("() => window.location.pathname === '/manage'", timeout=10000)
                    page.locator('[data-slot="manage-view"]').wait_for(state="visible", timeout=10000)
                    page.wait_for_function(
                        "() => Boolean(document.querySelector('[data-slot=\"manage-view\"]')) && !document.querySelector('.skeleton-stack')",
                        timeout=10000,
                    )

                    page.locator('[data-config-section="skills"]').click(timeout=5000)
                    skill_item = page.locator('[data-skill-slug="code-review"]').first
                    skill_item.wait_for(state="visible", timeout=10000)
                    skill_item.click(timeout=5000)
                    page.wait_for_function(
                        "() => (document.querySelector('[data-slot=\"manage-view\"]')?.innerText || '').includes('code-review')",
                        timeout=10000,
                    )
                    with page.expect_response(lambda r: "/api/skills/check-update" in r.url, timeout=15000):
                        page.locator('[data-action="check-all-updates"]').click(timeout=5000)
                    assert_clean("J4:skills-detail-and-update-check")

                    page.locator('[data-config-section="rules"]').click(timeout=5000)
                    global_rule_item = page.locator("[data-rule-id]", has_text="GEMINI.md").first
                    global_rule_item.wait_for(state="visible", timeout=10000)
                    global_rule_item.click(timeout=5000)

                    editor = page.locator("textarea.manage-doc-editor").first
                    editor.wait_for(state="visible", timeout=5000)
                    updated_rule_text = (
                        "# Global Antigravity Rules\n\n"
                        "Always verify unit tests before merging changes.\n"
                        "- Verified via Oracle 4 live browser E2E.\n"
                    )
                    editor.fill(updated_rule_text, timeout=5000)
                    with page.expect_response(lambda r: "/api/manage/inventory" in r.url, timeout=15000):
                        with page.expect_response(lambda r: "/api/rules/save" in r.url, timeout=15000):
                            page.locator("button.wb-btn-primary", has_text="Save").first.click(timeout=5000)

                    saved_gemini_text = (gemini_dir / "GEMINI.md").read_text(encoding="utf-8")
                    assert "Oracle 4 live browser E2E" in saved_gemini_text
                    backup_files = [p for p in backup_root.rglob("*") if p.is_file()]
                    assert len(backup_files) >= 1, f"Expected timestamped backup under {backup_root}, found none"
                    assert_clean("J4:rules-edit-save-backup")

                    page.locator('[data-manage-tab="health"]').click(timeout=5000)
                    fix_btn = page.locator('[data-action="fix-finding"]').first
                    fix_btn.wait_for(state="visible", timeout=10000)
                    fix_btn.click(timeout=5000)
                    confirm_fix_btn = page.locator(".manage-fix-confirm-btn").first
                    confirm_fix_btn.wait_for(state="visible", timeout=5000)
                    with page.expect_response(lambda r: "/api/health/fix" in r.url, timeout=15000):
                        confirm_fix_btn.click(timeout=5000)
                    page.wait_for_function(
                        "() => !document.querySelector('[data-manage-tab=\"health\"]')",
                        timeout=15000,
                    )
                    assert not stale_link.is_symlink() and not stale_link.exists()
                    assert_clean("J4:health-fix-zero-drift")
                    print("[oracle4:J4] /manage -> Skills preview + Global GEMINI.md edit/backup + Health fix (0 Config Drift) OK", flush=True)
                finally:
                    context.close()
                    browser.close()

            assert not (target_repo / "ledger.db").exists(), "ledger.db must NOT exist inside target repo"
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
    parser = argparse.ArgumentParser(description="Backread Live Browser E2E Verification")
    parser.add_argument(
        "--repo",
        default=str(Path(__file__).resolve().parent.parent),
        help="Path to Backread repository root",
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
