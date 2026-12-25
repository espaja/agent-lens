#!/usr/bin/env python3
"""Playwright UI smoke probe for Agent Lens Bounty Hall.

Enforces Hard Invariants across 1440x900 and 390x844 viewports and all 4 mock states:
  empty, running, blocked_long_error, ready_race.

Always runs against an isolated dynamic port (--port 0 --mock-only) in a temporary
AGENT_LENS_HOME and asserts ledger.db is never created.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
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


def _verify_projection_contract(repo_root: Path) -> None:
    """Verify toBountyCardSummary() returns <= 5 top-level keys and drops raw fields."""
    proj_file = repo_root / "web" / "src" / "utils" / "bountyProjection.ts"
    if not proj_file.is_file():
        raise RuntimeError(f"Missing projection module: {proj_file}")

    node_script = r"""
import { pathToFileURL } from 'node:url';
import fs from 'node:fs';
import path from 'node:path';

const target = process.argv[1];
const repoRoot = process.argv[2];

let mod;
try {
  mod = await import(pathToFileURL(target).href);
} catch (directErr) {
  const esbuildPath = path.join(repoRoot, 'web', 'node_modules', 'esbuild', 'lib', 'main.js');
  if (!fs.existsSync(esbuildPath)) {
    throw directErr;
  }
  const esbuild = await import(pathToFileURL(esbuildPath).href);
  const built = await esbuild.build({
    entryPoints: [target],
    bundle: true,
    write: false,
    format: 'esm',
    platform: 'node',
  });
  const code = built.outputFiles[0].text;
  const dataUrl = 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
  mod = await import(dataUrl);
}

if (typeof mod.toBountyCardSummary !== 'function') {
  throw new Error('toBountyCardSummary export not found in bountyProjection.ts');
}

const forbidden = ['raw_stdout', 'raw_stderr', 'transcript', 'full_worktree_path', 'stack_trace'];
const samples = [
  {
    id: 'b-deliver-1',
    title: 'Fix gate',
    mode: 'deliver',
    status: 'READY_TO_MERGE',
    strikes: 1,
    maxStrikes: 2,
    summaryLine: 'X'.repeat(240),
    mergeCommitSha: null,
    impossibleArchived: false,
    createdAt: '2026-12-02T00:00:00Z',
    updatedAt: '2026-12-02T00:01:00Z',
    raw_stdout: 'secret stdout',
    raw_stderr: 'secret stderr',
    transcript: 'secret transcript',
    full_worktree_path: '/tmp/worktree',
    stack_trace: 'Traceback...',
  },
  {
    id: 'b-explore-1',
    title: 'Explore spike',
    mode: 'explore',
    status: 'AWAITING_TRIAGE',
    strikes: 0,
    maxStrikes: 1,
    summaryLine: 'Explore summary',
    mergeCommitSha: null,
    impossibleArchived: false,
    createdAt: '2026-12-02T00:00:00Z',
    updatedAt: '2026-12-02T00:01:00Z',
    raw_stdout: 'leak',
  },
];

for (const sample of samples) {
  const out = mod.toBountyCardSummary(sample);
  if (!out || typeof out !== 'object' || Array.isArray(out)) {
    throw new Error('toBountyCardSummary must return a plain object');
  }
  const keys = Object.keys(out);
  if (keys.length > 5) {
    throw new Error(`toBountyCardSummary returned ${keys.length} keys (> 5): ${keys.join(', ')}`);
  }
  for (const key of forbidden) {
    if (key in out) {
      throw new Error(`toBountyCardSummary leaked forbidden field: ${key}`);
    }
  }
}
console.log(JSON.stringify({ ok: true, sampleKeys: Object.keys(mod.toBountyCardSummary(samples[0])) }));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", node_script, str(proj_file), str(repo_root)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"toBountyCardSummary contract check failed:\n{proc.stdout}\n{proc.stderr}"
        )


def _start_mock_server(repo_root: Path, tmp_home: Path) -> Tuple[subprocess.Popen[str], int, List[str]]:
    env = os.environ.copy()
    env["AGENT_LENS_HOME"] = str(tmp_home)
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

    reader_thread = threading.Thread(target=_reader, daemon=True)
    reader_thread.start()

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
        raise RuntimeError(f"Failed to determine bound port for mock server. Output:\n{tail}")

    # Wait for HTTP readiness
    health_url = f"http://127.0.0.1:{bound_port}/api/bounties?mockState=empty"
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
        raise RuntimeError(f"Mock server on port {bound_port} did not become ready. Output:\n{tail}")

    return proc, bound_port, collected_lines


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


def _check_api_list_payloads(base_url: str) -> List[str]:
    """Verify /api/bounties mock payloads never expose forbidden raw telemetry keys."""
    errors: List[str] = []
    for state in MOCK_STATES:
        url = f"{base_url}/api/bounties?mockState={state}"
        with urllib.request.urlopen(url, timeout=5.0) as resp:
            if resp.status != 200:
                errors.append(f"GET {url} returned HTTP {resp.status}")
                continue
            data = json.loads(resp.read().decode("utf-8"))
        bounties = data.get("bounties", [])
        if state == "empty" and len(bounties) != 0:
            errors.append(f"mockState=empty returned {len(bounties)} bounties (expected 0)")
        if state != "empty" and len(bounties) == 0:
            errors.append(f"mockState={state} returned 0 bounties (expected >= 1)")
        if state == "blocked_long_error":
            metrics = data.get("metrics") or {}
            if metrics.get("entryLocked") is not True:
                errors.append(
                    f"mockState=blocked_long_error expected metrics.entryLocked=True, got {metrics.get('entryLocked')!r}"
                )
            if float(metrics.get("revertRate", 0.0)) <= 0.10:
                errors.append(
                    f"mockState=blocked_long_error expected metrics.revertRate > 0.10, got {metrics.get('revertRate')!r}"
                )
        for item in bounties:
            for field in FORBIDDEN_RAW_FIELDS:
                if field in item:
                    errors.append(f"mockState={state} bounty {item.get('id')} leaked raw field '{field}' in list API")
    return errors


DOM_AUDIT_JS = r"""
(mockState) => {
  const errors = [];
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const sw = document.documentElement.scrollWidth;

  if (sw > vw) {
    errors.push(`Horizontal overflow: scrollWidth=${sw} > innerWidth=${vw}`);
  }

  // Helper: visibility check
  function isVisible(el) {
    if (!el) return false;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) <= 0.01) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 0.5 && r.height > 0.5;
  }

  // Helper: parse rgb/rgba CSS color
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

  // 1. Topbar checks (calm zero-vanity topbar + lock indicator only when locked + route tabs + no "闭环" menu)
  const topbar = document.querySelector('[data-slot="topbar"]');
  if (!topbar) {
    errors.push('Missing [data-slot="topbar"]');
  } else {
    const tbRect = topbar.getBoundingClientRect();
    if (tbRect.width <= 0 || tbRect.height <= 0) {
      errors.push('Topbar is not visible');
    }
    const metricEls = Array.from(topbar.querySelectorAll('[data-metric]'));
    const metricNames = metricEls.map((el) => el.getAttribute('data-metric'));
    if (mockState === 'blocked_long_error') {
      if (!metricNames.includes('entry-locked')) {
        errors.push(`Topbar missing [data-metric="entry-locked"] when entryLocked=true; found [${metricNames.join(', ')}]`);
      }
    } else if (metricNames.length !== 0) {
      errors.push(`Topbar should stay free of vanity metrics when unlocked, found [${metricNames.join(', ')}]`);
    }
    if ((topbar.innerText || '').includes('闭环')) {
      errors.push('Topbar still contains forbidden "闭环" menu copy');
    }

    const expectedTabs = ['bounties', 'matters', 'sessions', 'manage', 'tasks'];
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
  }

  // Ensure legacy home session list is gone on /
  const legacySessionEl = document.querySelector('[data-slot="session-board"], .session-board, [data-slot="spatial-canvas"]');
  if (legacySessionEl) {
    errors.push('Legacy home session list / spatial canvas is still mounted');
  }

  // Ensure Bounty Hall exists
  const hall = document.querySelector('[data-slot="bounty-hall"]');
  if (!hall) {
    errors.push('Missing [data-slot="bounty-hall"]');
  }

  // 2. Drawer closed by default & zero <pre> on default surface
  const drawer = document.querySelector('[data-slot="bounty-drawer"]');
  if (drawer) {
    const cs = getComputedStyle(drawer);
    const dr = drawer.getBoundingClientRect();
    if (cs.display !== 'none' && cs.visibility !== 'hidden' && parseFloat(cs.opacity) > 0 && dr.width > 0 && dr.height > 0) {
      errors.push('Secondary [data-slot="bounty-drawer"] must be closed/unmounted by default');
    }
  }
  const preEls = Array.from(document.querySelectorAll('pre'));
  if (preEls.length > 0) {
    errors.push(`Found ${preEls.length} <pre> element(s) on default surface (expected 0)`);
  }

  // 3. Interactive controls (buttons + nav tabs): >= 28px hit target, zero overlap, & real elementFromPoint occlusion check
  const interactive = Array.from(document.querySelectorAll('button, [role="button"], [data-nav-tab]')).filter(isVisible);
  const btnRects = interactive.map((el) => ({
    el,
    label: (
      el.getAttribute('data-nav-tab')
        ? `tab:${el.getAttribute('data-nav-tab')}`
        : (el.getAttribute('data-action') || el.innerText || el.getAttribute('aria-label') || 'button')
    ).trim().slice(0, 32),
    rect: el.getBoundingClientRect(),
  }));

  for (const b of btnRects) {
    if (b.rect.width < 27.9 || b.rect.height < 27.9) {
      errors.push(`Button "${b.label}" hit target too small: ${b.rect.width.toFixed(1)}x${b.rect.height.toFixed(1)} (< 28px)`);
    }
    const cs = getComputedStyle(b.el);
    const isDisabled = Boolean(b.el.disabled) || b.el.getAttribute('aria-disabled') === 'true';
    if (cs.pointerEvents === 'none') {
      if (!isDisabled) {
        errors.push(`Enabled interactive control "${b.label}" has pointer-events: none`);
      }
    } else {
      const cx = b.rect.left + b.rect.width / 2;
      const cy = b.rect.top + b.rect.height / 2;
      if (cx >= 0 && cx < vw && cy >= 0 && cy < vh) {
        const hit = document.elementFromPoint(cx, cy);
        if (!hit || (hit !== b.el && !b.el.contains(hit))) {
          const hitTag = hit ? hit.tagName.toLowerCase() : 'null';
          const hitCls = hit && typeof hit.className === 'string' ? '.' + hit.className.trim().split(/\s+/).slice(0, 2).join('.') : '';
          errors.push(`Button "${b.label}" occluded at (${cx.toFixed(0)},${cy.toFixed(0)}) by ${hitTag}${hitCls}`);
        }
      }
    }
  }
  for (let i = 0; i < btnRects.length; i++) {
    for (let j = i + 1; j < btnRects.length; j++) {
      const a = btnRects[i];
      const b = btnRects[j];
      if (a.el.contains(b.el) || b.el.contains(a.el)) continue;
      const overlapX = Math.min(a.rect.right, b.rect.right) - Math.max(a.rect.left, b.rect.left);
      const overlapY = Math.min(a.rect.bottom, b.rect.bottom) - Math.max(a.rect.top, b.rect.top);
      if (overlapX > 1.0 && overlapY > 1.0) {
        errors.push(`Overlapping buttons "${a.label}" and "${b.label}" (${overlapX.toFixed(1)}x${overlapY.toFixed(1)}px)`);
      }
    }
  }

  // 3b. Locked UI state check on blocked_long_error (entryLocked=true)
  if (mockState === 'blocked_long_error') {
    const newBountyBtn = document.querySelector('[data-action="new-bounty"]');
    if (!newBountyBtn || !newBountyBtn.disabled) {
      errors.push('Expected [data-action="new-bounty"] to be disabled when entryLocked=true (blocked_long_error)');
    }
    const lockIndicator = document.querySelector('.bh-lock-indicator, .bh-lock-banner');
    if (!lockIndicator || !isVisible(lockIndicator)) {
      errors.push('Expected visible locked indicator (.bh-lock-indicator / .bh-lock-banner) when entryLocked=true');
    }
  }

  // 4. Bounty card checks
  const cards = Array.from(document.querySelectorAll('[data-slot="bounty-card"]'));
  if (mockState === 'empty' && cards.length !== 0) {
    errors.push(`Expected 0 bounty cards in mockState=empty, found ${cards.length}`);
  }
  if (mockState !== 'empty' && cards.length === 0) {
    errors.push(`Expected >= 1 bounty card in mockState=${mockState}, found 0`);
  }

  for (const card of cards) {
    const cid = card.getAttribute('data-bounty-id') || 'unknown';
    const mode = card.getAttribute('data-mode') || '';
    const status = card.getAttribute('data-status') || '';
    const text = (card.innerText || '').trim();
    if (text.length > 160) {
      errors.push(`Card "${cid}" visible text length ${text.length} > 160 chars`);
    }

    const cardButtons = Array.from(card.querySelectorAll('button')).filter(isVisible);
    if (cardButtons.length > 2) {
      errors.push(`Card "${cid}" has ${cardButtons.length} visible buttons (> 2)`);
    }

    // Keyboard focusability of card inspect triggers
    const inspectTriggers = Array.from(card.querySelectorAll('.bh-card-headline, [data-action="inspect"]')).filter(isVisible);
    if (inspectTriggers.length === 0) {
      errors.push(`Card "${cid}" has no visible inspect trigger (.bh-card-headline or [data-action="inspect"])`);
    }
    for (const trig of inspectTriggers) {
      const tag = trig.tagName.toLowerCase();
      const isNativeFocusable = (tag === 'button' && !trig.disabled) || tag === 'a';
      const tabAttr = trig.getAttribute('tabindex');
      const tabVal = tabAttr !== null ? parseInt(tabAttr, 10) : -1;
      if (!isNativeFocusable && !(Number.isFinite(tabVal) && tabVal >= 0)) {
        errors.push(`Card "${cid}" inspect trigger <${tag}> is not keyboard focusable (tabIndex=${trig.tabIndex})`);
      }
    }

    // Zero nested scroll containers inside card
    const cardTree = [card, ...Array.from(card.querySelectorAll('*'))];
    for (const node of cardTree) {
      const cs = getComputedStyle(node);
      if (cs.overflowY === 'scroll' || cs.overflowX === 'scroll') {
        errors.push(`Card "${cid}" contains nested scroll container (${node.tagName.toLowerCase()} overflow=${cs.overflowX}/${cs.overflowY})`);
        break;
      }
      if (cs.overflowY === 'auto' && node.scrollHeight > node.clientHeight + 2) {
        errors.push(`Card "${cid}" has scrollable overflowY:auto container (${node.tagName.toLowerCase()})`);
        break;
      }
      if (cs.overflowX === 'auto' && node.scrollWidth > node.clientWidth + 2) {
        errors.push(`Card "${cid}" has scrollable overflowX:auto container (${node.tagName.toLowerCase()})`);
        break;
      }
    }

    // Explore mode isolation
    if (mode === 'explore') {
      const mergeBtn = card.querySelector('button[data-action="merge"]');
      if (mergeBtn && !mergeBtn.disabled && mergeBtn.getAttribute('aria-disabled') !== 'true') {
        errors.push(`Explore card "${cid}" must disable or omit Merge button`);
      }
      const purgeBtn = card.querySelector('button[data-action="purge"]');
      if (!purgeBtn || purgeBtn.disabled) {
        errors.push(`Explore card "${cid}" must have an enabled Purge button`);
      }
    }

    // RUNNING status must remain neutral grayscale
    if (status === 'RUNNING') {
      for (const node of cardTree) {
        if (!isVisible(node)) continue;
        const cs = getComputedStyle(node);
        const props = [
          ['color', cs.color],
          ['backgroundColor', cs.backgroundColor],
          ['borderTopColor', parseFloat(cs.borderTopWidth) > 0 ? cs.borderTopColor : null],
          ['borderRightColor', parseFloat(cs.borderRightWidth) > 0 ? cs.borderRightColor : null],
          ['borderBottomColor', parseFloat(cs.borderBottomWidth) > 0 ? cs.borderBottomColor : null],
          ['borderLeftColor', parseFloat(cs.borderLeftWidth) > 0 ? cs.borderLeftColor : null],
        ];
        for (const [propName, val] of props) {
          const c = parseColor(val);
          if (c && c.a > 0.1 && c.chroma > 28) {
            errors.push(`RUNNING card "${cid}" has non-grayscale ${propName}=${val} (chroma=${c.chroma.toFixed(0)})`);
            break;
          }
        }
      }
    }
  }

  // 5. Chromatic accent area (< 5% viewport) & allowed ONLY on READY_TO_MERGE / GATE_BLOCKED cards
  const CHROMA_THRESHOLD = 35;
  const ALPHA_THRESHOLD = 0.12;
  const chromaticRects = [];
  const illegalChromatic = [];

  function clampRect(l, t, r, b) {
    const cl = Math.max(0, Math.min(vw, l));
    const ct = Math.max(0, Math.min(vh, t));
    const cr = Math.max(0, Math.min(vw, r));
    const cb = Math.max(0, Math.min(vh, b));
    if (cr <= cl || cb <= ct) return null;
    return { left: cl, top: ct, right: cr, bottom: cb };
  }

  function isInAllowedAccentCard(el) {
    const card = el.closest('[data-slot="bounty-card"]');
    if (!card) return false;
    const st = card.getAttribute('data-status');
    return st === 'READY_TO_MERGE' || st === 'GATE_BLOCKED';
  }

  function recordChromatic(el, rect, prop, val) {
    if (!rect) return;
    chromaticRects.push(rect);
    if (!isInAllowedAccentCard(el)) {
      illegalChromatic.push(`${el.tagName.toLowerCase()}[${prop}=${val}]`);
    }
  }

  const allNodes = Array.from(document.body.querySelectorAll('*'));
  for (const el of allNodes) {
    if (!isVisible(el)) continue;
    const cs = getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    const clamped = clampRect(rect.left, rect.top, rect.right, rect.bottom);
    if (!clamped) continue;

    // Background
    const bg = parseColor(cs.backgroundColor);
    if (bg && bg.a > ALPHA_THRESHOLD && bg.chroma > CHROMA_THRESHOLD) {
      recordChromatic(el, clamped, 'background', cs.backgroundColor);
    }

    // Borders (count only actual border strip area, not interior box)
    const sides = [
      ['borderTop', parseFloat(cs.borderTopWidth), cs.borderTopColor,
        () => clampRect(rect.left, rect.top, rect.right, rect.top + parseFloat(cs.borderTopWidth))],
      ['borderRight', parseFloat(cs.borderRightWidth), cs.borderRightColor,
        () => clampRect(rect.right - parseFloat(cs.borderRightWidth), rect.top, rect.right, rect.bottom)],
      ['borderBottom', parseFloat(cs.borderBottomWidth), cs.borderBottomColor,
        () => clampRect(rect.left, rect.bottom - parseFloat(cs.borderBottomWidth), rect.right, rect.bottom)],
      ['borderLeft', parseFloat(cs.borderLeftWidth), cs.borderLeftColor,
        () => clampRect(rect.left, rect.top, rect.left + parseFloat(cs.borderLeftWidth), rect.bottom)],
    ];
    for (const [name, width, colVal, makeStrip] of sides) {
      if (width > 0) {
        const bc = parseColor(colVal);
        if (bc && bc.a > ALPHA_THRESHOLD && bc.chroma > CHROMA_THRESHOLD) {
          recordChromatic(el, makeStrip(), name, colVal);
        }
      }
    }

    // Direct text color
    const fg = parseColor(cs.color);
    if (fg && fg.a > ALPHA_THRESHOLD && fg.chroma > CHROMA_THRESHOLD) {
      for (const child of el.childNodes) {
        if (child.nodeType === Node.TEXT_NODE && child.textContent && child.textContent.trim().length > 0) {
          const range = document.createRange();
          range.selectNodeContents(child);
          for (const tr of Array.from(range.getClientRects())) {
            recordChromatic(el, clampRect(tr.left, tr.top, tr.right, tr.bottom), 'color', cs.color);
          }
        }
      }
    }

    // SVG fill/stroke
    if (el instanceof SVGElement) {
      for (const prop of ['fill', 'stroke']) {
        const val = cs[prop];
        const sc = parseColor(val);
        if (sc && sc.a > ALPHA_THRESHOLD && sc.chroma > CHROMA_THRESHOLD) {
          recordChromatic(el, clamped, `svg-${prop}`, val);
        }
      }
    }
  }

  if (illegalChromatic.length > 0) {
    errors.push(
      `Chromatic accent found outside READY_TO_MERGE/GATE_BLOCKED cards (${illegalChromatic.length}): ${illegalChromatic.slice(0, 5).join(', ')}`
    );
  }

  // Deduplicated union area via 2px grid
  const step = 2;
  const cols = Math.ceil(vw / step);
  const rows = Math.ceil(vh / step);
  const grid = new Uint8Array(cols * rows);
  for (const r of chromaticRects) {
    const x0 = Math.max(0, Math.floor(r.left / step));
    const x1 = Math.min(cols - 1, Math.ceil(r.right / step) - 1);
    const y0 = Math.max(0, Math.floor(r.top / step));
    const y1 = Math.min(rows - 1, Math.ceil(r.bottom / step) - 1);
    for (let y = y0; y <= y1; y++) {
      const rowOff = y * cols;
      for (let x = x0; x <= x1; x++) {
        grid[rowOff + x] = 1;
      }
    }
  }
  let coloredCells = 0;
  for (let i = 0; i < grid.length; i++) {
    coloredCells += grid[i];
  }
  const chromaticRatio = (coloredCells * step * step) / (vw * vh);
  if ((mockState === 'empty' || mockState === 'running') && chromaticRatio > 0) {
    errors.push(`Expected 0% chromatic area on mockState=${mockState}, got ${(chromaticRatio * 100).toFixed(2)}%`);
  }
  if (chromaticRatio >= 0.05) {
    errors.push(`Chromatic accent area ${(chromaticRatio * 100).toFixed(2)}% >= 5% viewport budget`);
  }

  return {
    errors,
    cardCount: cards.length,
    buttonCount: btnRects.length,
    chromaticPct: Number((chromaticRatio * 100).toFixed(3)),
    scrollWidth: sw,
    innerWidth: vw,
  };
}
"""


DOM_ROUTE_AUDIT_JS = r"""
(expectedRoute) => {
  const errors = [];
  const vw = window.innerWidth;
  const sw = document.documentElement.scrollWidth;

  if (sw > vw) {
    errors.push(`Horizontal overflow on /${expectedRoute}: scrollWidth=${sw} > innerWidth=${vw}`);
  }

  const pathname = window.location.pathname;
  const expectedPath = `/${expectedRoute}`;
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

  const topbar = document.querySelector('[data-slot="topbar"]');
  if (!topbar || !isVisible(topbar)) {
    errors.push(`Missing visible [data-slot="topbar"] on /${expectedRoute}`);
  } else {
    for (const tabName of ['bounties', 'sessions', 'manage']) {
      const tabEl = topbar.querySelector(`[data-nav-tab="${tabName}"]`);
      if (!tabEl || !isVisible(tabEl)) {
        errors.push(`Missing visible [data-nav-tab="${tabName}"] on /${expectedRoute}`);
      }
    }
  }

  const bountyHall = document.querySelector('[data-slot="bounty-hall"]');
  if (bountyHall && isVisible(bountyHall)) {
    errors.push(`[data-slot="bounty-hall"] must not be mounted on /${expectedRoute}`);
  }

  const bodyText = (document.body.innerText || '').trim();
  if (bodyText.length < 20) {
    errors.push(`Route /${expectedRoute} rendered minimal/empty content (${bodyText.length} chars)`);
  }

  let routeRootFound = false;
  if (expectedRoute === 'sessions') {
    const wsRoot = document.querySelector('[data-slot="sessions-workspace"]');
    const canvasOrBoard = Array.from(
      document.querySelectorAll(
        '[data-slot="session-board"], [data-slot="spatial-canvas"], .session-board, .spatial-canvas, .react-flow'
      )
    ).find((el) => isVisible(el) && el.getBoundingClientRect().height >= 80);
    if (wsRoot && isVisible(wsRoot) && wsRoot.getBoundingClientRect().height >= 80 && canvasOrBoard) {
      routeRootFound = true;
    }
    if (!routeRootFound) {
      errors.push('Route /sessions did not mount visible [data-slot="sessions-workspace"] with SpatialCanvas/SessionBoard');
    }

    // M1 CSS cascade guard: .tp-topology-shell .ws-action-bar must keep var(--tp-module) background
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
        errors.push(
          `CSS cascade regression on .tp-topology-shell .ws-action-bar: background=${actualBg} !== --tp-module (${expectedBg})`
        );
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
    }
    if (!routeRootFound) {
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
    }
    if (!routeRootFound) {
      errors.push('Route /guide did not mount visible GuideView ([data-slot="guide-view"])');
    }
  }

  return {
    errors,
    pathname,
    search: window.location.search,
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
        lambda req, sink=failed_requests: sink.append(
            f"{req.method} {req.url} ({req.failure})"
        ),
    )
    page.on(
        "response",
        lambda resp, sink=failed_requests: sink.append(
            f"HTTP {resp.status} {resp.url}"
        )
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


def _wait_for_route_ready(page: Any, route_name: str) -> None:
    page.wait_for_selector('[data-slot="topbar"]', state="visible", timeout=10000)
    page.wait_for_function(
        "(expected) => window.location.pathname === expected",
        arg=f"/{route_name}",
        timeout=10000,
    )
    if route_name == "sessions":
        page.wait_for_selector(
            '[data-slot="sessions-workspace"], [data-slot="session-board"], '
            '[data-slot="spatial-canvas"], .sessions-workspace, .session-board, '
            '.spatial-canvas, .react-flow',
            state="visible",
            timeout=10000,
        )
        page.wait_for_timeout(350)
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


def _probe_secondary_routes(browser: Any, base_url: str, all_errors: List[str]) -> None:
    """Verify /sessions and /manage via both tab clicks and direct loads at both viewports."""
    for width, height in VIEWPORTS:
        # 1. Tab-click navigation flow starting from /?mockState=ready_race
        context, page, console_errors, page_errors, failed_requests = _new_monitored_page(
            browser, width, height
        )
        try:
            start_url = f"{base_url}/?mockState=ready_race"
            with page.expect_response(
                lambda resp: "/api/bounties" in resp.url,
                timeout=15000,
            ):
                page.goto(start_url, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector('[data-slot="topbar"]', state="visible", timeout=10000)
            page.wait_for_selector('[data-slot="bounty-card"]', state="visible", timeout=10000)
            _drain_monitored_errors(
                f"{width}x{height}:tab-start", console_errors, page_errors, failed_requests, all_errors
            )

            for route_name, tab_name in (("sessions", "sessions"), ("manage", "manage")):
                tag = f"{width}x{height}:/{route_name}:tab-click"
                try:
                    page.click(f'[data-slot="topbar"] [data-nav-tab="{tab_name}"]', timeout=5000)
                    _wait_for_route_ready(page, route_name)
                    audit: Dict[str, Any] = page.evaluate(DOM_ROUTE_AUDIT_JS, route_name)
                    for dom_err in audit.get("errors", []):
                        all_errors.append(f"[{tag}] {dom_err}")
                    print(
                        f"[ui_smoke_probe] {tag} overflow={audit.get('scrollWidth')}/{audit.get('innerWidth')} "
                        f"mounted={audit.get('routeRootFound')}",
                        flush=True,
                    )
                except Exception as exc:
                    all_errors.append(f"[{tag}] navigation/render error: {exc}")
                _drain_monitored_errors(tag, console_errors, page_errors, failed_requests, all_errors)

            # Verify switching back to Bounties tab cleanly restores /
            back_tag = f"{width}x{height}:/:tab-return"
            try:
                page.click('[data-slot="topbar"] [data-nav-tab="bounties"]', timeout=5000)
                page.wait_for_function("() => window.location.pathname === '/'", timeout=10000)
                page.wait_for_selector('[data-slot="bounty-hall"]', state="visible", timeout=10000)
            except Exception as exc:
                all_errors.append(f"[{back_tag}] return to / failed: {exc}")
            _drain_monitored_errors(back_tag, console_errors, page_errors, failed_requests, all_errors)
        finally:
            context.close()

        # 2. Direct-load SPA route verification for /sessions and /manage
        for route_name in ("sessions", "manage"):
            tag = f"{width}x{height}:/{route_name}:direct-load"
            context, page, console_errors, page_errors, failed_requests = _new_monitored_page(
                browser, width, height
            )
            try:
                direct_url = f"{base_url}/{route_name}?mockState=ready_race"
                resp = page.goto(direct_url, wait_until="domcontentloaded", timeout=15000)
                if resp is None or resp.status != 200:
                    code = None if resp is None else resp.status
                    all_errors.append(f"[{tag}] Direct load GET /{route_name} returned HTTP {code} (expected 200)")
                _wait_for_route_ready(page, route_name)
                audit = page.evaluate(DOM_ROUTE_AUDIT_JS, route_name)
                for dom_err in audit.get("errors", []):
                    all_errors.append(f"[{tag}] {dom_err}")
                print(
                    f"[ui_smoke_probe] {tag} overflow={audit.get('scrollWidth')}/{audit.get('innerWidth')} "
                    f"mounted={audit.get('routeRootFound')}",
                    flush=True,
                )
            except Exception as exc:
                all_errors.append(f"[{tag}] direct load error: {exc}")
            finally:
                _drain_monitored_errors(tag, console_errors, page_errors, failed_requests, all_errors)
                context.close()


def _probe_drawer_drilldown(browser: Any, base_url: str, all_errors: List[str]) -> None:
    """Verify Bounty drawer -> jump-session -> /sessions?worktree=... drill-down at 1440x900."""
    tag = "1440x900:drawer-drilldown"

    # Fetch baseline unfiltered mock snapshot session count to verify strict narrowing
    unfiltered_count = 0
    try:
        with urllib.request.urlopen(f"{base_url}/api/snapshot?mockState=ready_race", timeout=5.0) as resp:
            snap_payload = json.loads(resp.read().decode("utf-8"))
        unfiltered_count = len(snap_payload.get("sessions") or [])
    except Exception as exc:
        all_errors.append(f"[{tag}] Failed to fetch baseline /api/snapshot?mockState=ready_race: {exc}")
        return
    if unfiltered_count < 2:
        all_errors.append(
            f"[{tag}] Expected >= 2 unfiltered sessions in mockState=ready_race snapshot, got {unfiltered_count}"
        )

    context, page, console_errors, page_errors, failed_requests = _new_monitored_page(browser, 1440, 900)
    snapshot_urls: List[str] = []
    page.on(
        "request",
        lambda req, sink=snapshot_urls: sink.append(req.url) if "/api/snapshot" in req.url else None,
    )
    try:
        url = f"{base_url}/?mockState=ready_race"
        with page.expect_response(
            lambda resp: "/api/bounties" in resp.url,
            timeout=15000,
        ):
            page.goto(url, wait_until="domcontentloaded", timeout=15000)
        page.wait_for_selector('[data-slot="bounty-card"]', state="visible", timeout=10000)

        # Open the Bounty detail drawer via [data-action="open-drawer"] or card headline inspect
        open_trigger = page.locator('[data-action="open-drawer"]').first
        if open_trigger.count() > 0 and open_trigger.is_visible():
            open_trigger.click(timeout=5000)
        else:
            page.locator(
                '[data-slot="bounty-card"] .bh-card-headline, [data-slot="bounty-card"] [data-action="inspect"]'
            ).first.click(timeout=5000)

        page.wait_for_selector('[data-slot="bounty-drawer"]', state="visible", timeout=10000)

        jump_btn = page.locator('[data-slot="bounty-drawer"] [data-action="jump-session"]').first
        jump_btn.wait_for(state="visible", timeout=10000)
        try:
            page.wait_for_function(
                "() => { const b = document.querySelector('[data-slot=\"bounty-drawer\"] [data-action=\"jump-session\"]'); return Boolean(b && !b.disabled); }",
                timeout=5000,
            )
        except Exception as wait_exc:
            all_errors.append(
                f"[{tag}] [data-action=\"jump-session\"] remained disabled inside [data-slot=\"bounty-drawer\"]: {wait_exc}"
            )
        if jump_btn.is_enabled():
            snapshot_urls.clear()
            jump_btn.click(timeout=5000)
            page.wait_for_function(
                "() => window.location.pathname === '/sessions'",
                timeout=10000,
            )
            _wait_for_route_ready(page, "sessions")

            parsed = urllib.parse.urlparse(page.url)
            query_params = urllib.parse.parse_qs(parsed.query)
            worktree_vals = query_params.get("worktree", [])
            bounty_vals = query_params.get("bounty", [])
            worktree_val = worktree_vals[0].strip() if worktree_vals else ""
            bounty_id = (
                bounty_vals[0].strip()
                if bounty_vals and bounty_vals[0].strip()
                else Path(worktree_val).name
            )
            if parsed.path != "/sessions":
                all_errors.append(f"[{tag}] Expected jump URL path '/sessions', got '{parsed.path}'")
            if not worktree_val:
                all_errors.append(
                    f"[{tag}] Expected non-empty 'worktree=' query parameter after jump-session, got URL: {page.url}"
                )

            # M2 guard: /api/snapshot request must forward mockState=ready_race when present in URL
            if not any("mockState=ready_race" in req_url for req_url in snapshot_urls):
                all_errors.append(
                    f"[{tag}] /sessions did not forward mockState=ready_race to /api/snapshot (observed: {snapshot_urls})"
                )

            filter_el = page.locator('[data-slot="worktree-filter"]').first
            try:
                filter_el.wait_for(state="visible", timeout=5000)
                page.wait_for_function(
                    "() => { const el = document.querySelector('.bh-worktree-filter-count'); return Boolean(el) && !el.textContent.includes('Loading'); }",
                    timeout=10000,
                )
            except Exception as exc:
                all_errors.append(
                    f"[{tag}] Missing settled [data-slot=\"worktree-filter\"] after jump to {page.url}: {exc}"
                )

            # M3 guard: filtered session count >= 1 and < unfiltered, options match bounty_id, count text matches
            filter_check: Dict[str, Any] = page.evaluate(
                """() => {
                  const opts = Array.from(document.querySelectorAll('.bh-session-picker option')).map((o) => ({
                    value: (o.value || '').trim(),
                    text: (o.textContent || '').trim(),
                  }));
                  const countEl = document.querySelector('.bh-worktree-filter-count');
                  const countText = countEl ? (countEl.textContent || '').trim() : '';
                  const actionBar = document.querySelector('.tp-topology-shell .ws-action-bar');
                  const actionBarVisible = Boolean(
                    actionBar &&
                    getComputedStyle(actionBar).display !== 'none' &&
                    getComputedStyle(actionBar).visibility !== 'hidden' &&
                    actionBar.getBoundingClientRect().height > 10
                  );
                  return { opts, countText, actionBarVisible };
                }"""
            )
            opts: List[Dict[str, str]] = filter_check.get("opts") or []
            filtered_count = len(opts)
            count_text = str(filter_check.get("countText") or "")
            expected_count_text = f"{filtered_count} {'session' if filtered_count == 1 else 'sessions'}"

            if filtered_count < 1:
                all_errors.append(
                    f"[{tag}] Filtered session count is 0 (expected >= 1 matching '{bounty_id}')"
                )
            if unfiltered_count >= 2 and filtered_count >= unfiltered_count:
                all_errors.append(
                    f"[{tag}] Worktree filter did not narrow sessions: filtered={filtered_count} vs unfiltered={unfiltered_count}"
                )
            if count_text != expected_count_text:
                all_errors.append(
                    f"[{tag}] Filter count text mismatch: got {count_text!r}, expected {expected_count_text!r}"
                )
            if bounty_id:
                bid_lower = bounty_id.lower()
                for opt in opts:
                    combined = f"{opt.get('value', '')} {opt.get('text', '')}".lower()
                    if bid_lower not in combined:
                        all_errors.append(
                            f"[{tag}] Filtered .bh-session-picker option {opt!r} does not contain bounty id {bounty_id!r}"
                        )
            if not filter_check.get("actionBarVisible"):
                all_errors.append(
                    f"[{tag}] Expected visible .tp-topology-shell .ws-action-bar on focused filtered worktree"
                )

            audit: Dict[str, Any] = page.evaluate(DOM_ROUTE_AUDIT_JS, "sessions")
            for dom_err in audit.get("errors", []):
                all_errors.append(f"[{tag}] {dom_err}")

            # Verify Clear filter restores full unfiltered session count
            clear_btn = page.locator('[data-action="clear-worktree-filter"]').first
            if clear_btn.count() > 0 and clear_btn.is_visible():
                clear_btn.click(timeout=5000)
                page.wait_for_selector('[data-slot="worktree-filter"]', state="detached", timeout=5000)
                restored_count = int(
                    page.evaluate("() => document.querySelectorAll('.bh-session-picker option').length")
                )
                if restored_count != unfiltered_count:
                    all_errors.append(
                        f"[{tag}] Clear filter restored {restored_count} sessions, expected {unfiltered_count}"
                    )

            print(
                f"[ui_smoke_probe] {tag} jumped={parsed.path}?worktree={worktree_val} "
                f"filtered={filtered_count}/{unfiltered_count} count={count_text!r} "
                f"overflow={audit.get('scrollWidth')}/{audit.get('innerWidth')}",
                flush=True,
            )
    except Exception as exc:
        all_errors.append(f"[{tag}] drill-down test failed: {exc}")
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


def _seed_live_sqlite_workspace(repo_root: Path, tmp_repo: Path, tmp_lens_home: Path) -> str:
    """Create a fresh isolated git repo and seed realistic SQLite WAL bounties via BountyLedger."""
    tmp_repo.mkdir(parents=True, exist_ok=True)
    _run_git(tmp_repo, "init")
    _run_git(tmp_repo, "checkout", "-B", "main")
    _run_git(tmp_repo, "config", "user.name", "Agent Lens Smoke")
    _run_git(tmp_repo, "config", "user.email", "smoke@example.invalid")

    (tmp_repo / "README.md").write_text("# Live Smoke Demo\n\nBaseline content.\n", encoding="utf-8")
    (tmp_repo / "AGENTS.md").write_text("# Demo Rules\n\nKeep changes minimal.\n", encoding="utf-8")
    manifest_dir = tmp_repo / ".harness"
    manifest_dir.mkdir(parents=True, exist_ok=True)
    (manifest_dir / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "base_branch": "main",
                "protected_paths": [".harness/manifest.json"],
                "deliver_gate_cmd": "true",
                "spike_smoke_cmd": "true",
                "runner_cmd": "true",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    _run_git(tmp_repo, "add", ".")
    _run_git(tmp_repo, "commit", "-m", "chore: initial smoke repo")
    init_sha = _run_git(tmp_repo, "rev-parse", "HEAD")

    # Baseline merged bounty commit on main
    (tmp_repo / "README.md").write_text(
        "# Live Smoke Demo\n\nBaseline content.\nMerged baseline line.\n",
        encoding="utf-8",
    )
    _run_git(tmp_repo, "add", "README.md")
    _run_git(tmp_repo, "commit", "-m", "feat: merged baseline bounty")
    merge_sha = _run_git(tmp_repo, "rev-parse", "HEAD")

    # Feature branch commit for READY_TO_MERGE bounty diff inspection
    ready_id = "bty-live-ready"
    ready_branch = f"bounty/deliver/{ready_id}"
    _run_git(tmp_repo, "checkout", "-b", ready_branch, merge_sha)
    (tmp_repo / "README.md").write_text(
        "# Live Smoke Demo\n\nBaseline content.\nMerged baseline line.\nLive SQLite smoke diff line.\n",
        encoding="utf-8",
    )
    _run_git(tmp_repo, "add", "README.md")
    _run_git(tmp_repo, "commit", "-m", "feat: live sqlite ready bounty")
    head_sha = _run_git(tmp_repo, "rev-parse", "HEAD")
    _run_git(tmp_repo, "checkout", "main")

    repo_root_str = str(repo_root)
    if repo_root_str not in sys.path:
        sys.path.insert(0, repo_root_str)

    from lens_data.bounty.ledger import BountyLedger  # noqa: WPS433
    from lens_data.bounty.models import compute_repo_hash, resolve_repo_root  # noqa: WPS433

    resolved_tmp_repo = resolve_repo_root(tmp_repo)
    repo_hash = compute_repo_hash(resolved_tmp_repo)
    ledger = BountyLedger(tmp_lens_home)

    if not ledger.db_path.is_file():
        raise RuntimeError(f"Expected seeded SQLite ledger at {ledger.db_path}")
    with sqlite3.connect(str(ledger.db_path)) as conn:
        journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
    if journal_mode != "wal":
        raise RuntimeError(f"Expected SQLite WAL journal_mode, got {journal_mode!r}")

    ready_report = {
        "schemaVersion": 1,
        "passed": True,
        "stage": "deliver_gate",
        "exitCode": 0,
        "durationMs": 420,
        "reason": "All deliver checks passed",
        "timestamp": "2026-12-03T09:10:00Z",
    }
    ready_report_json = json.dumps(ready_report)
    ledger.create_bounty(
        repo_hash=repo_hash,
        repo_path=str(resolved_tmp_repo),
        bounty_id=ready_id,
        bounty_file=str(tmp_lens_home / "specs" / f"{ready_id}.bounty.md"),
        title="Verify live SQLite drawer inspection",
        mode="deliver",
        status="READY_TO_MERGE",
        strikes=1,
        max_strikes=2,
        branch_name=ready_branch,
        worktree_path="",
        base_commit=merge_sha,
        head_commit=head_sha,
        summary_line="Gate passed after 1 strike",
        objective="Verify live SQLite WAL bounty inspection and diff rendering.",
        hard_invariants=("Zero horizontal overflow", "Zero raw telemetry on card"),
    )
    ledger.update_bounty(
        repo_hash,
        ready_id,
        last_gate_report_json=ready_report_json,
        ready_at="2026-12-03T09:10:00.000000Z",
    )
    ledger.record_gate_run(
        repo_hash=repo_hash,
        bounty_id=ready_id,
        strike=1,
        stage="deliver_gate",
        command="./.harness/merge_gate.sh",
        exit_code=0,
        passed=True,
        reason="All deliver checks passed",
        duration_ms=420,
        diagnostics="Gate succeeded cleanly",
        raw_stdout="live-gate-stdout: PASS\n0 violations\n",
        raw_stderr="",
        stack_trace="",
        transcript="[strike 1] live sqlite gate passed",
        report_json=ready_report_json,
        created_at="2026-12-03T09:10:00.000000Z",
    )

    ledger.create_bounty(
        repo_hash=repo_hash,
        repo_path=str(resolved_tmp_repo),
        bounty_id="bty-live-explore",
        bounty_file=str(tmp_lens_home / "specs" / "bty-live-explore.bounty.md"),
        title="Explore telemetry spike",
        mode="explore",
        status="AWAITING_TRIAGE",
        strikes=0,
        max_strikes=1,
        branch_name="bounty/explore/bty-live-explore",
        worktree_path="",
        base_commit=merge_sha,
        head_commit=merge_sha,
        summary_line="Explore spike awaiting triage",
        objective="Prototype read-only telemetry summary.",
        hard_invariants=("Never merge explore bounties",),
    )
    ledger.update_bounty(
        repo_hash,
        "bty-live-explore",
        ready_at="2026-12-03T09:08:00.000000Z",
    )

    blocked_report = {
        "schemaVersion": 1,
        "passed": False,
        "stage": "deliver_gate",
        "exitCode": 1,
        "durationMs": 510,
        "reason": "Contract invariant mismatch",
        "timestamp": "2026-12-03T09:05:00Z",
    }
    blocked_report_json = json.dumps(blocked_report)
    ledger.create_bounty(
        repo_hash=repo_hash,
        repo_path=str(resolved_tmp_repo),
        bounty_id="bty-live-blocked",
        bounty_file=str(tmp_lens_home / "specs" / "bty-live-blocked.bounty.md"),
        title="Blocked contract check",
        mode="deliver",
        status="GATE_BLOCKED",
        strikes=2,
        max_strikes=2,
        branch_name="bounty/deliver/bty-live-blocked",
        worktree_path="",
        base_commit=merge_sha,
        head_commit=merge_sha,
        summary_line="Blocked on merge gate contract check",
        objective="Validate blocked card rendering and drawer diagnostics.",
        hard_invariants=("Fail closed on gate error",),
    )
    ledger.update_bounty(
        repo_hash,
        "bty-live-blocked",
        last_gate_report_json=blocked_report_json,
        ready_at="2026-12-03T09:05:00.000000Z",
    )
    ledger.record_gate_run(
        repo_hash=repo_hash,
        bounty_id="bty-live-blocked",
        strike=2,
        stage="deliver_gate",
        command="./.harness/merge_gate.sh",
        exit_code=1,
        passed=False,
        reason="Contract invariant mismatch",
        duration_ms=510,
        diagnostics="Contract check exited 1",
        raw_stdout="live-blocked-stdout: FAIL\n",
        raw_stderr="Contract invariant mismatch\n",
        stack_trace="",
        transcript="[strike 2] gate blocked",
        report_json=blocked_report_json,
        created_at="2026-12-03T09:05:00.000000Z",
    )

    ledger.create_bounty(
        repo_hash=repo_hash,
        repo_path=str(resolved_tmp_repo),
        bounty_id="bty-live-merged",
        bounty_file=str(tmp_lens_home / "specs" / "bty-live-merged.bounty.md"),
        title="Baseline merged bounty",
        mode="deliver",
        status="MERGED",
        strikes=0,
        max_strikes=2,
        branch_name="bounty/deliver/bty-live-merged",
        worktree_path="",
        base_commit=init_sha,
        head_commit=merge_sha,
        summary_line=f"Merged {merge_sha[:8]}",
        objective="Land baseline live SQLite fixture.",
        hard_invariants=("Linear merge history",),
    )
    ledger.update_bounty(
        repo_hash,
        "bty-live-merged",
        merge_commit_sha=merge_sha,
        ready_at="2026-12-03T09:00:00.000000Z",
        decided_at="2026-12-03T09:01:30.000000Z",
    )

    return ready_id


def _start_live_server(
    repo_root: Path,
    tmp_repo: Path,
    tmp_lens_home: Path,
    tmp_user_home: Path,
    tmp_root: Path,
) -> Tuple[subprocess.Popen[str], int, List[str]]:
    """Boot `python3 -m lens_data.bounty serve` without --mock-only against isolated temp dirs."""
    env = os.environ.copy()
    env["AGENT_LENS_HOME"] = str(tmp_lens_home)
    env["PYTHONUNBUFFERED"] = "1"
    existing_pypath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{existing_pypath}" if existing_pypath else str(repo_root)

    cmd = [
        sys.executable,
        "-m",
        "lens_data.bounty",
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

    reader_thread = threading.Thread(target=_reader, daemon=True)
    reader_thread.start()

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
        raise RuntimeError(f"Failed to determine bound port for live SQLite server. Output:\n{tail}")

    health_url = f"http://127.0.0.1:{bound_port}/api/bounties"
    ready = False
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=2.0) as resp:
                if resp.status == 200:
                    payload = json.loads(resp.read().decode("utf-8"))
                    if payload.get("ok") is True and payload.get("mockState") is None:
                        ready = True
                        break
        except (urllib.error.URLError, OSError, ValueError):
            time.sleep(0.15)

    if not ready:
        _stop_process(proc)
        tail = "\n".join(collected_lines[-40:])
        raise RuntimeError(f"Live SQLite server on port {bound_port} did not become ready. Output:\n{tail}")

    return proc, bound_port, collected_lines


def _seed_live_human_session(tmp_user_home: Path, tmp_repo: Path) -> None:
    """Seed one minimal human transcript so /sessions mounts live telemetry in isolated home."""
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
            "content": "<USER_REQUEST>Inspect live SQLite smoke repo</USER_REQUEST>",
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


def _probe_live_sqlite_stack(repo_root: Path, all_errors: List[str]) -> None:
    """Boot real SQLite WAL bounty server without --mock-only and verify /, drawer, /sessions, /manage."""
    with tempfile.TemporaryDirectory(prefix="agent-lens-live-sqlite-smoke-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        tmp_repo = tmp_root / "demo-repo"
        tmp_lens_home = tmp_root / "agent-lens-home"
        tmp_user_home = tmp_root / "fake-home"
        tmp_user_home.mkdir(parents=True, exist_ok=True)

        inspect_id = _seed_live_sqlite_workspace(repo_root, tmp_repo, tmp_lens_home)
        _seed_live_human_session(tmp_user_home, tmp_repo)
        proc, port, _logs = _start_live_server(repo_root, tmp_repo, tmp_lens_home, tmp_user_home, tmp_root)
        base_url = f"http://127.0.0.1:{port}"
        try:
            # Verify live /api/bounties list payload contract (no mockState, no raw telemetry)
            try:
                with urllib.request.urlopen(f"{base_url}/api/bounties", timeout=5.0) as resp:
                    list_payload = json.loads(resp.read().decode("utf-8"))
                if list_payload.get("ok") is not True:
                    all_errors.append("[live-sqlite] GET /api/bounties did not return ok=True")
                if list_payload.get("mockState") is not None:
                    all_errors.append(
                        f"[live-sqlite] Expected mockState=None on live server, got {list_payload.get('mockState')!r}"
                    )
                live_bounties = list_payload.get("bounties") or []
                if len(live_bounties) < 4:
                    all_errors.append(
                        f"[live-sqlite] Expected >= 4 seeded bounties from ledger.db, got {len(live_bounties)}"
                    )
                for item in live_bounties:
                    for field in FORBIDDEN_RAW_FIELDS:
                        if field in item:
                            all_errors.append(
                                f"[live-sqlite] Bounty {item.get('id')} leaked raw field '{field}' in /api/bounties"
                            )
            except Exception as exc:
                all_errors.append(f"[live-sqlite] Failed /api/bounties verification: {exc}")

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    for width, height in VIEWPORTS:
                        tag = f"live:{width}x{height}"
                        context, page, console_errors, page_errors, failed_requests = _new_monitored_page(
                            browser, width, height
                        )
                        try:
                            # 1. Visit /tasks against live SQLite ledger
                            with page.expect_response(
                                lambda resp: "/api/bounties" in resp.url and "/inspect" not in resp.url,
                                timeout=15000,
                            ) as list_resp_info:
                                page.goto(f"{base_url}/tasks", wait_until="domcontentloaded", timeout=15000)
                            if list_resp_info.value.status != 200:
                                all_errors.append(
                                    f"[{tag}] GET /api/bounties returned HTTP {list_resp_info.value.status}"
                                )
                            page.wait_for_selector('[data-slot="topbar"]', state="visible", timeout=10000)
                            page.wait_for_selector('[data-slot="bounty-hall"]', state="visible", timeout=10000)
                            page.wait_for_selector('[data-slot="bounty-card"]', state="visible", timeout=10000)

                            audit: Dict[str, Any] = page.evaluate(DOM_AUDIT_JS, "live")
                            for dom_err in audit.get("errors", []):
                                all_errors.append(f"[{tag}] {dom_err}")
                            print(
                                f"[ui_smoke_probe] {tag} cards={audit.get('cardCount')} "
                                f"btns={audit.get('buttonCount')} chroma={audit.get('chromaticPct')}% "
                                f"overflow={audit.get('scrollWidth')}/{audit.get('innerWidth')}",
                                flush=True,
                            )
                            _drain_monitored_errors(
                                tag, console_errors, page_errors, failed_requests, all_errors
                            )

                            # 2. Open BountyLogDrawer and verify /api/bounties/<id>/inspect
                            drawer_tag = f"{tag}:drawer"
                            try:
                                card_sel = f'[data-slot="bounty-card"][data-bounty-id="{inspect_id}"]'
                                trigger = page.locator(
                                    f'{card_sel} .bh-card-headline, {card_sel} [data-action="inspect"]'
                                ).first
                                if trigger.count() == 0:
                                    trigger = page.locator(
                                        '[data-slot="bounty-card"] .bh-card-headline, [data-action="open-drawer"]'
                                    ).first
                                with page.expect_response(
                                    lambda resp: f"/api/bounties/{inspect_id}/inspect" in resp.url,
                                    timeout=15000,
                                ) as inspect_resp_info:
                                    trigger.click(timeout=5000)
                                if inspect_resp_info.value.status != 200:
                                    all_errors.append(
                                        f"[{drawer_tag}] GET /api/bounties/{inspect_id}/inspect returned "
                                        f"HTTP {inspect_resp_info.value.status}"
                                    )
                                page.wait_for_selector('[data-slot="bounty-drawer"]', state="visible", timeout=10000)
                                page.wait_for_function(
                                    """() => {
                                      const d = document.querySelector('[data-slot="bounty-drawer"]');
                                      if (!d) return false;
                                      const txt = d.innerText || '';
                                      return !txt.includes('Loading inspect data...');
                                    }""",
                                    timeout=10000,
                                )
                                drawer_check: Dict[str, Any] = page.evaluate(
                                    """() => {
                                      const d = document.querySelector('[data-slot="bounty-drawer"]');
                                      const text = d ? (d.innerText || '') : '';
                                      const alertEl = d ? d.querySelector('[role="alert"]') : null;
                                      return {
                                        text,
                                        alertText: alertEl ? (alertEl.innerText || '').trim() : '',
                                        scrollWidth: document.documentElement.scrollWidth,
                                        innerWidth: window.innerWidth,
                                      };
                                    }"""
                                )
                                if drawer_check.get("alertText"):
                                    all_errors.append(
                                        f"[{drawer_tag}] Drawer rendered error alert: {drawer_check['alertText']}"
                                    )
                                if "Verify live SQLite WAL bounty inspection" not in str(drawer_check.get("text") or ""):
                                    all_errors.append(
                                        f"[{drawer_tag}] Drawer did not render seeded objective for {inspect_id}"
                                    )
                                if int(drawer_check.get("scrollWidth", 0)) > int(drawer_check.get("innerWidth", 0)):
                                    all_errors.append(
                                        f"[{drawer_tag}] Horizontal overflow with drawer open: "
                                        f"{drawer_check['scrollWidth']} > {drawer_check['innerWidth']}"
                                    )

                                if width == 1440:
                                    page.click('[data-slot="bounty-drawer"] [data-drawer-tab="diff"]', timeout=5000)
                                    diff_text = page.locator('[data-slot="bounty-drawer"]').inner_text(timeout=5000)
                                    if "Live SQLite smoke diff line." not in diff_text:
                                        all_errors.append(
                                            f"[{drawer_tag}] Diff tab did not render live git diff for {inspect_id}"
                                        )
                                    page.click('[data-slot="bounty-drawer"] [data-drawer-tab="logs"]', timeout=5000)
                                    logs_text = page.locator('[data-slot="bounty-drawer"]').inner_text(timeout=5000)
                                    if "live-gate-stdout: PASS" not in logs_text:
                                        all_errors.append(
                                            f"[{drawer_tag}] Raw Logs tab did not render seeded stdout for {inspect_id}"
                                        )

                                page.keyboard.press("Escape")
                                page.wait_for_selector('[data-slot="bounty-drawer"]', state="detached", timeout=5000)
                                print(
                                    f"[ui_smoke_probe] {drawer_tag} inspect={inspect_id} "
                                    f"overflow={drawer_check.get('scrollWidth')}/{drawer_check.get('innerWidth')}",
                                    flush=True,
                                )
                            except Exception as exc:
                                all_errors.append(f"[{drawer_tag}] BountyLogDrawer probe failed: {exc}")
                            _drain_monitored_errors(
                                drawer_tag, console_errors, page_errors, failed_requests, all_errors
                            )

                            # 3. Verify /sessions and /manage via topbar tab clicks on live server
                            for route_name in ("sessions", "manage"):
                                route_tag = f"{tag}:/{route_name}:tab-click"
                                try:
                                    page.click(f'[data-slot="topbar"] [data-nav-tab="{route_name}"]', timeout=5000)
                                    _wait_for_route_ready(page, route_name)
                                    route_audit: Dict[str, Any] = page.evaluate(DOM_ROUTE_AUDIT_JS, route_name)
                                    for dom_err in route_audit.get("errors", []):
                                        all_errors.append(f"[{route_tag}] {dom_err}")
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

                        # 4. Verify direct-load /sessions and /manage on live server
                        for route_name in ("sessions", "manage"):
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
                                direct_audit: Dict[str, Any] = d_page.evaluate(DOM_ROUTE_AUDIT_JS, route_name)
                                for dom_err in direct_audit.get("errors", []):
                                    all_errors.append(f"[{direct_tag}] {dom_err}")
                                print(
                                    f"[ui_smoke_probe] {direct_tag} "
                                    f"overflow={direct_audit.get('scrollWidth')}/{direct_audit.get('innerWidth')} "
                                    f"mounted={direct_audit.get('routeRootFound')}",
                                    flush=True,
                                )
                            except Exception as exc:
                                all_errors.append(f"[{direct_tag}] direct load error: {exc}")
                            finally:
                                _drain_monitored_errors(
                                    direct_tag, d_console, d_page_err, d_req, all_errors
                                )
                                d_ctx.close()
                finally:
                    browser.close()
        finally:
            _stop_process(proc)

        if not (tmp_lens_home / "ledger.db").is_file():
            all_errors.append(f"[live-sqlite] Expected active SQLite WAL ledger at {tmp_lens_home / 'ledger.db'}")

    if (repo_root / "ledger.db").exists():
        all_errors.append(f"Host isolation violated after live SQLite smoke: {repo_root / 'ledger.db'} exists inside repo")


BILINGUAL_PLACEHOLDER_RE = re.compile(r"\{[a-zA-Z0-9_]+\}")


def _check_unreplaced_placeholders(page: Any, tag: str, all_errors: List[str]) -> None:
    body_text = str(page.evaluate("() => (document.body && document.body.innerText) || ''") or "")
    matches = sorted(set(BILINGUAL_PLACEHOLDER_RE.findall(body_text)))
    if matches:
        all_errors.append(f"[{tag}] Unreplaced placeholder tokens in DOM text: {matches[:8]}")


def _probe_bilingual_zh_cn(browser: Any, base_url: str, all_errors: List[str]) -> None:
    """Verify zh-CN dual-viewport layout, zero placeholder leaks, and reactive EN<->zh-CN state preservation."""
    for width, height in VIEWPORTS:
        # 1. Direct-load zh-CN on /, /sessions, /manage, /guide
        for route_name, path in (
            ("bounties", "/?mockState=ready_race&lang=zh-CN"),
            ("sessions", "/sessions?mockState=ready_race&lang=zh-CN"),
            ("manage", "/manage?mockState=ready_race&lang=zh-CN"),
            ("guide", "/guide?mockState=ready_race&lang=zh-CN"),
        ):
            tag = f"{width}x{height}:zh-CN:/{route_name}"
            context, page, console_errors, page_errors, failed_requests = _new_monitored_page(
                browser, width, height
            )
            try:
                resp = page.goto(f"{base_url}{path}", wait_until="domcontentloaded", timeout=15000)
                if resp is None or resp.status != 200:
                    code = None if resp is None else resp.status
                    all_errors.append(f"[{tag}] GET {path} returned HTTP {code} (expected 200)")
                if route_name == "bounties":
                    page.wait_for_selector('[data-slot="topbar"]', state="visible", timeout=10000)
                    page.wait_for_selector('[data-slot="bounty-hall"]', state="visible", timeout=10000)
                    page.wait_for_selector('[data-slot="bounty-card"]', state="visible", timeout=10000)
                    audit: Dict[str, Any] = page.evaluate(DOM_AUDIT_JS, "ready_race")
                else:
                    _wait_for_route_ready(page, route_name)
                    audit = page.evaluate(DOM_ROUTE_AUDIT_JS, route_name)

                doc_lang = str(page.evaluate("() => document.documentElement.lang || ''") or "")
                if doc_lang != "zh-CN":
                    all_errors.append(f"[{tag}] Expected document.documentElement.lang === 'zh-CN', got {doc_lang!r}")

                for dom_err in audit.get("errors", []):
                    all_errors.append(f"[{tag}] {dom_err}")
                _check_unreplaced_placeholders(page, tag, all_errors)
                print(
                    f"[ui_smoke_probe] {tag} lang={doc_lang} "
                    f"overflow={audit.get('scrollWidth')}/{audit.get('innerWidth')}",
                    flush=True,
                )
            except Exception as exc:
                all_errors.append(f"[{tag}] zh-CN route probe failed: {exc}")
            finally:
                _drain_monitored_errors(tag, console_errors, page_errors, failed_requests, all_errors)
                context.close()

    # 2. Verify EN primary view has zero unreplaced placeholder tokens + reactive EN <-> zh-CN state preservation
    tag = "1440x900:bilingual-reactive"
    context, page, console_errors, page_errors, failed_requests = _new_monitored_page(browser, 1440, 900)
    try:
        page.goto(f"{base_url}/?mockState=ready_race&lang=en", wait_until="domcontentloaded", timeout=15000)
        page.wait_for_selector('[data-slot="bounty-card"]', state="visible", timeout=10000)
        _check_unreplaced_placeholders(page, "1440x900:en:ready_race", all_errors)

        page.goto(f"{base_url}/?mockState=empty&lang=en", wait_until="domcontentloaded", timeout=15000)
        page.wait_for_selector('[data-slot="topbar"]', state="visible", timeout=10000)
        page.click('[data-action="new-bounty"]', timeout=5000)
        textarea = page.locator('[role="dialog"] textarea, .bh-modal textarea').first
        textarea.wait_for(state="visible", timeout=5000)
        sentinel = "Preserve reactive modal draft across locale toggles"
        textarea.fill(sentinel)

        page.click('[data-locale-btn="zh-CN"]', timeout=5000)
        page.wait_for_function("() => document.documentElement.lang === 'zh-CN'", timeout=5000)
        if not page.locator('[role="dialog"]').first.is_visible():
            all_errors.append(f"[{tag}] Switching EN -> zh-CN closed or unmounted the open New Task modal")
        else:
            val_zh = textarea.input_value(timeout=5000)
            if val_zh != sentinel:
                all_errors.append(f"[{tag}] Switching EN -> zh-CN lost textarea draft: got {val_zh!r}")
        _check_unreplaced_placeholders(page, f"{tag}:zh-CN-modal", all_errors)

        page.click('[data-locale-btn="en"]', timeout=5000)
        page.wait_for_function("() => document.documentElement.lang === 'en'", timeout=5000)
        if not page.locator('[role="dialog"]').first.is_visible():
            all_errors.append(f"[{tag}] Switching zh-CN -> EN closed or unmounted the open New Task modal")
        else:
            val_en = textarea.input_value(timeout=5000)
            if val_en != sentinel:
                all_errors.append(f"[{tag}] Switching zh-CN -> EN lost textarea draft: got {val_en!r}")
        print(f"[ui_smoke_probe] {tag} modal_draft_preserved=true", flush=True)
    except Exception as exc:
        all_errors.append(f"[{tag}] reactive locale switch probe failed: {exc}")
    finally:
        _drain_monitored_errors(tag, console_errors, page_errors, failed_requests, all_errors)
        context.close()


def run_probe(repo_root: Path, force_build: bool = False, skip_build: bool = False) -> int:
    if not skip_build and _needs_build(repo_root, force_build):
        print(f"[ui_smoke_probe] Building frontend in {repo_root / 'web'} ...", flush=True)
        _build_frontend(repo_root)

    _verify_projection_contract(repo_root)
    print("[ui_smoke_probe] toBountyCardSummary contract OK (<= 5 keys, zero raw telemetry)", flush=True)

    all_errors: List[str] = []
    with tempfile.TemporaryDirectory(prefix="agent-lens-ui-smoke-") as tmp_dir:
        tmp_home = Path(tmp_dir)
        proc, port, _logs = _start_mock_server(repo_root, tmp_home)
        base_url = f"http://127.0.0.1:{port}"
        try:
            api_errors = _check_api_list_payloads(base_url)
            all_errors.extend(api_errors)

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    for width, height in VIEWPORTS:
                        for state in MOCK_STATES:
                            tag = f"{width}x{height}:{state}"
                            context, page, console_errors, page_errors, failed_requests = _new_monitored_page(
                                browser, width, height
                            )
                            try:
                                url = f"{base_url}/?mockState={state}"
                                with page.expect_response(
                                    lambda resp: "/api/bounties" in resp.url,
                                    timeout=15000,
                                ):
                                    page.goto(url, wait_until="domcontentloaded", timeout=15000)
                                page.wait_for_selector('[data-slot="topbar"]', state="visible", timeout=10000)
                                page.wait_for_selector('[data-slot="bounty-hall"]', state="visible", timeout=10000)
                                if state != "empty":
                                    page.wait_for_selector('[data-slot="bounty-card"]', state="visible", timeout=10000)
                                else:
                                    page.wait_for_timeout(250)

                                audit: Dict[str, Any] = page.evaluate(DOM_AUDIT_JS, state)
                                _drain_monitored_errors(
                                    tag, console_errors, page_errors, failed_requests, all_errors
                                )
                                for dom_err in audit.get("errors", []):
                                    all_errors.append(f"[{tag}] {dom_err}")

                                print(
                                    f"[ui_smoke_probe] {tag} cards={audit.get('cardCount')} "
                                    f"btns={audit.get('buttonCount')} chroma={audit.get('chromaticPct')}% "
                                    f"overflow={audit.get('scrollWidth')}/{audit.get('innerWidth')}",
                                    flush=True,
                                )

                                # Regression guard (#12): verify New Bounty modal form body does not collapse
                                if width == 1440 and state == "empty":
                                    page.click('[data-action="new-bounty"]')
                                    textarea = page.locator('[role="dialog"] textarea, .bh-modal textarea').first
                                    textarea.wait_for(state="visible", timeout=5000)
                                    box = textarea.bounding_box()
                                    if not box or box["height"] < 48:
                                        h = 0.0 if not box else box["height"]
                                        all_errors.append(
                                            f"[{tag}] New Bounty modal textarea collapsed: height={h:.1f}px (< 48px)"
                                        )
                                    page.keyboard.press("Escape")
                                    page.wait_for_timeout(150)
                            finally:
                                context.close()

                    # Secondary routes (/sessions & /manage via tab click + direct load, 2 viewports)
                    _probe_secondary_routes(browser, base_url, all_errors)

                    # Drawer drill-down jump test (/?mockState=ready_race -> drawer -> /sessions?worktree=...)
                    _probe_drawer_drilldown(browser, base_url, all_errors)

                    # Bilingual zh-CN dual-viewport & reactive locale-switch state preservation
                    _probe_bilingual_zh_cn(browser, base_url, all_errors)
                finally:
                    browser.close()
        finally:
            _stop_process(proc)

        # Probe isolation assertion: mock-only mode must NEVER create ledger.db
        if (tmp_home / "ledger.db").exists():
            all_errors.append(f"Probe isolation violated: {tmp_home / 'ledger.db'} was created in --mock-only mode")
        if (repo_root / "ledger.db").exists():
            all_errors.append(f"Host isolation violated: {repo_root / 'ledger.db'} exists inside repo")

    # Live-stack SQLite WAL smoke (without --mock-only, isolated temp git repo + temp AGENT_LENS_HOME)
    _probe_live_sqlite_stack(repo_root, all_errors)

    if all_errors:
        print(f"[ui_smoke_probe] FAILED with {len(all_errors)} violation(s):", file=sys.stderr)
        for err in all_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print(
        "[ui_smoke_probe] PASS (2 viewports x 4 mockStates + /sessions & /manage routes + drawer drill-down + live SQLite stack, 0 violations, 0 ledger.db)",
        flush=True,
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Agent Lens Playwright UI smoke probe.")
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
