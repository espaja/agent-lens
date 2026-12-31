#!/usr/bin/env python3
"""Playwright UI smoke probe for Backread pure-observation workbench.

Enforces Hard Invariants across 1440x900 and 390x844 viewports in both EN and zh-CN:
  - 4 primary top-bar tabs (overview, matters, sessions, manage) + guide (?)
  - /api/health readiness and /api/attention contract (session | live_observation only; no metrics, no sourceStatus.bounty)
  - All mock states (empty, running, blocked_long_error, ready_race) & all routes (/, /matters, /sessions, /manage, /guide)
  - Reactive EN <-> zh-CN toggle state preservation & zero placeholder leaks
  - Mock-only strict isolation: ZERO files created in isolated AGENT_LENS_HOME or XDG_DATA_HOME
  - Live-mode isolated SQLite smoke server (real Matter Ledger + human session) without --mock-only
"""

from __future__ import annotations

import argparse
import json
import os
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
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


# Ensure Playwright is importable (macOS ships Playwright in /usr/bin/python3 in this env)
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


VIEWPORTS: List[Tuple[int, int]] = [(1440, 900), (390, 844)]
MOCK_STATES: List[str] = ["empty", "running", "blocked_long_error", "ready_race"]
FORBIDDEN_RAW_FIELDS = ("raw_stdout", "raw_stderr", "transcript", "full_worktree_path", "stack_trace")
BILINGUAL_PLACEHOLDER_RE = re.compile(r"\{[a-zA-Z0-9_]+\}")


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
    for path in watch_paths:
        if path.stat().st_mtime > dist_mtime:
            return True
    return False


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


def _stop_process(proc: subprocess.Popen[str]) -> None:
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


def _wait_server_ready(
    proc: subprocess.Popen[str],
    lines_queue: "queue.Queue[str]",
    collected_lines: List[str],
    label: str,
) -> int:
    port_re = re.compile(r"(?:127\.0\.0\.1|localhost):(\d+)")
    bound_port: Optional[int] = None
    deadline = time.monotonic() + 15.0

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
        _stop_process(proc)
        tail = "\n".join(collected_lines[-40:])
        raise RuntimeError(f"Failed to determine bound port for {label}. Output:\n{tail}")

    health_url = f"http://127.0.0.1:{bound_port}/api/health"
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
        _stop_process(proc)
        tail = "\n".join(collected_lines[-40:])
        raise RuntimeError(f"{label} on port {bound_port} did not pass /api/health. Output:\n{tail}")

    return bound_port


def _start_mock_server(
    repo_root: Path,
    tmp_home: Path,
    tmp_xdg: Path,
) -> Tuple[subprocess.Popen[str], int, List[str]]:
    env = os.environ.copy()
    env["AGENT_LENS_HOME"] = str(tmp_home)
    env["XDG_DATA_HOME"] = str(tmp_xdg)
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
        "--mock-only",
        "--repo",
        str(repo_root),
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

    lines_queue: "queue.Queue[str]" = queue.Queue()
    collected_lines: List[str] = []

    def _reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            collected_lines.append(line.rstrip("\n"))
            lines_queue.put(line)

    threading.Thread(target=_reader, daemon=True).start()
    bound_port = _wait_server_ready(proc, lines_queue, collected_lines, "mock server")
    return proc, bound_port, collected_lines


def _check_api_contracts(base_url: str) -> List[str]:
    """Verify /api/health, /api/attention mock contracts, and 404 on retired /api/bounties."""
    errors: List[str] = []

    # 1. /api/health
    try:
        with urllib.request.urlopen(f"{base_url}/api/health", timeout=5.0) as resp:
            if resp.status != 200:
                errors.append(f"GET /api/health returned HTTP {resp.status}")
            else:
                h_data = json.loads(resp.read().decode("utf-8"))
                if h_data.get("ok") is not True:
                    errors.append(f"GET /api/health expected ok=True, got {h_data!r}")
    except Exception as exc:
        errors.append(f"GET /api/health failed: {exc}")

    # 2. Retired /api/bounties returns 404
    try:
        with urllib.request.urlopen(f"{base_url}/api/bounties", timeout=5.0) as resp:
            errors.append(f"Retired GET /api/bounties unexpectedly returned HTTP {resp.status} (expected 404)")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            errors.append(f"Retired GET /api/bounties returned HTTP {exc.code} (expected 404)")
    except Exception as exc:
        errors.append(f"Retired GET /api/bounties check failed: {exc}")

    # 3. /api/attention across all mock states
    for state in MOCK_STATES:
        url = f"{base_url}/api/attention?mockState={state}"
        try:
            with urllib.request.urlopen(url, timeout=5.0) as resp:
                if resp.status != 200:
                    errors.append(f"GET {url} returned HTTP {resp.status}")
                    continue
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            errors.append(f"GET {url} failed: {exc}")
            continue

        if data.get("ok") is not True:
            errors.append(f"mockState={state} /api/attention did not return ok=True")
        if "metrics" in data:
            errors.append(f"mockState={state} /api/attention must NOT include legacy 'metrics'")
        src_status = data.get("sourceStatus") or {}
        if set(src_status.keys()) != {"activity", "liveInbox", "goals"}:
            errors.append(
                f"mockState={state} /api/attention sourceStatus keys={sorted(src_status.keys())} (expected ['activity', 'goals', 'liveInbox'])"
            )
        items = data.get("items") or []
        if state == "empty" and len(items) != 0:
            errors.append(f"mockState=empty returned {len(items)} attention items (expected 0)")
        if state != "empty" and len(items) == 0:
            errors.append(f"mockState={state} returned 0 attention items (expected >= 1)")
        for item in items:
            if item.get("kind") not in ("session", "live_observation", "goal_alert"):
                errors.append(f"mockState={state} attention item {item.get('id')} has invalid kind={item.get('kind')!r}")
            for field in FORBIDDEN_RAW_FIELDS:
                if field in item:
                    errors.append(f"mockState={state} attention item {item.get('id')} leaked raw field '{field}'")

    return errors


DOM_WORKBENCH_AUDIT_JS = r"""
(expectedRoute) => {
  const errors = [];
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const sw = document.documentElement.scrollWidth;

  if (sw > vw) {
    errors.push(`Horizontal overflow on route "${expectedRoute}": scrollWidth=${sw} > innerWidth=${vw}`);
  }

  const pathname = window.location.pathname;
  const expectedPath = expectedRoute === 'overview' ? '/' : `/${expectedRoute}`;
  if (pathname !== expectedPath) {
    errors.push(`Expected pathname "${expectedPath}", got "${pathname}"`);
  }

  function isVisible(el) {
    if (!el) return false;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) <= 0.01) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 0.5 && r.height > 0.5;
  }

  function parseColor(str) {
    if (!str || str === 'transparent') return null;
    const m = str.match(/rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*,\s*([\d.]+))?\s*\)/);
    if (!m) return null;
    const r = parseFloat(m[1]);
    const g = parseFloat(m[2]);
    const b = parseFloat(m[3]);
    const a = m[4] !== undefined ? parseFloat(m[4]) : 1.0;
    return { r, g, b, a, chroma: Math.max(r, g, b) - Math.min(r, g, b) };
  }

  // 1. Topbar checks: 4 primary tabs + guide, zero vanity metrics, neutral grayscale, hit targets >= 28px, no overlap/occlusion
  const topbar = document.querySelector('[data-slot="topbar"]');
  if (!topbar || !isVisible(topbar)) {
    errors.push('Missing visible [data-slot="topbar"]');
  } else {
    const metricEls = Array.from(topbar.querySelectorAll('[data-metric]'));
    if (metricEls.length !== 0) {
      errors.push(`Topbar should contain 0 legacy [data-metric] elements, found ${metricEls.length}`);
    }
    if ((topbar.innerText || '').includes('闭环')) {
      errors.push('Topbar still contains forbidden "闭环" copy');
    }

    const expectedTabs = ['overview', 'matters', 'sessions', 'manage', 'guide'];
    const actualTabs = Array.from(topbar.querySelectorAll('[data-nav-tab]')).map((el) =>
      el.getAttribute('data-nav-tab')
    );
    for (const tabName of expectedTabs) {
      const tabEl = topbar.querySelector(`[data-nav-tab="${tabName}"]`);
      if (!tabEl || !isVisible(tabEl)) {
        errors.push(`Topbar missing visible [data-nav-tab="${tabName}"]`);
        continue;
      }
      const tabRect = tabEl.getBoundingClientRect();
      if (tabRect.width < 27.9 || tabRect.height < 27.9) {
        errors.push(`Topbar tab "${tabName}" hit target too small: ${tabRect.width.toFixed(1)}x${tabRect.height.toFixed(1)} (< 28px)`);
      }
      // Keyboard focusable check
      const tag = tabEl.tagName.toLowerCase();
      const tabAttr = tabEl.getAttribute('tabindex');
      const isFocusable = tag === 'a' || (tag === 'button' && !tabEl.disabled) || (tabAttr !== null && parseInt(tabAttr, 10) >= 0);
      if (!isFocusable) {
        errors.push(`Topbar tab "${tabName}" is not keyboard focusable`);
      }
      // Neutral grayscale check
      const tabTree = [tabEl, ...Array.from(tabEl.querySelectorAll('*'))];
      let tabChromaBad = false;
      for (const node of tabTree) {
        if (!isVisible(node)) continue;
        const tcs = getComputedStyle(node);
        const tabProps = [
          ['color', tcs.color],
          ['backgroundColor', tcs.backgroundColor],
          ['borderTopColor', parseFloat(tcs.borderTopWidth) > 0 ? tcs.borderTopColor : null],
          ['borderRightColor', parseFloat(tcs.borderRightWidth) > 0 ? tcs.borderRightColor : null],
          ['borderBottomColor', parseFloat(tcs.borderBottomWidth) > 0 ? tcs.borderBottomColor : null],
          ['borderLeftColor', parseFloat(tcs.borderLeftWidth) > 0 ? tcs.borderLeftColor : null],
        ];
        for (const [propName, val] of tabProps) {
          const c = parseColor(val);
          if (c && c.a > 0.1 && c.chroma > 28) {
            errors.push(`Topbar tab "${tabName}" is not neutral grayscale: ${propName}=${val} (chroma=${c.chroma.toFixed(0)})`);
            tabChromaBad = true;
            break;
          }
        }
        if (tabChromaBad) break;
      }
    }
    const unexpectedTabs = actualTabs.filter((t) => !expectedTabs.includes(t));
    if (unexpectedTabs.length > 0) {
      errors.push(`Unexpected topbar nav tabs: [${unexpectedTabs.join(', ')}]`);
    }

    // Topbar interactive controls: hit targets, overlap, & elementFromPoint occlusion
    const tbControls = Array.from(topbar.querySelectorAll('a, button, [role="button"], [data-nav-tab]')).filter(isVisible);
    const rects = tbControls.map((el) => ({
      el,
      label: (el.getAttribute('data-nav-tab') || el.getAttribute('data-locale-btn') || el.getAttribute('aria-label') || el.innerText || 'ctrl').trim().slice(0, 28),
      rect: el.getBoundingClientRect(),
    }));
    for (const c of rects) {
      if (c.rect.width < 27.9 || c.rect.height < 27.9) {
        errors.push(`Topbar control "${c.label}" hit target too small: ${c.rect.width.toFixed(1)}x${c.rect.height.toFixed(1)} (< 28px)`);
      }
      const cx = c.rect.left + c.rect.width / 2;
      const cy = c.rect.top + c.rect.height / 2;
      if (cx >= 0 && cx < vw && cy >= 0 && cy < vh) {
        const hit = document.elementFromPoint(cx, cy);
        if (!hit || (hit !== c.el && !c.el.contains(hit))) {
          errors.push(`Topbar control "${c.label}" occluded at (${cx.toFixed(0)},${cy.toFixed(0)})`);
        }
      }
    }
    for (let i = 0; i < rects.length; i++) {
      for (let j = i + 1; j < rects.length; j++) {
        const a = rects[i];
        const b = rects[j];
        if (a.el.contains(b.el) || b.el.contains(a.el)) continue;
        const ox = Math.min(a.rect.right, b.rect.right) - Math.max(a.rect.left, b.rect.left);
        const oy = Math.min(a.rect.bottom, b.rect.bottom) - Math.max(a.rect.top, b.rect.top);
        if (ox > 1.0 && oy > 1.0) {
          errors.push(`Overlapping topbar controls "${a.label}" and "${b.label}" (${ox.toFixed(1)}x${oy.toFixed(1)}px)`);
        }
      }
    }
  }

  // 2. Ensure retired bounty slots are NEVER mounted anywhere
  for (const retiredSel of ['[data-slot="bounty-hall"]', '[data-slot="bounty-card"]', '[data-slot="bounty-drawer"]']) {
    if (document.querySelector(retiredSel)) {
      errors.push(`Retired bounty element ${retiredSel} is still mounted on route "${expectedRoute}"`);
    }
  }

  const bodyText = (document.body.innerText || '').trim();
  if (bodyText.length < 20) {
    errors.push(`Route "${expectedRoute}" rendered minimal/empty content (${bodyText.length} chars)`);
  }

  // 3. Route-specific structural assertions
  let routeRootFound = false;
  if (expectedRoute === 'overview') {
    const ov = document.querySelector('.br-overview');
    if (ov && isVisible(ov) && ov.getBoundingClientRect().height >= 28) {
      routeRootFound = true;
    } else {
      errors.push('Route / did not mount visible .br-overview');
    }
    const visiblePre = Array.from(document.querySelectorAll('pre')).filter(isVisible);
    if (visiblePre.length > 0) {
      errors.push(`Found ${visiblePre.length} visible <pre> element(s) on default Overview surface (expected 0)`);
    }
  } else if (expectedRoute === 'matters') {
    const mt = document.querySelector('[data-slot="matters-view"]');
    if (mt && isVisible(mt) && mt.getBoundingClientRect().height >= 80) {
      routeRootFound = true;
    } else {
      errors.push('Route /matters did not mount visible [data-slot="matters-view"]');
    }
  } else if (expectedRoute === 'sessions') {
    const wsRoot = document.querySelector('[data-slot="sessions-workspace"]');
    const board = Array.from(
      document.querySelectorAll('[data-slot="session-board"], .session-board, .chat-shell')
    ).find((el) => isVisible(el) && el.getBoundingClientRect().height >= 80);
    if (wsRoot && isVisible(wsRoot) && wsRoot.getBoundingClientRect().height >= 80 && board) {
      routeRootFound = true;
    } else {
      errors.push('Route /sessions did not mount visible [data-slot="sessions-workspace"] with [data-slot="session-board"]');
    }

    // M1 CSS cascade guard when topology action bar is visible
    const actionBar = document.querySelector('.tp-topology-shell .ws-action-bar');
    if (actionBar && isVisible(actionBar)) {
      const shell = document.querySelector('.tp-topology-shell') || document.body;
      const probe = document.createElement('div');
      probe.style.backgroundColor = 'var(--tp-module)';
      probe.style.position = 'fixed';
      probe.style.visibility = 'hidden';
      probe.style.pointerEvents = 'none';
      shell.appendChild(probe);
      const expectedBg = getComputedStyle(probe).backgroundColor;
      probe.remove();
      const actualBg = getComputedStyle(actionBar).backgroundColor;
      if (!expectedBg || actualBg !== expectedBg) {
        errors.push(`CSS cascade regression on .tp-topology-shell .ws-action-bar: ${actualBg} !== --tp-module (${expectedBg})`);
      }
    }
  } else if (expectedRoute === 'manage') {
    const manageRoot = Array.from(
      document.querySelectorAll('[data-slot="manage-view"], .manage-shell')
    ).find((el) => isVisible(el) && el.getBoundingClientRect().height >= 80);
    const managePane = Array.from(
      document.querySelectorAll('.manage-rail, .manage-detail')
    ).find((el) => isVisible(el) && el.getBoundingClientRect().height >= 80);
    if (manageRoot && managePane) {
      routeRootFound = true;
    } else {
      errors.push('Route /manage did not mount visible ManageView (.manage-shell + .manage-rail/.manage-detail)');
    }
    if (bodyText.includes('Unable to Load Skills & Rules')) {
      errors.push('ManageView rendered load error state ("Unable to Load Skills & Rules")');
    }
  } else if (expectedRoute === 'guide') {
    const guideRoot = Array.from(
      document.querySelectorAll('[data-slot="guide-view"], .guide-shell')
    ).find((el) => isVisible(el) && el.getBoundingClientRect().height >= 80);
    if (guideRoot) {
      routeRootFound = true;
    } else {
      errors.push('Route /guide did not mount visible GuideView ([data-slot="guide-view"])');
    }
  }

  return {
    errors,
    pathname,
    scrollWidth: sw,
    innerWidth: vw,
    routeRootFound,
  };
}
"""


def _new_monitored_page(
    browser: Any,
    width: int,
    height: int,
) -> Tuple[Any, Any, List[str], List[str], List[str]]:
    context = browser.new_context(viewport={"width": width, "height": height})
    # Keep smoke probe 100% local & deterministic: stub external font/CDN URLs
    context.route(
        re.compile(r"^https?://(?!(?:127\.0\.0\.1|localhost)(?::\d+)?(?:/|$))"),
        lambda route: route.fulfill(status=200, content_type="text/css", body=""),
    )
    page = context.new_page()
    console_errors: List[str] = []
    page_errors: List[str] = []
    failed_requests: List[str] = []

    page.on(
        "console",
        lambda msg, sink=console_errors: sink.append(msg.text)
        if msg.type == "error"
        else None,
    )
    page.on(
        "pageerror",
        lambda exc, sink=page_errors: sink.append(str(exc)),
    )
    page.on(
        "requestfailed",
        lambda req, sink=failed_requests: sink.append(f"{req.method} {req.url} ({req.failure})"),
    )
    page.on(
        "response",
        lambda resp, sink=failed_requests: sink.append(f"HTTP {resp.status} {resp.url}")
        if resp.status >= 400 and "/api/" in resp.url
        else None,
    )
    return context, page, console_errors, page_errors, failed_requests


def _drain_monitored_errors(
    tag: str,
    console_errors: List[str],
    page_errors: List[str],
    failed_requests: List[str],
    sink: List[str],
) -> None:
    for ce in console_errors:
        sink.append(f"[{tag}] console.error: {ce}")
    for pe in page_errors:
        sink.append(f"[{tag}] pageerror: {pe}")
    for fr in failed_requests:
        sink.append(f"[{tag}] failed request: {fr}")
    console_errors.clear()
    page_errors.clear()
    failed_requests.clear()


def _check_unreplaced_placeholders(page: Any, tag: str, all_errors: List[str]) -> None:
    body_text = str(page.evaluate("() => (document.body && document.body.innerText) || ''") or "")
    matches = sorted(set(BILINGUAL_PLACEHOLDER_RE.findall(body_text)))
    if matches:
        all_errors.append(f"[{tag}] Unreplaced placeholder tokens in DOM text: {matches[:8]}")


def _wait_for_route_ready(page: Any, route_name: str) -> None:
    page.wait_for_selector('[data-slot="topbar"]', state="visible", timeout=10000)
    expected_path = "/" if route_name == "overview" else f"/{route_name}"
    page.wait_for_function(
        "(expected) => window.location.pathname === expected",
        arg=expected_path,
        timeout=10000,
    )
    if route_name == "overview":
        page.wait_for_selector(".br-overview", state="visible", timeout=10000)
        page.wait_for_timeout(250)
    elif route_name == "matters":
        page.wait_for_selector('[data-slot="matters-view"]', state="visible", timeout=10000)
        page.wait_for_timeout(250)
    elif route_name == "sessions":
        page.wait_for_selector('[data-slot="sessions-workspace"]', state="visible", timeout=10000)
        page.wait_for_timeout(300)
    elif route_name == "manage":
        page.wait_for_selector('.manage-shell, [data-slot="manage-view"]', state="visible", timeout=10000)
        page.wait_for_function(
            "() => Boolean(document.querySelector('.manage-shell, [data-slot=\"manage-view\"]')) && !document.querySelector('.skeleton-stack')",
            timeout=10000,
        )
        page.wait_for_timeout(250)
    elif route_name == "guide":
        page.wait_for_selector('[data-slot="guide-view"], .guide-shell', state="visible", timeout=10000)
        page.wait_for_timeout(200)


def _probe_mock_workbench(browser: Any, base_url: str, all_errors: List[str]) -> None:
    """Verify Overview mock states, all 5 routes via tab clicks & direct loads, EN & zh-CN, and reactive locale toggle."""
    # 1. Overview across all 4 mockStates at both viewports (EN)
    for width, height in VIEWPORTS:
        for state in MOCK_STATES:
            tag = f"mock:{width}x{height}:overview:{state}"
            context, page, console_errors, page_errors, failed_requests = _new_monitored_page(browser, width, height)
            try:
                with page.expect_response(lambda r: "/api/attention" in r.url, timeout=15000):
                    page.goto(f"{base_url}/?mockState={state}&lang=en", wait_until="domcontentloaded", timeout=15000)
                _wait_for_route_ready(page, "overview")
                if state != "empty":
                    page.wait_for_selector('[data-slot="attention-triage-workbench"]', state="visible", timeout=10000)
                audit: Dict[str, Any] = page.evaluate(DOM_WORKBENCH_AUDIT_JS, "overview")
                for dom_err in audit.get("errors", []):
                    all_errors.append(f"[{tag}] {dom_err}")
                _check_unreplaced_placeholders(page, tag, all_errors)
                print(
                    f"[ui_smoke_probe] {tag} overflow={audit.get('scrollWidth')}/{audit.get('innerWidth')} "
                    f"mounted={audit.get('routeRootFound')}",
                    flush=True,
                )
            except Exception as exc:
                all_errors.append(f"[{tag}] render error: {exc}")
            finally:
                _drain_monitored_errors(tag, console_errors, page_errors, failed_requests, all_errors)
                context.close()

    # 2. Tab-click navigation flow across all 5 tabs + direct loads at both viewports in EN and zh-CN
    for width, height in VIEWPORTS:
        for lang in ("en", "zh-CN"):
            # Tab-click navigation starting from /
            context, page, console_errors, page_errors, failed_requests = _new_monitored_page(browser, width, height)
            try:
                start_url = f"{base_url}/?mockState=ready_race&lang={lang}"
                page.goto(start_url, wait_until="domcontentloaded", timeout=15000)
                _wait_for_route_ready(page, "overview")
                _drain_monitored_errors(
                    f"mock:{width}x{height}:{lang}:tab-start", console_errors, page_errors, failed_requests, all_errors
                )

                for route_name in ("matters", "sessions", "manage", "guide", "overview"):
                    tag = f"mock:{width}x{height}:{lang}:/{route_name}:tab-click"
                    try:
                        page.click(f'[data-slot="topbar"] [data-nav-tab="{route_name}"]', timeout=5000)
                        _wait_for_route_ready(page, route_name)
                        doc_lang = str(page.evaluate("() => document.documentElement.lang || ''") or "")
                        if doc_lang != lang:
                            all_errors.append(f"[{tag}] Expected document.documentElement.lang==={lang!r}, got {doc_lang!r}")
                        audit = page.evaluate(DOM_WORKBENCH_AUDIT_JS, route_name)
                        for dom_err in audit.get("errors", []):
                            all_errors.append(f"[{tag}] {dom_err}")
                        _check_unreplaced_placeholders(page, tag, all_errors)
                        print(
                            f"[ui_smoke_probe] {tag} lang={doc_lang} "
                            f"overflow={audit.get('scrollWidth')}/{audit.get('innerWidth')}",
                            flush=True,
                        )
                    except Exception as exc:
                        all_errors.append(f"[{tag}] navigation error: {exc}")
                    _drain_monitored_errors(tag, console_errors, page_errors, failed_requests, all_errors)
            finally:
                context.close()

            # Direct-load SPA routes
            for route_name in ("matters", "sessions", "manage", "guide"):
                tag = f"mock:{width}x{height}:{lang}:/{route_name}:direct-load"
                context, page, console_errors, page_errors, failed_requests = _new_monitored_page(browser, width, height)
                try:
                    resp = page.goto(
                        f"{base_url}/{route_name}?mockState=ready_race&lang={lang}",
                        wait_until="domcontentloaded",
                        timeout=15000,
                    )
                    if resp is None or resp.status != 200:
                        code = None if resp is None else resp.status
                        all_errors.append(f"[{tag}] Direct load GET /{route_name} returned HTTP {code} (expected 200)")
                    _wait_for_route_ready(page, route_name)
                    doc_lang = str(page.evaluate("() => document.documentElement.lang || ''") or "")
                    if doc_lang != lang:
                        all_errors.append(f"[{tag}] Expected document.documentElement.lang==={lang!r}, got {doc_lang!r}")
                    audit = page.evaluate(DOM_WORKBENCH_AUDIT_JS, route_name)
                    for dom_err in audit.get("errors", []):
                        all_errors.append(f"[{tag}] {dom_err}")
                    _check_unreplaced_placeholders(page, tag, all_errors)
                except Exception as exc:
                    all_errors.append(f"[{tag}] direct load error: {exc}")
                finally:
                    _drain_monitored_errors(tag, console_errors, page_errors, failed_requests, all_errors)
                    context.close()

    # 3. Reactive EN <-> zh-CN state preservation (search input draft survives locale toggle without reload)
    tag = "mock:1440x900:bilingual-reactive"
    context, page, console_errors, page_errors, failed_requests = _new_monitored_page(browser, 1440, 900)
    try:
        page.goto(f"{base_url}/?mockState=ready_race&lang=en", wait_until="domcontentloaded", timeout=15000)
        _wait_for_route_ready(page, "overview")
        search_input = page.locator('.br-overview input[type="search"]').first
        search_input.wait_for(state="visible", timeout=5000)
        sentinel = "preserve-filter-across-locale-switch"
        search_input.fill(sentinel)

        page.click('[data-action="settings"]', timeout=5000)
        page.click('[data-locale-btn="zh-CN"]', timeout=5000)
        page.wait_for_function("() => document.documentElement.lang === 'zh-CN'", timeout=5000)
        val_zh = search_input.input_value(timeout=5000)
        if val_zh != sentinel:
            all_errors.append(f"[{tag}] Switching EN -> zh-CN lost Overview search filter: got {val_zh!r}")
        _check_unreplaced_placeholders(page, f"{tag}:zh-CN", all_errors)

        page.click('[data-action="settings"]', timeout=5000)
        page.click('[data-locale-btn="en"]', timeout=5000)
        page.wait_for_function("() => document.documentElement.lang === 'en'", timeout=5000)
        val_en = search_input.input_value(timeout=5000)
        if val_en != sentinel:
            all_errors.append(f"[{tag}] Switching zh-CN -> EN lost Overview search filter: got {val_en!r}")
        print(f"[ui_smoke_probe] {tag} draft_preserved=true", flush=True)
    except Exception as exc:
        all_errors.append(f"[{tag}] reactive locale switch probe failed: {exc}")
    finally:
        _drain_monitored_errors(tag, console_errors, page_errors, failed_requests, all_errors)
        context.close()


def _run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed (rc={proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout.strip()


def _seed_live_workspace(repo_root: Path, tmp_repo: Path, tmp_xdg_home: Path, tmp_user_home: Path) -> str:
    """Seed an isolated git repo, a real SQLite Matter ledger under XDG_DATA_HOME, and one human transcript."""
    tmp_repo.mkdir(parents=True, exist_ok=True)
    _run_git(tmp_repo, "init")
    _run_git(tmp_repo, "checkout", "-B", "main")
    _run_git(tmp_repo, "config", "user.name", "Backread Smoke")
    _run_git(tmp_repo, "config", "user.email", "smoke@example.invalid")
    (tmp_repo / "README.md").write_text("# Live Smoke Demo\n\nBaseline content.\n", encoding="utf-8")
    (tmp_repo / "AGENTS.md").write_text("# Demo Rules\n\nKeep changes minimal.\n", encoding="utf-8")
    _run_git(tmp_repo, "add", ".")
    _run_git(tmp_repo, "commit", "-m", "chore: initial smoke repo")

    repo_root_str = str(repo_root)
    if repo_root_str not in sys.path:
        sys.path.insert(0, repo_root_str)

    from lens_data.matter_ledger.store import SqliteLedgerStore  # noqa: WPS433

    matter_db = tmp_xdg_home / "agent-lens" / "ledger.db"
    matter_db.parent.mkdir(parents=True, exist_ok=True)
    ledger = SqliteLedgerStore(matter_db)
    seeded = ledger.seed_matter(
        "Verify live workbench observation",
        category="Smoke",
        next_action="Inspect Overview and Matters in isolated XDG store",
    )

    # Seed one minimal human transcript so /sessions mounts live telemetry in isolated home
    target_real = os.path.realpath(str(tmp_repo))
    readme_real = os.path.realpath(str(tmp_repo / "README.md"))
    logs_dir = tmp_user_home / ".gemini" / "antigravity" / "brain" / "sess-live-001" / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    events = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "created_at": "2026-12-03T09:00:00Z",
            "workspacePaths": [target_real],
            "content": "<USER_REQUEST>Inspect live workbench smoke repo</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-03T09:00:10Z",
            "model": "gemini-2.5-pro",
            "tool_calls": [
                {"name": "read_file", "args": {"Path": json.dumps(readme_real)}},
            ],
        },
    ]
    (logs_dir / "transcript.jsonl").write_text(
        "\n".join(json.dumps(ev) for ev in events) + "\n",
        encoding="utf-8",
    )
    return str(seeded.code)


def _start_live_server(
    repo_root: Path,
    tmp_repo: Path,
    tmp_lens_home: Path,
    tmp_xdg_home: Path,
    tmp_user_home: Path,
    tmp_root: Path,
) -> Tuple[subprocess.Popen[str], int, List[str]]:
    """Boot `python3 -m lens_data.cli serve` without --mock-only against isolated temp dirs."""
    env = os.environ.copy()
    env["AGENT_LENS_HOME"] = str(tmp_lens_home)
    env["XDG_DATA_HOME"] = str(tmp_xdg_home)
    env["PYTHONUNBUFFERED"] = "1"
    existing_pypath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{existing_pypath}" if existing_pypath else str(repo_root)

    cmd = [
        sys.executable,
        "-m",
        "lens_data.cli",
        "serve",
        "--host",
        "127.0.0.1",
        "--port",
        "0",
        "--repo",
        str(tmp_repo),
        "--agent-lens-home",
        str(tmp_lens_home),
        "--static-dir",
        str(repo_root / "web" / "dist"),
        "--home",
        str(tmp_user_home),
        "--code-root",
        str(tmp_root),
        "--gemini-dir",
        str(tmp_user_home / ".gemini"),
        "--agents-dir",
        str(tmp_user_home / ".agents"),
        "--store-dir",
        str(tmp_user_home / ".local" / "share" / "agent-lens" / "skill-store"),
        "--backup-root",
        str(tmp_user_home / ".tmp" / "agent-lens-backups"),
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

    lines_queue: "queue.Queue[str]" = queue.Queue()
    collected_lines: List[str] = []

    def _reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            collected_lines.append(line.rstrip("\n"))
            lines_queue.put(line)

    threading.Thread(target=_reader, daemon=True).start()
    bound_port = _wait_server_ready(proc, lines_queue, collected_lines, "live server")
    return proc, bound_port, collected_lines


def _probe_live_workbench_stack(repo_root: Path, all_errors: List[str]) -> None:
    """Boot real isolated live server without --mock-only and verify /, /matters, /sessions, /manage, /guide."""
    with tempfile.TemporaryDirectory(prefix="agent-lens-live-smoke-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        tmp_repo = tmp_root / "demo-repo"
        tmp_lens_home = tmp_root / "agent-lens-home"
        tmp_xdg_home = tmp_root / "xdg-data-home"
        tmp_user_home = tmp_root / "fake-home"
        tmp_user_home.mkdir(parents=True, exist_ok=True)
        tmp_lens_home.mkdir(parents=True, exist_ok=True)

        _seed_live_workspace(repo_root, tmp_repo, tmp_xdg_home, tmp_user_home)
        proc, port, _logs = _start_live_server(
            repo_root, tmp_repo, tmp_lens_home, tmp_xdg_home, tmp_user_home, tmp_root
        )
        base_url = f"http://127.0.0.1:{port}"
        try:
            # Verify live /api/attention contract (no mockState, no metrics, no sourceStatus.bounty)
            try:
                with urllib.request.urlopen(f"{base_url}/api/attention", timeout=5.0) as resp:
                    att_payload = json.loads(resp.read().decode("utf-8"))
                if att_payload.get("ok") is not True:
                    all_errors.append("[live] GET /api/attention did not return ok=True")
                if "metrics" in att_payload:
                    all_errors.append("[live] GET /api/attention must NOT include 'metrics'")
                if set((att_payload.get("sourceStatus") or {}).keys()) != {"activity", "liveInbox", "goals"}:
                    all_errors.append(
                        f"[live] Unexpected sourceStatus keys: {sorted((att_payload.get('sourceStatus') or {}).keys())}"
                    )
            except Exception as exc:
                all_errors.append(f"[live] GET /api/attention failed: {exc}")

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    for width, height in VIEWPORTS:
                        tag = f"live:{width}x{height}"
                        context, page, console_errors, page_errors, failed_requests = _new_monitored_page(
                            browser, width, height
                        )
                        try:
                            # 1. Overview (Recent work default, then Activity view)
                            page.goto(f"{base_url}/", wait_until="domcontentloaded", timeout=15000)
                            _wait_for_route_ready(page, "overview")
                            audit = page.evaluate(DOM_WORKBENCH_AUDIT_JS, "overview")
                            for dom_err in audit.get("errors", []):
                                all_errors.append(f"[{tag}:overview] {dom_err}")
                            _drain_monitored_errors(
                                f"{tag}:overview", console_errors, page_errors, failed_requests, all_errors
                            )

                            page.goto(f"{base_url}/?view=activity", wait_until="domcontentloaded", timeout=15000)
                            _wait_for_route_ready(page, "overview")
                            act_audit = page.evaluate(DOM_WORKBENCH_AUDIT_JS, "overview")
                            for dom_err in act_audit.get("errors", []):
                                all_errors.append(f"[{tag}:overview-activity] {dom_err}")
                            _drain_monitored_errors(
                                f"{tag}:overview-activity", console_errors, page_errors, failed_requests, all_errors
                            )

                            # 2. Navigate via topbar tabs: matters -> sessions -> manage -> guide
                            for route_name in ("matters", "sessions", "manage", "guide"):
                                route_tag = f"{tag}:/{route_name}:tab-click"
                                try:
                                    page.click(f'[data-slot="topbar"] [data-nav-tab="{route_name}"]', timeout=5000)
                                    _wait_for_route_ready(page, route_name)
                                    route_audit = page.evaluate(DOM_WORKBENCH_AUDIT_JS, route_name)
                                    for dom_err in route_audit.get("errors", []):
                                        all_errors.append(f"[{route_tag}] {dom_err}")
                                    if route_name == "matters":
                                        page.wait_for_function(
                                            "() => (document.body.innerText || '').includes('Verify live workbench observation')",
                                            timeout=10000,
                                        )
                                    print(
                                        f"[ui_smoke_probe] {route_tag} "
                                        f"overflow={route_audit.get('scrollWidth')}/{route_audit.get('innerWidth')} "
                                        f"mounted={route_audit.get('routeRootFound')}",
                                        flush=True,
                                    )
                                except Exception as exc:
                                    all_errors.append(f"[{route_tag}] navigation/render error: {exc}")
                                _drain_monitored_errors(
                                    route_tag, console_errors, page_errors, failed_requests, all_errors
                                )
                        finally:
                            context.close()

                        # 3. Direct-load /matters, /sessions, /manage, /guide on live server
                        for route_name in ("matters", "sessions", "manage", "guide"):
                            direct_tag = f"{tag}:/{route_name}:direct-load"
                            d_ctx, d_page, d_console, d_page_err, d_req = _new_monitored_page(browser, width, height)
                            try:
                                resp = d_page.goto(
                                    f"{base_url}/{route_name}",
                                    wait_until="domcontentloaded",
                                    timeout=15000,
                                )
                                if resp is None or resp.status != 200:
                                    code = None if resp is None else resp.status
                                    all_errors.append(
                                        f"[{direct_tag}] Direct load GET /{route_name} returned HTTP {code} (expected 200)"
                                    )
                                _wait_for_route_ready(d_page, route_name)
                                direct_audit = d_page.evaluate(DOM_WORKBENCH_AUDIT_JS, route_name)
                                for dom_err in direct_audit.get("errors", []):
                                    all_errors.append(f"[{direct_tag}] {dom_err}")
                            except Exception as exc:
                                all_errors.append(f"[{direct_tag}] direct load error: {exc}")
                            finally:
                                _drain_monitored_errors(direct_tag, d_console, d_page_err, d_req, all_errors)
                                d_ctx.close()
                finally:
                    browser.close()
        finally:
            _stop_process(proc)

        if not (tmp_xdg_home / "agent-lens" / "ledger.db").is_file():
            all_errors.append(f"[live] Expected isolated Matter ledger at {tmp_xdg_home / 'agent-lens' / 'ledger.db'}")
        if (tmp_lens_home / "ledger.db").exists():
            all_errors.append(f"[live] Unexpected legacy ledger.db created in AGENT_LENS_HOME: {tmp_lens_home / 'ledger.db'}")

    if (repo_root / "ledger.db").exists():
        all_errors.append(f"Host isolation violated after live smoke: {repo_root / 'ledger.db'} exists inside repo")


def run_probe(repo_root: Path, force_build: bool = False, skip_build: bool = False) -> int:
    if not skip_build and _needs_build(repo_root, force_build):
        print(f"[ui_smoke_probe] Building frontend in {repo_root / 'web'} ...", flush=True)
        _build_frontend(repo_root)

    all_errors: List[str] = []
    with tempfile.TemporaryDirectory(prefix="agent-lens-ui-smoke-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        tmp_home = tmp_root / "lens-home"
        tmp_xdg = tmp_root / "xdg-data"
        tmp_home.mkdir(parents=True, exist_ok=True)
        tmp_xdg.mkdir(parents=True, exist_ok=True)

        proc, port, _logs = _start_mock_server(repo_root, tmp_home, tmp_xdg)
        base_url = f"http://127.0.0.1:{port}"
        try:
            all_errors.extend(_check_api_contracts(base_url))

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    _probe_mock_workbench(browser, base_url, all_errors)
                finally:
                    browser.close()
        finally:
            _stop_process(proc)

        # Strict mock-only isolation assertion: ZERO files created in isolated AGENT_LENS_HOME or XDG_DATA_HOME
        home_entries = [str(p.relative_to(tmp_home)) for p in tmp_home.rglob("*")]
        if home_entries:
            all_errors.append(
                f"Mock-only isolation violated: files created under AGENT_LENS_HOME: {home_entries[:10]}"
            )
        xdg_entries = [str(p.relative_to(tmp_xdg)) for p in tmp_xdg.rglob("*")]
        if xdg_entries:
            all_errors.append(
                f"Mock-only isolation violated: files created under XDG_DATA_HOME: {xdg_entries[:10]}"
            )
        if (repo_root / "ledger.db").exists():
            all_errors.append(f"Host isolation violated: {repo_root / 'ledger.db'} exists inside repo")

    # Live-mode isolated SQLite server smoke (without --mock-only)
    _probe_live_workbench_stack(repo_root, all_errors)

    if all_errors:
        print(f"[ui_smoke_probe] FAILED with {len(all_errors)} violation(s):", file=sys.stderr)
        for err in all_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print(
        "[ui_smoke_probe] PASS (4-tab workbench x 2 viewports x EN/zh-CN x 4 mockStates + live isolated stack, 0 violations, 0 mock side-effects)",
        flush=True,
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Backread Playwright UI smoke probe.")
    parser.add_argument(
        "--repo",
        default=str(Path(__file__).resolve().parent.parent),
        help="Path to repo root (defaults to parent of .harness/)",
    )
    parser.add_argument("--force-build", action="store_true", help="Always rebuild web/dist before probing")
    parser.add_argument("--skip-build", action="store_true", help="Skip checking/rebuilding web/dist")
    args = parser.parse_args()
    return run_probe(Path(args.repo).resolve(), force_build=args.force_build, skip_build=args.skip_build)


if __name__ == "__main__":
    sys.exit(main())
