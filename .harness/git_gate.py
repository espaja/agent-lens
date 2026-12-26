"""Git entry points. Check immutable trees without stashing or editing the checkout."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import re
import subprocess
import sys
import tempfile
import time

from repo_checks import git, protected_paths

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
QUICK = ("settings", "design_token_audit", "session_profiler")
REGRESSION = ("runtime_drift_audit", "skill_manager", "tactile_instrument_data",
              "goal06_config_cleanup", "matter_trace_ledger", "lens_data",
              "intake_adjudicator")


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def checked_tree(oid):
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid):
        raise ValueError("Expected a Git object ID")
    return git("rev-parse", "--verify", oid + "^{tree}").decode().strip()


def git_path(name):
    return Path(os.fsdecode(git("rev-parse", "--git-path", name)).strip())


def fast_forward(old, action):
    """Git prepares ORIG_HEAD before checking out the result of a normal merge."""
    target = "FETCH_HEAD" if action.split()[0] == "pull" else action.partition(" ")[2]
    if not target or " " in target:
        return None
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "--end-of-options", target + "^{commit}"],
        stdout=subprocess.PIPE, text=True,
    )
    tip = result.stdout.strip()
    if result.returncode or not tip or old == tip:
        return None
    if subprocess.run(["git", "merge-base", "--is-ancestor", old, tip]).returncode:
        return None
    return checked_tree(tip)


def targets(event, lines):
    if event in ("pre-commit", "pre-merge-commit"):
        merging = event == "pre-merge-commit" or any(
            git_path(name).exists() for name in ("MERGE_HEAD", "SQUASH_MSG")
        )
        protected_paths(os.environ.get("GATE_BASE_REF", "HEAD"), allow_staged=True)
        yield "merge" if merging else "commit", git("write-tree").decode().strip()
    elif event == "pre-push":
        for line in lines:
            _, oid, _, _ = line.split()
            if oid.strip("0"):
                yield "push", checked_tree(oid)
    elif event == "reference-transaction":
        action = os.getenv("GIT_REFLOG_ACTION", "")
        if not action.startswith(("merge ", "pull ")) and action != "pull":
            return
        if git_path("MERGE_HEAD").exists():
            return
        current = git("rev-parse", "--symbolic-full-name", "HEAD").decode().strip()
        for line in lines:
            old, new, ref = line.split()
            if ref == "ORIG_HEAD" and new.strip("0"):
                tree = fast_forward(new, action)
                if tree:
                    protected_paths(os.environ.get("GATE_BASE_REF", "HEAD"), allow_staged=True)
                    yield "before-ff", tree
            elif ref in ("HEAD", current) and new.strip("0") and new != old and not new.startswith("ref:"):
                yield "merge", checked_tree(new)
    else:
        raise ValueError(f"Unexpected hook: {event}")


def isolated_env():
    env = dict(os.environ)
    for key in git("rev-parse", "--local-env-vars").decode().splitlines():
        env.pop(key, None)
    for key in ("GIT_PREFIX", "GIT_REFLOG_ACTION", "GATE_REPORT_FILE", "GATE_BASE_REF", "PYTHONPATH",
                "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_PROJECT_ID",
                "ANTIGRAVITY_CONVERSATION_ID"):
        env.pop(key, None)
    env.update(PYTHONDONTWRITEBYTECODE="1", npm_config_offline="true")
    return env


def snapshot(path, tree, env):
    # A disposable index reads existing objects. No commits, branches, shared
    # worktrees or user files are created in the source repository.
    objects = git_path("objects").resolve()
    run("git", "init", "-q", "--template=", str(path), env=env)
    (path / ".git/objects/info").mkdir(exist_ok=True, parents=True)
    (path / ".git/objects/info/alternates").write_text(str(objects) + "\n", encoding="utf-8")
    run("git", "read-tree", "--reset", "-u", tree, env=env, cwd=path)
    run(PYTHON, "-B", str(ROOT / ".harness/repo_checks.py"), "hygiene", cwd=path, env=env)
    modules = ROOT / "web/node_modules"
    if not (modules / ".bin/tsc").is_file():
        raise ValueError("Missing local TypeScript installation. Run npm --prefix web ci.")
    (path / "web/node_modules").symlink_to(modules.resolve(), target_is_directory=True)


def check(path, tree, stage):
    env = isolated_env()
    snapshot(path, tree, env)

    def execute(*cmd):
        run(*cmd, cwd=path, env=env, stdin=subprocess.DEVNULL)

    # Check Python syntax with both the harness interpreter and the interpreter
    # used by scripts/lens on macOS. Only this disposable tree gets bytecode.
    runtime = shutil.which("python3") or PYTHON
    brew = Path("/opt/homebrew/bin/python3")
    if runtime == "/usr/bin/python3" and os.access(brew, os.X_OK):
        runtime = str(brew)
    if (path / "lens_data").is_dir():
        for python in dict.fromkeys((PYTHON, runtime)):
            execute(python, "-B", "-m", "compileall", "-q", "lens_data", "tests", "scripts", ".harness")

    if stage in ("merge", "before-ff"):
        # Preserve the full report before the temporary checkout is removed.
        report = path / ".gate_artifacts/last_gate_report.json"
        try:
            execute("bash", str(ROOT / ".harness/merge_gate.sh"), "--allow-staged-protected")
        finally:
            if report.is_file():
                destination = ROOT / ".gate_artifacts"
                destination.mkdir(exist_ok=True)
                shutil.copyfile(report, destination / "last_gate_report.json")
        return
    execute("ast-grep", "scan", "-c", ".harness/sgconfig.yml")
    for project in ("app", "node"):
        execute("web/node_modules/.bin/tsc", "-p", f"web/tsconfig.{project}.json", "--noEmit", "--pretty", "false")
    tests = QUICK
    if stage == "push":
        execute("npm", "--prefix", "web", "run", "build")
        tests += REGRESSION
    execute(PYTHON, "-B", "-m", "unittest", *(f"tests/test_{name}.py" for name in tests))
    if stage == "push" and (path / "scripts/check_recent_work.py").exists():
        execute(PYTHON, "-B", "scripts/check_recent_work.py", "--mock-only")


def main(event):
    os.chdir(ROOT)
    items = dict.fromkeys(targets(event, sys.stdin))
    for stage, tree in items:
        # A single Git process prepares ORIG_HEAD, then updates the branch.
        # Reuse only its successful preflight for precisely the same tree.
        if stage in ("merge", "before-ff"):
            receipt = git_path("backread-merge-check")
            signature = f"{os.getppid()} {git('rev-parse', 'HEAD').decode().strip()} {tree}"
            if receipt.is_file() and not receipt.is_symlink():
                verified = receipt.read_text() == signature and time.time() - receipt.stat().st_mtime < 60
                receipt.unlink()
                if verified and stage == "merge":
                    continue
        started = time.monotonic()
        print(f"[{stage}] Checking tree {tree[:12]}", flush=True)
        with tempfile.TemporaryDirectory(prefix="backread-tree-") as td:
            check(Path(td), tree, stage)
        if event in ("pre-commit", "pre-merge-commit") and git("write-tree").decode().strip() != tree:
            raise ValueError("The index changed during verification. Review and retry.")
        if stage == "before-ff":
            with receipt.open("x") as out:
                out.write(signature)
        print(f"[{stage}] PASS {tree[:12]} ({time.monotonic()-started:.1f}s)", flush=True)


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Git check failed: {exc}")
