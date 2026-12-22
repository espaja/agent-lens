"""On-demand visual diff capture and strictly-contained PNG artifact serving."""

from __future__ import annotations

import contextlib
import fcntl
import importlib.util
import json
import logging
import os
import pathlib
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union

from .ledger import BountyLedger
from .models import BountyError, BountyNotFoundError, BountyParseError, compute_repo_hash, resolve_agent_lens_home, sanitize_bounty_id, utc_now_iso
from .sandbox import _link_repo_node_modules, _run_git

_LOGGER = logging.getLogger(__name__)
_VISUAL_LOCKS_GUARD = threading.Lock()
_VISUAL_THREAD_LOCKS: Dict[Tuple[str, str], threading.Lock] = {}
_PLAYWRIGHT_CHECK_LOCK = threading.Lock()
_PLAYWRIGHT_CHECK_CACHE: Dict[str, Optional[str]] = {}

_ATTEMPT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_PNG_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.png$")
_MAX_MANIFEST_BYTES = 256 * 1024
_MISSING_BROWSER_MARKERS = ("executable doesn't exist", "playwright install", "failed to launch browser", "cannot find browser")
_DEFAULT_VIEWPORT_BY_PREFIX = (("desktop", "1440x900"), ("mobile", "390x844"))


def _is_strictly_within(target_real: str, root_real: str) -> bool:
    if not target_real or not root_real:
        return False
    norm_t = os.path.realpath(target_real)
    norm_r = os.path.realpath(root_real).rstrip(os.sep)
    if sys.platform == "darwin":
        norm_t, norm_r = norm_t.casefold(), norm_r.casefold()
    return bool(norm_r) and (norm_t == norm_r or norm_t.startswith(norm_r + os.sep))


@contextlib.contextmanager
def _visual_capture_lock(home_dir: pathlib.Path, repo_hash: str) -> Iterator[None]:
    key = (str(home_dir), repo_hash)
    with _VISUAL_LOCKS_GUARD:
        tlock = _VISUAL_THREAD_LOCKS.setdefault(key, threading.Lock())
    if not tlock.acquire(blocking=False):
        raise BountyError("visual_capture_busy", "A visual diff capture is already in progress for this repository.", status_code=409)
    try:
        lock_file = home_dir / "locks" / f"{repo_hash}-visual.lock"
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        with lock_file.open("a+", encoding="utf-8") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise BountyError("visual_capture_busy", "A visual diff capture is already in progress for this repository.", status_code=409) from exc
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        tlock.release()


def artifacts_root_for_bounty(repo_root: Union[str, pathlib.Path], bounty_id: str, *, agent_lens_home: Optional[Union[str, pathlib.Path]] = None) -> pathlib.Path:
    return resolve_agent_lens_home(agent_lens_home) / "artifacts" / compute_repo_hash(repo_root) / sanitize_bounty_id(bounty_id)


def _read_manifest_visual_probe_cmd(repo_root: pathlib.Path) -> str:
    mf = repo_root / ".harness" / "manifest.json"
    if mf.is_symlink() or not mf.is_file():
        return ""
    try:
        if mf.stat().st_size > _MAX_MANIFEST_BYTES:
            return ""
        raw = json.loads(mf.read_text(encoding="utf-8"))
        cmd = raw.get("visual_probe_cmd") if isinstance(raw, dict) else None
        return cmd.strip() if isinstance(cmd, str) and cmd.strip() else ""
    except (OSError, ValueError, RecursionError):
        return ""


def _resolve_playwright_python() -> Optional[str]:
    cache_key = os.path.realpath(sys.executable)
    with _PLAYWRIGHT_CHECK_LOCK:
        if cache_key in _PLAYWRIGHT_CHECK_CACHE:
            return _PLAYWRIGHT_CHECK_CACHE[cache_key]
    found: Optional[str] = None
    try:
        if importlib.util.find_spec("playwright.sync_api") is not None:
            found = sys.executable
    except (ImportError, ValueError, OSError):
        found = None
    if found is None and pathlib.Path("/usr/bin/python3").exists() and os.path.realpath(sys.executable) != os.path.realpath("/usr/bin/python3"):
        try:
            if subprocess.run(["/usr/bin/python3", "-c", "import playwright.sync_api"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5.0).returncode == 0:
                found = "/usr/bin/python3"
        except (OSError, subprocess.TimeoutExpired):
            found = None
    with _PLAYWRIGHT_CHECK_LOCK:
        _PLAYWRIGHT_CHECK_CACHE[cache_key] = found
    return found


def check_visual_probe_availability(repo_root: Union[str, pathlib.Path]) -> Tuple[bool, str]:
    resolved = pathlib.Path(os.path.realpath(str(repo_root)))
    if not _read_manifest_visual_probe_cmd(resolved) and not (resolved / "scripts" / "visual_probe.py").is_file():
        return False, "scripts/visual_probe.py not found in target repository"
    if _resolve_playwright_python() is None:
        return False, "Playwright Python package is not installed in this environment"
    return True, ""


def is_visual_probe_available(repo_root: Union[str, pathlib.Path]) -> bool:
    return check_visual_probe_availability(repo_root)[0]


def _infer_viewport_and_route(filename: str) -> Tuple[str, str]:
    stem = filename[:-4] if filename.lower().endswith(".png") else filename
    lower = stem.lower()
    for prefix, vp in _DEFAULT_VIEWPORT_BY_PREFIX:
        if lower == prefix or lower.startswith(prefix + "-"):
            route_part = stem[len(prefix) :].lstrip("-") or "bounties"
            return vp, "/" + route_part.lstrip("/")
    return "1440x900", "/" + (stem.lstrip("/") or "bounties")


def resolve_artifact_file(repo_root: Union[str, pathlib.Path], bounty_id: str, rel_path: str, *, agent_lens_home: Optional[Union[str, pathlib.Path]] = None) -> pathlib.Path:
    clean_id = sanitize_bounty_id(bounty_id)
    if not isinstance(rel_path, str) or not rel_path.strip() or "\x00" in rel_path or "\\" in rel_path or rel_path.startswith("/"):
        raise BountyError("invalid_artifact_path", "Artifact path must be a safe relative path.", status_code=400)
    parts = rel_path.split("/")
    if len(parts) != 3 or any(seg in ("", ".", "..") for seg in parts):
        raise BountyError("invalid_artifact_path", "Artifact path must match '<attempt>/<side>/<name>.png'.", status_code=400)
    attempt_seg, side_seg, filename = parts
    if not _ATTEMPT_ID_RE.match(attempt_seg) or side_seg not in ("base", "head") or not filename.endswith(".png") or not _PNG_FILENAME_RE.match(filename):
        raise BountyError("invalid_artifact_path", "Invalid artifact path segments.", status_code=400)

    home_dir = resolve_agent_lens_home(agent_lens_home)
    repo_hash = compute_repo_hash(repo_root)
    artifacts_base = home_dir / "artifacts"
    repo_art = artifacts_base / repo_hash
    root_dir = repo_art / clean_id
    for anc in (artifacts_base, repo_art, root_dir):
        if anc.is_symlink():
            raise BountyError("artifact_path_forbidden", "Symlinked artifact directory is forbidden.", status_code=403)
    home_art_real = os.path.realpath(str(home_dir)) + os.sep + "artifacts"
    root_real = os.path.realpath(str(root_dir))
    if not _is_strictly_within(root_real, home_art_real):
        raise BountyError("artifact_path_forbidden", "Artifact root escapes allowed home directory.", status_code=403)
    cur = root_dir
    for seg in parts:
        cur = cur / seg
        if cur.is_symlink():
            raise BountyError("artifact_path_forbidden", "Symlinked artifacts are forbidden.", status_code=403)
    try:
        cand_real = os.path.realpath(str(cur))
    except OSError as exc:
        raise BountyError("invalid_artifact_path", f"Cannot resolve artifact path: {exc}", status_code=400) from exc
    if not _is_strictly_within(cand_real, home_art_real) or not _is_strictly_within(cand_real, root_real):
        raise BountyError("artifact_path_forbidden", "Artifact path escapes allowed root.", status_code=403)
    resolved = pathlib.Path(cand_real)
    if not resolved.is_file():
        raise BountyError("artifact_not_found", f"Artifact not found: {rel_path}", status_code=404)
    if resolved.suffix != ".png":
        raise BountyError("invalid_artifact_path", "Only .png artifacts may be served.", status_code=400)
    return resolved


def list_visual_artifacts(repo_root: Union[str, pathlib.Path], bounty_id: str, *, agent_lens_home: Optional[Union[str, pathlib.Path]] = None) -> List[Dict[str, Any]]:
    try:
        clean_id = sanitize_bounty_id(bounty_id)
    except BountyParseError:
        return []
    home_dir = resolve_agent_lens_home(agent_lens_home)
    artifacts_base = home_dir / "artifacts"
    repo_art = artifacts_base / compute_repo_hash(repo_root)
    root_dir = repo_art / clean_id
    if any(p.is_symlink() for p in (artifacts_base, repo_art, root_dir)) or not root_dir.is_dir():
        return []
    root_real = os.path.realpath(str(root_dir))
    if not _is_strictly_within(root_real, os.path.realpath(str(home_dir)) + os.sep + "artifacts"):
        return []

    attempt_dirs: List[Tuple[float, str, pathlib.Path]] = []
    try:
        for entry in root_dir.iterdir():
            if not entry.is_symlink() and entry.is_dir() and _ATTEMPT_ID_RE.match(entry.name) and _is_strictly_within(os.path.realpath(str(entry)), root_real):
                try:
                    mtime = entry.stat().st_mtime
                except OSError:
                    mtime = 0.0
                attempt_dirs.append((mtime, entry.name, entry))
    except OSError:
        return []
    attempt_dirs.sort(key=lambda it: (it[0], it[1]), reverse=True)

    results: List[Dict[str, Any]] = []
    for mtime, attempt_id, attempt_dir in attempt_dirs:
        base_dir, head_dir = attempt_dir / "base", attempt_dir / "head"
        if base_dir.is_symlink() or head_dir.is_symlink() or not base_dir.is_dir() or not head_dir.is_dir():
            continue
        meta_map: Dict[str, Dict[str, str]] = {}
        captured_at = datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ") if mtime > 0 else utc_now_iso()
        mp = attempt_dir / "manifest.json"
        if mp.is_file() and not mp.is_symlink():
            try:
                if mp.stat().st_size <= _MAX_MANIFEST_BYTES and isinstance(md := json.loads(mp.read_text(encoding="utf-8")), dict):
                    if isinstance(md.get("capturedAt"), str) and md["capturedAt"].strip():
                        captured_at = md["capturedAt"].strip()
                    for item in (md.get("captures") if isinstance(md.get("captures"), list) else ()):
                        if isinstance(item, dict) and isinstance(item.get("filename"), str) and _PNG_FILENAME_RE.match(item["filename"]):
                            meta_map[item["filename"]] = {"viewport": str(item.get("viewport") or ""), "route": str(item.get("route") or "")}
            except (OSError, ValueError, RecursionError):
                meta_map = {}
        try:
            base_pngs = {p.name for p in base_dir.iterdir() if not p.is_symlink() and p.is_file() and _PNG_FILENAME_RE.match(p.name)}
            head_pngs = {p.name for p in head_dir.iterdir() if not p.is_symlink() and p.is_file() and _PNG_FILENAME_RE.match(p.name)}
        except OSError:
            continue
        for fname in sorted(base_pngs & head_pngs):
            ivp, ir = _infer_viewport_and_route(fname)
            m = meta_map.get(fname, {})
            results.append({
                "attemptId": attempt_id, "viewport": m.get("viewport") or ivp, "route": m.get("route") or ir,
                "baseUrl": f"/api/bounties/{clean_id}/artifacts/{attempt_id}/base/{fname}",
                "headUrl": f"/api/bounties/{clean_id}/artifacts/{attempt_id}/head/{fname}",
                "capturedAt": captured_at,
            })
    return results


def _terminate_pgid(proc: subprocess.Popen[str], grace_sec: float = 2.0) -> None:
    if proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        proc.terminate()
    try:
        proc.wait(timeout=grace_sec)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            proc.kill()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            _LOGGER.warning("Timed out reaping visual probe pid=%s", proc.pid)


def _needs_frontend_build(worktree: pathlib.Path) -> bool:
    web_dir = worktree / "web"
    if not (web_dir / "package.json").is_file():
        return False
    dist_idx = web_dir / "dist" / "index.html"
    if not dist_idx.is_file():
        return True
    try:
        dist_m = dist_idx.stat().st_mtime
    except OSError:
        return True
    src_dir = web_dir / "src"
    if src_dir.is_dir():
        for root, _, files in os.walk(src_dir):
            for f in files:
                try:
                    if (pathlib.Path(root) / f).stat().st_mtime > dist_m:
                        return True
                except OSError:
                    continue
    return False


def _run_subprocess_with_pgid(cmd: Sequence[str], *, cwd: pathlib.Path, timeout_sec: float, env: Optional[Dict[str, str]] = None) -> Tuple[int, str, str]:
    proc = subprocess.Popen(list(cmd), cwd=str(cwd), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", start_new_session=True)
    try:
        out, err = proc.communicate(timeout=max(1.0, timeout_sec))
        return int(proc.returncode or 0), out or "", err or ""
    except subprocess.TimeoutExpired:
        _terminate_pgid(proc)
        raise BountyError("visual_probe_timeout", f"Visual diff probe timed out after {int(timeout_sec)}s.", status_code=504)
    except BaseException:
        _terminate_pgid(proc)
        raise


def _run_probe_for_side(
    repo_root: pathlib.Path, worktree: pathlib.Path, out_dir: pathlib.Path, *,
    py_exec: str, manifest_cmd: str, timeout_sec: float,
) -> List[Dict[str, str]]:
    out_dir.mkdir(parents=True, exist_ok=True)
    if manifest_cmd:
        base_cmd = shlex.split(manifest_cmd)
    else:
        ps = worktree / "scripts" / "visual_probe.py"
        base_cmd = [py_exec, str(ps if ps.is_file() else (repo_root / "scripts" / "visual_probe.py"))]
    rc, stdout, stderr = _run_subprocess_with_pgid([*base_cmd, "--worktree", str(worktree), "--out-dir", str(out_dir)], cwd=repo_root, timeout_sec=timeout_sec)
    if rc != 0:
        detail = (stderr or stdout).strip()[-400:]
        if any(m in detail.lower() for m in _MISSING_BROWSER_MARKERS):
            raise BountyError("visual_probe_unavailable", f"Visual diff probe browser is unavailable: {detail}", status_code=503)
        raise BountyError("visual_probe_failed", f"Visual probe exited with code {rc}: {detail}", status_code=500)
    for line in reversed(stdout.splitlines()):
        if not (s := line.strip()).startswith("{"):
            continue
        try:
            parsed = json.loads(s)
            if isinstance(parsed, dict) and isinstance(parsed.get("captures"), list):
                return [{"filename": it["filename"], "viewport": str(it.get("viewport") or ""), "route": str(it.get("route") or "")} for it in parsed["captures"] if isinstance(it, dict) and isinstance(it.get("filename"), str)]
        except ValueError:
            continue
    return []


def capture_visual_diff(repo_root: Union[str, pathlib.Path], bounty_id: str, *, agent_lens_home: Optional[Union[str, pathlib.Path]] = None, timeout_sec: float = 120.0) -> Dict[str, Any]:
    resolved_repo = pathlib.Path(os.path.realpath(str(repo_root)))
    clean_id = sanitize_bounty_id(bounty_id)
    avail, reason = check_visual_probe_availability(resolved_repo)
    if not avail:
        raise BountyError("visual_probe_unavailable", f"Visual diff probe is unavailable: {reason}", status_code=503)
    py_exec = _resolve_playwright_python() or sys.executable
    manifest_cmd = _read_manifest_visual_probe_cmd(resolved_repo)
    home_dir = resolve_agent_lens_home(agent_lens_home)
    repo_hash = compute_repo_hash(resolved_repo)

    with _visual_capture_lock(home_dir, repo_hash):
        row = BountyLedger(home_dir).get_bounty(repo_hash, clean_id)
        if row is None:
            raise BountyNotFoundError(clean_id)
        st = str(row.get("status") or "").strip().upper()
        if st in ("RUNNING", "PENDING"):
            raise BountyError("bounty_running", f"Cannot capture visual diff while bounty '{clean_id}' is {st}.", status_code=409)
        base_commit = str(row.get("base_commit") or "").strip()
        merge_commit = str(row.get("merge_commit_sha") or "").strip()
        head_ref = merge_commit or str(row.get("head_commit") or "").strip()
        wt_dir = pathlib.Path(str(row.get("worktree_path") or "").strip()) if row.get("worktree_path") else None
        if not base_commit and merge_commit:
            p = _run_git(resolved_repo, ["rev-parse", f"{merge_commit}~1"], check=False)
            if p.returncode == 0:
                base_commit = p.stdout.strip()
        if not base_commit:
            raise BountyError("visual_diff_missing_base", f"Bounty '{clean_id}' has no base commit recorded for visual diff.", status_code=400)
        has_wt = wt_dir is not None and wt_dir.is_dir()
        if not has_wt and not head_ref:
            raise BountyError("visual_diff_missing_head", f"Bounty '{clean_id}' has neither an active worktree nor a recorded head/merge commit.", status_code=400)

        deadline = time.monotonic() + max(15.0, float(timeout_sec))
        attempt_id = f"attempt-{int(row.get('strikes') or 0) + 1}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(2)}"
        attempt_dir = artifacts_root_for_bounty(resolved_repo, clean_id, agent_lens_home=home_dir) / attempt_id
        tmp_sess = home_dir / "tmp" / f"visual-{secrets.token_hex(6)}"
        created: List[pathlib.Path] = []

        def _prep(ref: str, dest: pathlib.Path) -> None:
            created.append(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            _run_git(resolved_repo, ["worktree", "add", "--detach", str(dest), ref], timeout_sec=min(30.0, max(5.0, deadline - time.monotonic())), check=True)
            _link_repo_node_modules(resolved_repo, dest)

        def _ensure_built(wt: pathlib.Path) -> None:
            if not _needs_frontend_build(wt):
                return
            if not (wt / "web" / "node_modules").exists():
                raise BountyError("visual_probe_build_unavailable", "Target worktree lacks web/node_modules needed to build web/dist for visual diff.", status_code=500)
            rc, out, err = _run_subprocess_with_pgid(["npm", "--prefix", str(wt / "web"), "run", "build"], cwd=wt, timeout_sec=min(60.0, max(10.0, deadline - time.monotonic())))
            if rc != 0:
                raise BountyError("visual_probe_build_failed", f"Frontend build failed for visual diff (exit {rc}): {(err or out).strip()[-400:]}", status_code=500)

        try:
            _prep(base_commit, tmp_sess / "base")
            if has_wt and wt_dir is not None:
                eff_head = wt_dir
                _link_repo_node_modules(resolved_repo, eff_head)
            else:
                _prep(head_ref, tmp_sess / "head")
                eff_head = tmp_sess / "head"
            _ensure_built(tmp_sess / "base")
            _ensure_built(eff_head)
            base_caps = _run_probe_for_side(resolved_repo, tmp_sess / "base", attempt_dir / "base", py_exec=py_exec, manifest_cmd=manifest_cmd, timeout_sec=max(5.0, (deadline - time.monotonic()) / 2.0))
            head_caps = _run_probe_for_side(resolved_repo, eff_head, attempt_dir / "head", py_exec=py_exec, manifest_cmd=manifest_cmd, timeout_sec=max(5.0, deadline - time.monotonic()))
            attempt_dir.mkdir(parents=True, exist_ok=True)
            (attempt_dir / "manifest.json").write_text(json.dumps({"attemptId": attempt_id, "bountyId": clean_id, "baseCommit": base_commit, "headCommit": head_ref or "worktree", "capturedAt": utc_now_iso(), "captures": head_caps or base_caps}, indent=2) + "\n", encoding="utf-8")
        except Exception:
            shutil.rmtree(attempt_dir, ignore_errors=True)
            raise
        finally:
            for wt in created:
                if wt.exists():
                    try:
                        _run_git(resolved_repo, ["worktree", "remove", "--force", str(wt)], timeout_sec=15.0, check=False)
                    except BountyError as exc:
                        _LOGGER.warning("git worktree remove failed for %s: %s", wt, exc.message)
                    shutil.rmtree(wt, ignore_errors=True)
                    try:
                        _run_git(resolved_repo, ["worktree", "prune"], timeout_sec=10.0, check=False)
                    except BountyError as exc:
                        _LOGGER.warning("git worktree prune failed: %s", exc.message)
            shutil.rmtree(tmp_sess, ignore_errors=True)
        return {"ok": True, "bountyId": clean_id, "attemptId": attempt_id, "visualArtifacts": list_visual_artifacts(resolved_repo, clean_id, agent_lens_home=home_dir)}
