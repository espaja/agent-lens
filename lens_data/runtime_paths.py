"""Runtime home directory, Git repository root resolution, and deterministic repo hashing."""

from __future__ import annotations

import hashlib
import logging
import os
import pathlib
import subprocess
import threading
from typing import Dict, Optional, Tuple, Union

from .errors import LensApiError

_LOGGER = logging.getLogger(__name__)
_GIT_SCRUB_VARS = frozenset({
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
    "GIT_SUPER_PREFIX",
})
_REPO_ROOT_CACHE_LOCK = threading.Lock()
_REPO_ROOT_CACHE: Dict[str, Tuple[Tuple[int, int, int], pathlib.Path, str, Tuple[int, int]]] = {}
_MAX_REPO_ROOT_CACHE_ENTRIES = 256


def resolve_agent_lens_home(agent_lens_home: Optional[Union[str, pathlib.Path]] = None) -> pathlib.Path:
    if agent_lens_home is not None and str(agent_lens_home).strip():
        return pathlib.Path(agent_lens_home).expanduser().resolve()
    if (env_home := os.environ.get("AGENT_LENS_HOME", "").strip()):
        return pathlib.Path(env_home).expanduser().resolve()
    return (pathlib.Path.home() / ".agent-lens").resolve()


def resolve_repo_root(repo: Optional[Union[str, pathlib.Path]] = None) -> pathlib.Path:
    start = pathlib.Path(repo).expanduser() if repo is not None and str(repo).strip() else pathlib.Path.cwd()
    if not start.exists():
        raise LensApiError("repo_not_found", f"Repository path does not exist: {start}", status_code=400)
    probe_dir = start if start.is_dir() else start.parent
    try:
        proc = subprocess.run(
            ["git", "-C", str(probe_dir), "rev-parse", "--show-toplevel"],
            env={k: v for k, v in os.environ.items() if k not in _GIT_SCRUB_VARS},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10.0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LensApiError("git_error", f"Failed to run git rev-parse: {exc}", status_code=500) from exc
    if proc.returncode != 0 or not proc.stdout.strip():
        raise LensApiError(
            "not_a_git_repo",
            proc.stderr.strip() or f"{probe_dir} is not inside a Git repository",
            status_code=400,
        )
    return pathlib.Path(os.path.realpath(proc.stdout.strip()))


def cached_resolve_repo_root(repo: Optional[Union[str, pathlib.Path]] = None) -> pathlib.Path:
    start = pathlib.Path(repo).expanduser() if repo is not None and str(repo).strip() else pathlib.Path.cwd()
    try:
        probe_real = os.path.realpath(str(start if start.is_dir() else start.parent))
        p_st = os.stat(probe_real)
        probe_sig = (int(p_st.st_dev), int(p_st.st_ino), int(p_st.st_mtime_ns))
    except OSError:
        return resolve_repo_root(repo)
    with _REPO_ROOT_CACHE_LOCK:
        hit = _REPO_ROOT_CACHE.get(probe_real)
    if hit is not None and hit[0] == probe_sig:
        try:
            g_st = os.stat(hit[2])
            if (int(g_st.st_dev), int(g_st.st_ino)) == hit[3]:
                return hit[1]
        except OSError:
            _LOGGER.debug("Cached git entry disappeared for %s", probe_real)
    resolved = resolve_repo_root(repo)
    git_str = str(resolved / ".git")
    try:
        g_st = os.stat(git_str)
        with _REPO_ROOT_CACHE_LOCK:
            if len(_REPO_ROOT_CACHE) >= _MAX_REPO_ROOT_CACHE_ENTRIES:
                _REPO_ROOT_CACHE.clear()
            _REPO_ROOT_CACHE[probe_real] = (probe_sig, resolved, git_str, (int(g_st.st_dev), int(g_st.st_ino)))
    except OSError:
        _LOGGER.debug("Could not stat git entry %s", git_str)
    return resolved


def compute_repo_hash(repo_root: Union[str, pathlib.Path]) -> str:
    return hashlib.sha256(os.path.realpath(str(repo_root)).encode("utf-8")).hexdigest()[:12]
