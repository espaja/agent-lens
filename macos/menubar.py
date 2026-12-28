"""Build and open one background Backread menu bar app per macOS user."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import platform
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "macos/BackreadMenuBar.swift"
SUPPORT = Path.home() / "Library/Application Support/Backread"
APP = SUPPORT / "BackreadMenuBar.app"
BINARY = APP / "Contents/MacOS/BackreadMenuBar"
PLIST = APP / "Contents/Info.plist"


def running() -> list[int]:
    # Match the user's exact executable, never a command line containing its name.
    rows = subprocess.check_output(["/bin/ps", "-ax", "-o", "uid=,pid=,comm="], text=True, errors="replace")
    return [int(pid) for uid, pid, path in (row.split(None, 2) for row in rows.splitlines())
            if uid == str(os.getuid()) and path == str(BINARY)]


def stop(pids: list[int]) -> None:
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    for _ in range(40):
        if not pids or not set(pids).intersection(running()):
            return
        time.sleep(0.05)
    raise RuntimeError("The previous menu bar app did not quit.")


def launch(args: argparse.Namespace) -> None:
    if args.stop:
        stop(running())
        return

    if int(platform.mac_ver()[0].split(".")[0]) < 14:
        raise RuntimeError("Requires macOS 14 or later.")
    version = hashlib.sha256(SOURCE.read_bytes()).hexdigest()
    info = plistlib.dumps({
        "CFBundleExecutable": BINARY.name,
        "CFBundleIdentifier": "com.backread.menubar",
        "CFBundleName": "Backread",
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "1.0",
        "LSMinimumSystemVersion": "14.0",
        "LSUIElement": True,
        "BackreadRepoRoot": str(ROOT),
        "BackreadHost": args.host,
        "BackreadPort": str(args.port),
        "BackreadWebPort": str(args.web_port or args.port),
        "BackreadPython": sys.executable,
        "BackreadSource": version,
    })
    previous = PLIST.read_bytes() if PLIST.is_file() else b""
    rebuild = args.rebuild or not os.access(BINARY, os.X_OK) or version.encode() not in previous
    BINARY.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=SUPPORT) as tmp:
        if rebuild:
            if not shutil.which("swiftc") or subprocess.call(
                ["/usr/bin/xcode-select", "-p"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            ):
                raise RuntimeError("Install the Xcode Command Line Tools to build the menu bar.")
            print("[backread-menubar] Building the macOS app…", flush=True)
            subprocess.run(["swiftc", "-O", "-parse-as-library", str(SOURCE),
                            "-o", str(Path(tmp) / BINARY.name)], check=True, timeout=120)
        if args.server_pid:
            # A slow first build may outlive the server that requested it.
            os.kill(args.server_pid, 0)
        if rebuild:
            (Path(tmp) / BINARY.name).replace(BINARY)
        if previous != info:
            if previous:
                shutil.copy2(PLIST, SUPPORT / "Info.plist.bak")
            staged = Path(tmp) / "Info.plist"
            staged.write_bytes(info)
            staged.replace(PLIST)
    if args.build_only:
        print(f"[backread-menubar] Built {APP}")
        return

    # Include the target and build in the identity, even after --build-only.
    # A managed app uses HTTP, so a different launcher Python is immaterial.
    target = (version, str(ROOT), args.host, args.port, args.web_port or args.port)
    identity = hashlib.sha256(repr(target).encode()).hexdigest()
    pids = running()
    launch_args = ["--launch-id", identity]
    if args.server_pid:
        launch_args = ["--server-pid", str(args.server_pid), "--lang", args.lang, *launch_args]
    if args.open_chrome:
        launch_args.append("--open-chrome")
    if pids and not args.rebuild:
        command = subprocess.run(["/bin/ps", "-ww", "-p", str(pids[0]), "-o", "args="],
                                 stdout=subprocess.PIPE, text=True).stdout
        if command.strip().endswith(" ".join(launch_args)) and (args.server_pid or "--server-pid " not in command):
            print("[backread-menubar] Already running.")
            return
    stop(pids)
    subprocess.run(["/usr/bin/open", "-g", str(APP), "--args", *launch_args], check=True)
    for _ in range(60):
        if running():
            print(f"[backread-menubar] Started for {args.host}:{args.port}")
            return
        time.sleep(0.05)
    raise RuntimeError("macOS did not start the menu bar app.")


def main() -> None:
    parser = argparse.ArgumentParser(prog="backread menubar")
    parser.add_argument("--build-only", action="store_true")
    parser.add_argument("--rebuild", action="store_true")
    parser.add_argument("--stop", action="store_true")
    parser.add_argument("--host", default=os.environ.get("AGENT_LENS_HOST") or "127.0.0.1")
    parser.add_argument("--port", type=int, default=os.environ.get("AGENT_LENS_PORT") or 4318)
    parser.add_argument("--web-port", type=int)
    parser.add_argument("--open-chrome", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--lang", choices=("en", "zh-CN"), default="en", help=argparse.SUPPRESS)
    parser.add_argument("--server-pid", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("The native menu bar requires macOS.")
    if not args.stop and (args.host not in ("localhost", "127.0.0.1") or not all(
        1 <= p <= 65535 for p in (args.port, args.web_port if args.web_port is not None else args.port)
    )):
        parser.error("Use localhost or 127.0.0.1 and ports in the range 1–65535.")
    import fcntl

    SUPPORT.mkdir(parents=True, exist_ok=True)
    with (SUPPORT / ".menubar.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        launch(args)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"[backread-menubar] {exc}")
