"""Host boot identity, process start-time verification, and PID liveness helpers."""

from __future__ import annotations

import ctypes
import os
import pathlib
import platform
import struct
import subprocess
import sys
from typing import Any, Callable, Optional

_BOOT_ID_CACHE: Optional[str] = None
_LIBSYSTEM: Any = None
_LIBSYSTEM_INIT = False
_PROC_PIDTBSDINFO, _PROC_BSDINFO_SIZE, _PBI_START_OFFSET = 3, 136, 120
_PROC_PIDVNODEPATHINFO, _PROC_VNODEPATHINFO_SIZE, _PVI_CDIR_PATH_OFFSET, _MAXPATHLEN = 9, 2352, 152, 1024


def get_boot_id() -> str:
    global _BOOT_ID_CACHE
    if _BOOT_ID_CACHE:
        return _BOOT_ID_CACHE
    if sys.platform == "darwin":
        try:
            p = subprocess.run(
                ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3.0,
            )
            if p.returncode == 0 and (val := (p.stdout or "").strip()):
                _BOOT_ID_CACHE = val
                return val
        except (OSError, subprocess.SubprocessError):
            _BOOT_ID_CACHE = None
    lb = pathlib.Path("/proc/sys/kernel/random/boot_id")
    if lb.is_file():
        try:
            if (val := lb.read_text(encoding="utf-8").strip()):
                _BOOT_ID_CACHE = val
                return val
        except OSError:
            _BOOT_ID_CACHE = None
    _BOOT_ID_CACHE = f"host:{platform.node() or 'local'}"
    return _BOOT_ID_CACHE


def _get_libsystem() -> Any:
    global _LIBSYSTEM, _LIBSYSTEM_INIT
    if _LIBSYSTEM_INIT:
        return _LIBSYSTEM
    _LIBSYSTEM_INIT = True
    if sys.platform != "darwin":
        return None
    try:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        lib.proc_pidinfo.restype = ctypes.c_int
        lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        lib.proc_pidpath.restype = ctypes.c_int
        _LIBSYSTEM = lib
    except (OSError, AttributeError):
        _LIBSYSTEM = None
    return _LIBSYSTEM


def get_proc_start_us(pid: int) -> Optional[int]:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    if (lib := _get_libsystem()) is not None:
        buf = ctypes.create_string_buffer(_PROC_BSDINFO_SIZE)
        try:
            rc = int(lib.proc_pidinfo(pid, _PROC_PIDTBSDINFO, 0, buf, _PROC_BSDINFO_SIZE))
        except OSError:
            rc = 0
        if rc >= _PROC_BSDINFO_SIZE:
            tv_sec, tv_usec = struct.unpack_from("<QQ", buf.raw, _PBI_START_OFFSET)
            if tv_sec > 0:
                return int(tv_sec) * 1_000_000 + int(tv_usec)
    ps = pathlib.Path(f"/proc/{pid}/stat")
    if ps.is_file():
        try:
            raw = ps.read_text(encoding="utf-8", errors="replace")
            if (rp := raw.rfind(")")) != -1 and len(f := raw[rp + 2 :].split()) > 19:
                return int(f[19])
        except (OSError, ValueError):
            return None
    return None


def get_proc_exe_path(pid: int) -> Optional[str]:
    """Return authoritative OS executable path for `pid` without splitting `ps` whitespace."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    if (lib := _get_libsystem()) is not None:
        buf = ctypes.create_string_buffer(4096)
        try:
            rc = int(lib.proc_pidpath(pid, buf, ctypes.sizeof(buf)))
        except OSError:
            rc = 0
        if rc > 0:
            raw = buf.value.decode("utf-8", errors="replace").strip()
            if raw:
                return raw
    proc_exe = pathlib.Path(f"/proc/{pid}/exe")
    try:
        if proc_exe.is_symlink():
            target = os.readlink(str(proc_exe))
            return target.strip() or None
    except OSError:
        return None
    return None


def get_proc_cwd(pid: int) -> Optional[str]:
    """Return authoritative OS current working directory for `pid`."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    if (lib := _get_libsystem()) is not None:
        buf = ctypes.create_string_buffer(_PROC_VNODEPATHINFO_SIZE)
        try:
            rc = int(lib.proc_pidinfo(pid, _PROC_PIDVNODEPATHINFO, 0, buf, _PROC_VNODEPATHINFO_SIZE))
        except OSError:
            rc = 0
        if rc >= (_PVI_CDIR_PATH_OFFSET + 1):
            raw_bytes = buf.raw[_PVI_CDIR_PATH_OFFSET : _PVI_CDIR_PATH_OFFSET + _MAXPATHLEN]
            raw = raw_bytes.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
            if raw.startswith("/"):
                return raw
    proc_cwd = pathlib.Path(f"/proc/{pid}/cwd")
    try:
        if proc_cwd.is_symlink():
            target = os.readlink(str(proc_cwd)).strip()
            if target.startswith("/"):
                return target
    except OSError:
        return None
    return None


def pid_is_alive(pid: int) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def proc_matches_and_alive(
    pid: int,
    expected_start_us: int = 0,
    *,
    is_pid_alive_fn: Optional[Callable[[int], bool]] = None,
    require_start_match: bool = False,
) -> bool:
    if not (is_pid_alive_fn or pid_is_alive)(pid):
        return False
    if expected_start_us <= 0:
        return not require_start_match
    actual = get_proc_start_us(pid)
    if actual is None:
        return not require_start_match
    if require_start_match:
        return actual == expected_start_us
    return abs(actual - expected_start_us) <= 2_000_000
