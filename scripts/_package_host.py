"""Assemble the host runtime. The release entry point owns acceptance and installation."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def stage_host(root: Path, host: Path) -> None:
    """Build into an empty staging directory, also used by isolated packaging tests."""
    if not (root / "web/dist/index.html").is_file():
        raise ValueError("No built UI found")
    host.mkdir(mode=0o700, parents=True, exist_ok=False)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store", "mock_fixtures.py")
    shutil.copytree(root / "lens_data", host / "lens_data", ignore=ignore)
    shutil.copytree(root / "web/dist", host / "web/dist", ignore=ignore)
    if not (root / "macos/BackreadMenuBar.swift").is_file():
        raise ValueError("Missing macos/BackreadMenuBar.swift")
    shutil.copytree(root / "macos", host / "macos", ignore=ignore)
    (host / "scripts").mkdir()
    (host / "bin").mkdir()
    for name in ("lens", "dev.sh", "release_host.sh", "menubar.sh"):
        target = host / "scripts" / name
        shutil.copy2(root / "scripts" / name, target)
        target.chmod(0o755)
    for command in ("backread", "agent-lens"):
        shutil.copy2(host / "scripts/lens", host / "bin" / command)
    (host / "scripts/backread").symlink_to("lens")
    clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    for probe_args in (["replay", "--help"], ["menubar", "--help"], ["serve", "--help"], ["profile", "--help"], ["goal", "--help"]):
        subprocess.run([str(host / "bin/backread"), *probe_args], cwd=host,
                       env=clean_env, stdout=subprocess.DEVNULL, check=True)


def install(root: Path, home: Path) -> None:
    target = home / "host"
    if target.is_symlink() or target.resolve() == root.resolve():
        raise ValueError("Invalid host destination")
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".backread-build-", dir=home) as tmp:
        staged = Path(tmp) / "host"
        stage_host(root, staged)
        # Preflight every managed path before touching the installed runtime.
        entries = [Path("lens_data"), Path("web/dist")]
        if (staged / "macos").is_dir():
            entries.append(Path("macos"))
        for folder in ("bin", "scripts"):
            entries.extend(child.relative_to(staged) for child in (staged / folder).iterdir())
        for name in entries:
            dest = target / name
            if dest.parent.is_symlink() or (dest.is_symlink() and name != Path("scripts/backread")):
                raise ValueError(f"Refusing symlinked installation path: {name}")
            if dest.exists() and dest.is_dir() != (staged / name).is_dir():
                raise ValueError(f"Unexpected installation path type: {name}")
        # Keep old entries until all managed paths are in place. Preserve other files.
        moves = []
        try:
            for index, name in enumerate(entries):
                dest = target / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists() or dest.is_symlink():
                    previous = Path(tmp) / f"previous-{index}"
                    dest.rename(previous)
                    moves.append((previous, dest))
                (staged / name).rename(dest)
                moves.append((dest, staged / name))
        except OSError:
            for current, previous in reversed(moves):
                current.rename(previous)
            raise
