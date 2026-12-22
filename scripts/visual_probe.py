#!/usr/bin/env python3
"""On-demand visual diff screenshot probe for Agent Lens.

Starts `lens_data.server --mock-only` on port 0 from `--worktree` using an isolated
temporary AGENT_LENS_HOME, captures desktop (1440x900) and mobile (390x844) PNGs into
`--out-dir`, and cleanly terminates the child server process group on exit.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Dict, List, Optional, Tuple


def _ensure_playwright() -> None:
    """Import Playwright without ever installing browsers or packages implicitly."""
    try:
        import playwright.sync_api  # noqa: F401
        return
    except ImportError:
        sys_py = "/usr/bin/python3"
        if pathlib.Path(sys_py).exists() and os.path.realpath(sys.executable) != os.path.realpath(sys_py):
            os.execv(sys_py, [sys_py, *sys.argv])
        raise


_ensure_playwright()
from playwright.sync_api import sync_playwright  # noqa: E402


CAPTURES: Tuple[Tuple[str, int, int, str], ...] = (
    ("desktop-bounties.png", 1440, 900, "/bounties"),
    ("mobile-bounties.png", 390, 844, "/bounties"),
)


def _stop_child_process(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            return
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            sys.stderr.write(f"[visual_probe] Warning: failed to reap pid {proc.pid}\n")


def _start_mock_server(worktree: pathlib.Path, tmp_home: pathlib.Path) -> Tuple[subprocess.Popen[str], int, List[str]]:
    env = os.environ.copy()
    env["AGENT_LENS_HOME"] = str(tmp_home)
    env["PYTHONUNBUFFERED"] = "1"
    existing_pypath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{worktree}{os.pathsep}{existing_pypath}" if existing_pypath else str(worktree)

    cmd = [
        sys.executable,
        "-m",
        "lens_data.server",
        "--host",
        "127.0.0.1",
        "--port",
        "0",
        "--mock-only",
        "--home",
        str(tmp_home),
        "--repo",
        str(worktree),
    ]
    # Keep child in the probe's process group so outer os.killpg reaps both probe and server on timeout.
    proc = subprocess.Popen(
        cmd,
        cwd=str(worktree),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    lines_queue: "queue.Queue[str]" = queue.Queue()
    collected: List[str] = []

    def _reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            collected.append(line.rstrip("\n"))
            lines_queue.put(line)

    threading.Thread(target=_reader, daemon=True).start()

    port_re = re.compile(r"(?:127\.0\.0\.1|localhost):(\d+)")
    bound_port: Optional[int] = None
    deadline = time.monotonic() + 20.0

    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        try:
            line = lines_queue.get(timeout=0.2)
        except queue.Empty:
            continue
        match = port_re.search(line)
        if match:
            candidate = int(match.group(1))
            if candidate > 0:
                bound_port = candidate
                break

    if bound_port is None:
        _stop_child_process(proc)
        tail = "\n".join(collected[-30:])
        raise RuntimeError(f"Mock server did not report bound port. Output:\n{tail}")

    health_url = f"http://127.0.0.1:{bound_port}/api/bounties?mockState=ready_race"
    ready = False
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=2.0) as resp:
                if resp.status == 200:
                    payload = json.loads(resp.read().decode("utf-8"))
                    if payload.get("ok") is True:
                        ready = True
                        break
        except (urllib.error.URLError, OSError, ValueError):
            time.sleep(0.15)

    if not ready:
        _stop_child_process(proc)
        tail = "\n".join(collected[-30:])
        raise RuntimeError(f"Mock server on port {bound_port} failed readiness check. Output:\n{tail}")

    return proc, bound_port, collected


def _capture_screenshots(base_url: str, out_dir: pathlib.Path, mock_state: str) -> List[Dict[str, str]]:
    out_dir.mkdir(parents=True, exist_ok=True)
    results: List[Dict[str, str]] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for filename, width, height, route in CAPTURES:
                context = browser.new_context(
                    viewport={"width": width, "height": height},
                    device_scale_factor=1,
                )
                try:
                    page = context.new_page()
                    sep = "&" if "?" in route else "?"
                    target_url = f"{base_url}{route}{sep}mockState={mock_state}"
                    page.goto(target_url, wait_until="networkidle", timeout=25000)
                    page.wait_for_timeout(300)
                    dest = out_dir / filename
                    page.screenshot(path=str(dest), full_page=False)
                    results.append(
                        {
                            "filename": filename,
                            "viewport": f"{width}x{height}",
                            "route": route,
                        }
                    )
                finally:
                    context.close()
        finally:
            browser.close()
    return results


def main(argv: Optional[List[str]] = None) -> int:
    signal.signal(signal.SIGTERM, lambda _signum, _frame: sys.exit(143))

    parser = argparse.ArgumentParser(description="Capture desktop and mobile PNGs from a worktree.")
    parser.add_argument("--worktree", required=True, help="Path to target git worktree.")
    parser.add_argument("--out-dir", required=True, help="Directory to write captured PNGs.")
    parser.add_argument("--mock-state", default="ready_race", help="Mock state query param (default: ready_race).")
    args = parser.parse_args(argv)

    worktree = pathlib.Path(args.worktree).expanduser().resolve()
    out_dir = pathlib.Path(args.out_dir).expanduser().resolve()
    if not worktree.is_dir():
        sys.stderr.write(f"[visual_probe] Worktree does not exist: {worktree}\n")
        return 2

    with tempfile.TemporaryDirectory(prefix="agent-lens-visual-probe-") as tmp_dir:
        tmp_home = pathlib.Path(tmp_dir)
        proc, port, _logs = _start_mock_server(worktree, tmp_home)
        try:
            base_url = f"http://127.0.0.1:{port}"
            captures = _capture_screenshots(base_url, out_dir, args.mock_state)
        finally:
            _stop_child_process(proc)

    print(json.dumps({"ok": True, "captures": captures}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
