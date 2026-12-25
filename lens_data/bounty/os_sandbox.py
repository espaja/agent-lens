"""OS-level least-privilege sandbox (macOS Seatbelt SBPL) and symlink-escape verification."""

from __future__ import annotations

import os
import pathlib
import re
import secrets
import subprocess
import sys
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from .models import BountyError

_SANDBOX_EXEC_BIN = "/usr/bin/sandbox-exec"
_UNSAFE_SBPL_CHARS_RE = re.compile(r'["\\\n\r\x00]')
_CAN_APPLY_SEATBELT: Optional[bool] = None


@dataclass(frozen=True)
class SandboxPolicy:
    worktree_path: pathlib.Path
    repo_root: pathlib.Path
    agent_lens_home: pathlib.Path
    protected_paths: Tuple[str, ...]
    scratch_tmp_dir: pathlib.Path
    runner_profile: str = "strict"
    allow_git_branch: str = ""
    worktree_git_dir: Optional[pathlib.Path] = None
    repo_git_dir: Optional[pathlib.Path] = None
    extra_writable_dirs: Tuple[pathlib.Path, ...] = ()


def is_seatbelt_available() -> bool:
    return sys.platform == "darwin" and os.path.isfile(_SANDBOX_EXEC_BIN) and os.access(_SANDBOX_EXEC_BIN, os.X_OK)


def can_apply_seatbelt() -> bool:
    global _CAN_APPLY_SEATBELT
    if not is_seatbelt_available():
        return False
    if _CAN_APPLY_SEATBELT is not None:
        return _CAN_APPLY_SEATBELT
    try:
        proc = subprocess.run(
            [_SANDBOX_EXEC_BIN, "-p", "(version 1)(allow default)", "/usr/bin/true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
        )
        _CAN_APPLY_SEATBELT = proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        _CAN_APPLY_SEATBELT = False
    return _CAN_APPLY_SEATBELT


def _sbpl_quote(path_str: str) -> str:
    if _UNSAFE_SBPL_CHARS_RE.search(path_str):
        raise BountyError("invalid_sandbox_path", f"Path contains characters unsafe for Seatbelt SBPL policy: {path_str!r}", status_code=400)
    return f'"{path_str}"'


def _canonical_sbpl_path(path: pathlib.Path) -> str:
    real = os.path.realpath(str(path))
    _sbpl_quote(real)
    return real


def _regex_escape_sbpl(text: str) -> str:
    return re.escape(text).replace('"', '\\"')


def _resolve_git_dirs(worktree_path: pathlib.Path, repo_root: pathlib.Path) -> Tuple[Optional[pathlib.Path], Optional[pathlib.Path]]:
    wt_git_dir: Optional[pathlib.Path] = None
    marker = worktree_path / ".git"
    if marker.is_file():
        try:
            raw = marker.read_text(encoding="utf-8", errors="replace").strip()
            if raw.startswith("gitdir:"):
                cand = pathlib.Path(raw.split(":", 1)[1].strip())
                wt_git_dir = pathlib.Path(os.path.realpath(str(cand if cand.is_absolute() else (worktree_path / cand).resolve())))
        except OSError:
            wt_git_dir = None
    cand_repo_git = repo_root / ".git"
    return wt_git_dir, (pathlib.Path(os.path.realpath(str(cand_repo_git))) if cand_repo_git.is_dir() else None)


def _glob_to_sbpl_regex(pattern: str) -> str:
    out: List[str] = []
    i, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*" and i + 1 < n and pattern[i + 1] == "*":
            out.append(".*")
            i += 2
        elif ch == "*":
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(ch))
            i += 1
    return "".join(out).replace('"', '\\"')


def _build_protected_sbpl_rules(wt_real: str, protected_paths: Sequence[str]) -> List[str]:
    rules: List[str] = []
    seen_targets: set[str] = set()
    seen_regex: set[str] = set()

    def _add(target: str) -> None:
        if target not in seen_targets:
            seen_targets.add(target)
            rules.extend((f"  (subpath {_sbpl_quote(target)})", f"  (literal {_sbpl_quote(target)})"))

    _add(f"{wt_real}/.harness")
    _add(f"{wt_real}/.gate_artifacts")
    for rel in protected_paths:
        clean = str(rel or "").strip().replace("\\", "/").strip("/")
        if not clean or ".." in clean.split("/"):
            continue
        if not any(ch in clean for ch in ("*", "?", "[")):
            _add(f"{wt_real}/{clean}")
            continue
        static_prefix: List[str] = []
        for part in clean.split("/"):
            if any(ch in part for ch in ("*", "?", "[")):
                break
            static_prefix.append(part)
        if static_prefix:
            _add(f"{wt_real}/{'/'.join(static_prefix)}")
        else:
            expr = f'  (regex #"^{_regex_escape_sbpl(wt_real)}/{_glob_to_sbpl_regex(clean)}(/.*)?$")'
            if expr not in seen_regex:
                seen_regex.add(expr)
                rules.append(expr)
    return rules


def build_runner_sbpl_profile(policy: SandboxPolicy) -> str:
    wt_real = _canonical_sbpl_path(policy.worktree_path)
    repo_real = _canonical_sbpl_path(policy.repo_root)
    home_real = _canonical_sbpl_path(policy.agent_lens_home)
    scratch_real = _canonical_sbpl_path(policy.scratch_tmp_dir)

    lines = [
        "(version 1)", "(allow default)", '(deny file-write* (subpath "/"))',
        "(allow file-write*",
        '  (literal "/dev/null")', '  (literal "/dev/zero")', '  (literal "/dev/tty")', '  (literal "/dev/dtracehelper")',
        '  (regex #"^/dev/fd/[0-9]+$")', '  (regex #"^/dev/ttys[0-9]+$")',
    ]
    seen_tmp: set[str] = set()
    for raw_tmp in (os.environ.get("TMPDIR", ""), "/tmp", "/private/tmp"):
        if raw_tmp and (p := pathlib.Path(raw_tmp)).exists():
            real_tmp = _canonical_sbpl_path(p)
            if real_tmp not in seen_tmp and real_tmp != "/":
                seen_tmp.add(real_tmp)
                lines.append(f"  (subpath {_sbpl_quote(real_tmp)})")
    for extra in policy.extra_writable_dirs:
        if (real_e := _canonical_sbpl_path(extra)) != "/":
            lines.append(f"  (subpath {_sbpl_quote(real_e)})")
    if policy.runner_profile == "coding_cli":
        for rel in (".claude/projects", ".claude/todos", ".claude/statsig", ".codex/sessions", ".codex/log", ".cache", "Library/Caches"):
            if (cli_dir := pathlib.Path.home() / rel).exists():
                lines.append(f"  (subpath {_sbpl_quote(_canonical_sbpl_path(cli_dir))})")
    lines.extend([
        ")",
        "(deny file-write*", f"  (subpath {_sbpl_quote(home_real)})", f"  (subpath {_sbpl_quote(repo_real)})", ")",
        "(allow file-write*", f"  (subpath {_sbpl_quote(wt_real)})",
    ])
    # Strictly allow scratch writes ONLY when scratch_real resolves strictly inside `<home_real>/tmp/`
    # and neither falls inside `<repo_real>` nor contains `<repo_real>` as a descendant.
    home_tmp_prefix = f"{home_real.rstrip('/')}/tmp/"
    repo_prefix = f"{repo_real.rstrip('/')}/"
    scratch_prefix = f"{scratch_real.rstrip('/')}/"
    if (
        scratch_real != "/"
        and scratch_real.startswith(home_tmp_prefix)
        and scratch_real != repo_real
        and not scratch_real.startswith(repo_prefix)
        and not repo_real.startswith(scratch_prefix)
    ):
        lines.append(f"  (subpath {_sbpl_quote(scratch_real)})")

    wt_git_dir, repo_git_dir = policy.worktree_git_dir, policy.repo_git_dir
    if wt_git_dir is None or repo_git_dir is None:
        auto_wt, auto_repo = _resolve_git_dirs(policy.worktree_path, policy.repo_root)
        wt_git_dir, repo_git_dir = wt_git_dir or auto_wt, repo_git_dir or auto_repo
    if wt_git_dir is not None and wt_git_dir.exists():
        lines.append(f"  (subpath {_sbpl_quote(_canonical_sbpl_path(wt_git_dir))})")
    if repo_git_dir is not None and repo_git_dir.exists() and policy.allow_git_branch:
        if (objects_dir := repo_git_dir / "objects").exists():
            lines.append(f"  (subpath {_sbpl_quote(_canonical_sbpl_path(objects_dir))})")
        branch = policy.allow_git_branch.strip().lstrip("/")
        if branch and ".." not in branch:
            eg, eb = _regex_escape_sbpl(_canonical_sbpl_path(repo_git_dir)), _regex_escape_sbpl(branch)
            lines.extend([f'  (regex #"^{eg}/refs/heads/{eb}(\\.lock)?$")', f'  (regex #"^{eg}/logs/refs/heads/{eb}(\\.lock)?$")'])
    lines.extend([")", "(deny file-write*", f"  (literal {_sbpl_quote(wt_real + '/.git')})"])
    lines.extend(_build_protected_sbpl_rules(wt_real, policy.protected_paths))
    lines.append(")")
    return "\n".join(lines) + "\n"


def write_sbpl_profile(policy: SandboxPolicy, dest_dir: pathlib.Path) -> pathlib.Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / f"bounty-{os.getpid()}-{secrets.token_hex(6)}.sb"
    fd = os.open(str(target), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        os.write(fd, build_runner_sbpl_profile(policy).encode("utf-8"))
    finally:
        os.close(fd)
    return target.resolve()


def wrap_command_with_seatbelt(argv: Sequence[str], *, policy: SandboxPolicy, profile_dir: pathlib.Path) -> Tuple[Tuple[str, ...], pathlib.Path]:
    if not is_seatbelt_available():
        raise BountyError("os_sandbox_unavailable", "OS-level sandbox (/usr/bin/sandbox-exec) is not available on this host.", status_code=501)
    profile_path = write_sbpl_profile(policy, profile_dir)
    return (_SANDBOX_EXEC_BIN, "-f", str(profile_path), *(str(a) for a in argv)), profile_path


def verify_no_escaping_symlinks(
    worktree_path: pathlib.Path, *, protected_paths: Sequence[str] = (),
    allowed_external_rel: Sequence[str] = ("web/node_modules",), repo_root: Optional[pathlib.Path] = None,
) -> List[str]:
    wt_real = os.path.realpath(str(worktree_path)).rstrip(os.sep)
    allowed_set = {rel.strip().replace("\\", "/").strip("/") for rel in allowed_external_rel if rel}
    prot_reals = [os.path.realpath(os.path.join(wt_real, c)).rstrip(os.sep) for rel in protected_paths if (c := str(rel or "").strip().replace("\\", "/").strip("/"))]
    violations: List[str] = []
    if not worktree_path.exists():
        return violations

    def _in(target: str, root: str) -> bool:
        return target == root or target.startswith(root + os.sep)

    def _check(rel_item: str, full_path: pathlib.Path) -> None:
        actual = os.path.realpath(str(full_path)).rstrip(os.sep)
        if rel_item in allowed_set and repo_root is not None:
            exp = repo_root / rel_item
            if exp.exists() and actual == os.path.realpath(str(exp)).rstrip(os.sep) and not any(_in(actual, pr) for pr in prot_reals):
                return
        if not _in(actual, wt_real):
            violations.append(f"{rel_item} -> escapes worktree")
        elif any(_in(actual, pr) for pr in prot_reals):
            violations.append(f"{rel_item} -> targets protected path")

    for dirpath, dirnames, filenames in os.walk(str(worktree_path), topdown=True, followlinks=False):
        dp = pathlib.Path(dirpath)
        rel_dir = os.path.relpath(dirpath, str(worktree_path)).replace("\\", "/")
        rel_dir = "" if rel_dir == "." else rel_dir
        pruned: List[str] = []
        for d in dirnames:
            rel_item = f"{rel_dir}/{d}" if rel_dir else d
            if rel_item == ".git":
                continue
            full_d = dp / d
            if full_d.is_symlink():
                _check(rel_item, full_d)
            elif rel_item not in allowed_set:
                pruned.append(d)
        dirnames[:] = pruned
        for f in filenames:
            full_f = dp / f
            if full_f.is_symlink():
                _check(f"{rel_dir}/{f}" if rel_dir else f, full_f)
    return violations
