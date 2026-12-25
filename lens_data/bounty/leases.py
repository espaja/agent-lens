"""Monotonic concurrency leases, fencing tokens, PID-identity checks, and flock SIGKILL recovery."""

from __future__ import annotations

import ctypes
import fcntl
import os
import pathlib
import platform
import secrets
import struct
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .models import InvalidStateError, LeaseContentionError, LeaseFencedError, VALID_STATUSES, utc_now_iso, validate_status_transition
from .runner import pid_is_alive

DEFAULT_LEASE_TTL_SEC = 180
_BOOT_ID_CACHE: Optional[str] = None
_LIBSYSTEM: Any = None
_LIBSYSTEM_INIT = False
_PROC_PIDTBSDINFO, _PROC_BSDINFO_SIZE, _PBI_START_OFFSET = 3, 136, 120


def mono_now() -> float:
    cid = getattr(time, "CLOCK_MONOTONIC", None)
    if cid is not None and hasattr(time, "clock_gettime"):
        try:
            return float(time.clock_gettime(cid))
        except OSError:
            return float(time.monotonic())
    return float(time.monotonic())


def get_boot_id() -> str:
    global _BOOT_ID_CACHE
    if _BOOT_ID_CACHE:
        return _BOOT_ID_CACHE
    if sys.platform == "darwin":
        try:
            p = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=3.0)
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


def lease_lock_path(home_dir: pathlib.Path, repo_hash: str, bounty_id: str, lease_epoch: int) -> pathlib.Path:
    return home_dir / "locks" / "leases" / repo_hash / f"{bounty_id}.e{int(lease_epoch)}.lease.lock"


def probe_flock_free(lock_path: pathlib.Path) -> bool:
    if not lock_path.is_file():
        return False
    fd = -1
    try:
        fd = os.open(str(lock_path), os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            return True
        return True
    except OSError:
        return False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                fd = -1


def _acquire_epoch_flock(lock_path: pathlib.Path) -> int:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        try:
            os.close(fd)
        except OSError:
            fd = -1
        raise


def _cleanup_stale_lockfiles(home_dir: pathlib.Path, repo_hash: str, bounty_id: str, keep_epoch: int) -> None:
    lock_dir = home_dir / "locks" / "leases" / repo_hash
    if not lock_dir.is_dir():
        return
    prefix, suffix = f"{bounty_id}.e", ".lease.lock"
    try:
        for entry in lock_dir.iterdir():
            if entry.name.startswith(prefix) and entry.name.endswith(suffix):
                mid = entry.name[len(prefix) : -len(suffix)]
                if mid.isdigit() and int(mid) < keep_epoch:
                    try:
                        entry.unlink()
                    except OSError:
                        continue
    except OSError:
        return


@dataclass
class LeaseHandle:
    repo_hash: str
    bounty_id: str
    lease_token: str
    lease_epoch: int
    boot_id: str
    holder_pid: int
    holder_start_us: int
    ttl_sec: int
    lock_path: pathlib.Path
    _lock_fd: int = field(default=-1, repr=False)
    closed: bool = False

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        fd, self._lock_fd = self._lock_fd, -1
        if fd >= 0:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                fd = fd
            try:
                os.close(fd)
            except OSError:
                self._lock_fd = -1

    def __enter__(self) -> "LeaseHandle":
        return self

    def __exit__(self, _et: Any, _e: Any, _tb: Any) -> None:
        self.close()


def _is_lease_reclaimable(
    lease_row: Dict[str, Any], *, home_dir: pathlib.Path, repo_hash: str, bounty_id: str,
    current_boot_id: str, now_mono: float, is_pid_alive_fn: Optional[Callable[[int], bool]] = None,
) -> Tuple[bool, str]:
    if str(lease_row.get("boot_id") or "") != current_boot_id:
        return True, "boot_changed"
    if now_mono >= float(lease_row.get("expires_mono") or 0.0):
        return True, "ttl_expired"
    if probe_flock_free(lease_lock_path(home_dir, repo_hash, bounty_id, int(lease_row.get("lease_epoch") or 0))):
        return True, "flock_released"
    pid = int(lease_row.get("holder_pid") or 0)
    if pid <= 0 or not proc_matches_and_alive(pid, int(lease_row.get("holder_start_us") or 0), is_pid_alive_fn=is_pid_alive_fn):
        return True, "holder_dead"
    return False, "active"


def claim_lease(
    ledger: Any, repo_hash: str, bounty_id: str, *,
    allowed_statuses: Sequence[str] = ("PENDING", "GATE_BLOCKED", "PAUSED", "READY_TO_MERGE", "AWAITING_TRIAGE"),
    target_status: str = "RUNNING", ttl_sec: int = DEFAULT_LEASE_TTL_SEC, phase: str = "queued",
    holder_pid: Optional[int] = None, holder_start_us: Optional[int] = None,
    mono_fn: Callable[[], float] = mono_now, boot_id_fn: Callable[[], str] = get_boot_id,
    now_iso_fn: Callable[[], str] = utc_now_iso, is_pid_alive_fn: Optional[Callable[[int], bool]] = None,
    extra_updates: Optional[Dict[str, Any]] = None,
) -> LeaseHandle:
    eff_ttl = max(1, int(ttl_sec))
    eff_pid = os.getpid() if holder_pid is None else int(holder_pid)
    eff_start_us = int(holder_start_us) if holder_start_us is not None else int(get_proc_start_us(eff_pid) or 0)
    eff_boot, now_mono, now_iso = str(boot_id_fn()), float(mono_fn()), str(now_iso_fn())
    expires_mono, new_token = now_mono + float(eff_ttl), secrets.token_hex(16)
    lock_fd, lpath, new_epoch = -1, None, 1

    try:
        with ledger._tx_immediate() as conn:
            row_raw = conn.execute("SELECT * FROM bounties WHERE repo_hash = ? AND id = ?", (repo_hash, bounty_id)).fetchone()
            if row_raw is None:
                raise InvalidStateError("bounty_not_found", f"Bounty '{bounty_id}' not found.", extra={"id": bounty_id})
            row = dict(row_raw)
            cur_status, row_epoch = str(row["status"]), int(row.get("lease_epoch") or 0)
            lease_raw = conn.execute("SELECT * FROM bounty_leases WHERE repo_hash = ? AND bounty_id = ?", (repo_hash, bounty_id)).fetchone()
            existing_epoch, reclaimed_dead = 0, False
            if lease_raw is not None:
                lrow = dict(lease_raw)
                existing_epoch = int(lrow.get("lease_epoch") or 0)
                if not _is_lease_reclaimable(lrow, home_dir=ledger.home_dir, repo_hash=repo_hash, bounty_id=bounty_id, current_boot_id=eff_boot, now_mono=now_mono, is_pid_alive_fn=is_pid_alive_fn)[0]:
                    raise LeaseContentionError(bounty_id, extra={"holderPid": int(lrow.get("holder_pid") or 0), "leaseEpoch": existing_epoch})
                reclaimed_dead = True

            eff_allowed = set(allowed_statuses) | ({"RUNNING"} if reclaimed_dead and cur_status == "RUNNING" else set())
            if cur_status not in eff_allowed:
                raise InvalidStateError("invalid_status_for_claim", f"Cannot claim lease for bounty '{bounty_id}' in status '{cur_status}'.", extra={"id": bounty_id, "status": cur_status})
            validate_status_transition(cur_status, target_status, allow_same=True)
            new_epoch = max(row_epoch, existing_epoch) + 1
            lpath = lease_lock_path(ledger.home_dir, repo_hash, bounty_id, new_epoch)
            try:
                lock_fd = _acquire_epoch_flock(lpath)
            except OSError as exc:
                raise LeaseContentionError(bounty_id, f"Failed to acquire kernel flock for epoch {new_epoch}: {exc}", extra={"leaseEpoch": new_epoch}) from exc

            conn.execute(
                """INSERT INTO bounty_leases (
                    repo_hash, bounty_id, lease_token, lease_epoch, holder_pid, holder_start_us, boot_id, ttl_sec,
                    acquired_mono, heartbeat_mono, expires_mono, acquired_at, heartbeat_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo_hash, bounty_id) DO UPDATE SET
                    lease_token=excluded.lease_token, lease_epoch=excluded.lease_epoch, holder_pid=excluded.holder_pid,
                    holder_start_us=excluded.holder_start_us, boot_id=excluded.boot_id, ttl_sec=excluded.ttl_sec,
                    acquired_mono=excluded.acquired_mono, heartbeat_mono=excluded.heartbeat_mono,
                    expires_mono=excluded.expires_mono, acquired_at=excluded.acquired_at, heartbeat_at=excluded.heartbeat_at""",
                (repo_hash, bounty_id, new_token, new_epoch, eff_pid, eff_start_us, eff_boot, eff_ttl, now_mono, now_mono, expires_mono, now_iso, now_iso),
            )
            updates: Dict[str, Any] = {
                "status": target_status, "lease_epoch": new_epoch, "active_lease_token": new_token,
                "lease_boot_id": eff_boot, "owner_pid": eff_pid, "phase": phase,
                "run_started_at": now_iso, "run_started_mono": now_mono, "heartbeat_at": now_iso,
                "heartbeat_mono": now_mono, "lease_expires_mono": expires_mono, "updated_at": now_iso,
                **(extra_updates or {}),
            }
            cols = ", ".join(f"{k} = ?" for k in updates)
            if conn.execute(f"UPDATE bounties SET {cols} WHERE repo_hash = ? AND id = ? AND lease_epoch = ?", [*updates.values(), repo_hash, bounty_id, row_epoch]).rowcount <= 0:
                raise LeaseContentionError(bounty_id, "Concurrent lease epoch update detected.")
    except BaseException:
        if lock_fd >= 0:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                lock_fd = lock_fd
            try:
                os.close(lock_fd)
            except OSError:
                lock_fd = -1
        raise

    _cleanup_stale_lockfiles(ledger.home_dir, repo_hash, bounty_id, keep_epoch=new_epoch)
    assert lpath is not None
    return LeaseHandle(repo_hash, bounty_id, new_token, new_epoch, eff_boot, eff_pid, eff_start_us, eff_ttl, lpath, lock_fd)


def renew_lease(
    ledger: Any, handle: LeaseHandle, *, ttl_sec: Optional[int] = None, phase: Optional[str] = None,
    heartbeat_source: Optional[str] = None, stdout_bytes: Optional[int] = None, stderr_bytes: Optional[int] = None,
    mono_fn: Callable[[], float] = mono_now, now_iso_fn: Callable[[], str] = utc_now_iso,
) -> float:
    eff_ttl = handle.ttl_sec if ttl_sec is None else max(1, int(ttl_sec))
    now_mono, now_iso = float(mono_fn()), str(now_iso_fn())
    expires_mono = now_mono + float(eff_ttl)
    with ledger._tx_immediate() as conn:
        if conn.execute(
            "UPDATE bounty_leases SET heartbeat_mono = ?, expires_mono = ?, heartbeat_at = ?, ttl_sec = ? WHERE repo_hash = ? AND bounty_id = ? AND lease_token = ? AND lease_epoch = ?",
            (now_mono, expires_mono, now_iso, eff_ttl, handle.repo_hash, handle.bounty_id, handle.lease_token, handle.lease_epoch),
        ).rowcount <= 0:
            raise LeaseFencedError(handle.bounty_id, extra={"leaseEpoch": handle.lease_epoch})
        bu: Dict[str, Any] = {"heartbeat_at": now_iso, "heartbeat_mono": now_mono, "lease_expires_mono": expires_mono, "updated_at": now_iso}
        if phase is not None:
            bu["phase"] = phase
        if heartbeat_source is not None:
            bu["heartbeat_source"] = heartbeat_source
        if stdout_bytes is not None:
            bu["stdout_bytes"] = max(0, int(stdout_bytes))
        if stderr_bytes is not None:
            bu["stderr_bytes"] = max(0, int(stderr_bytes))
        cols = ", ".join(f"{k} = ?" for k in bu)
        if conn.execute(f"UPDATE bounties SET {cols} WHERE repo_hash = ? AND id = ? AND active_lease_token = ? AND lease_epoch = ?", [*bu.values(), handle.repo_hash, handle.bounty_id, handle.lease_token, handle.lease_epoch]).rowcount <= 0:
            raise LeaseFencedError(handle.bounty_id, extra={"leaseEpoch": handle.lease_epoch})
    return expires_mono


def fenced_update_bounty(ledger: Any, repo_hash: str, bounty_id: str, *, lease_token: str, lease_epoch: int, **fields: Any) -> Dict[str, Any]:
    if not fields:
        row = ledger.get_bounty(repo_hash, bounty_id)
        if row is None or str(row.get("active_lease_token") or "") != lease_token or int(row.get("lease_epoch") or 0) != int(lease_epoch):
            raise LeaseFencedError(bounty_id, extra={"leaseEpoch": lease_epoch})
        return row
    sanitized = ledger._prepare_updates(fields)
    with ledger._tx_immediate() as conn:
        cur_row = conn.execute("SELECT status, active_lease_token, lease_epoch FROM bounties WHERE repo_hash = ? AND id = ?", (repo_hash, bounty_id)).fetchone()
        if cur_row is None:
            raise LeaseFencedError(bounty_id, f"Bounty '{bounty_id}' no longer exists.")
        if str(cur_row["active_lease_token"] or "") != lease_token or int(cur_row["lease_epoch"] or 0) != int(lease_epoch):
            raise LeaseFencedError(bounty_id, extra={"expectedEpoch": int(lease_epoch), "actualEpoch": int(cur_row["lease_epoch"] or 0)})
        if "status" in sanitized:
            target = str(sanitized["status"])
            if target not in VALID_STATUSES:
                raise InvalidStateError("invalid_bounty_status", f"Unknown bounty status: {target!r}.")
            validate_status_transition(str(cur_row["status"]), target, allow_same=True)
        cols = ", ".join(f"{k} = ?" for k in sanitized)
        if conn.execute(f"UPDATE bounties SET {cols} WHERE repo_hash = ? AND id = ? AND active_lease_token = ? AND lease_epoch = ?", [*sanitized.values(), repo_hash, bounty_id, lease_token, int(lease_epoch)]).rowcount <= 0:
            raise LeaseFencedError(bounty_id, extra={"leaseEpoch": lease_epoch})
        updated = conn.execute("SELECT * FROM bounties WHERE repo_hash = ? AND id = ?", (repo_hash, bounty_id)).fetchone()
        assert updated is not None
        return dict(updated)


def release_lease(ledger: Any, handle: LeaseHandle, *, clear_active_fields: bool = True) -> bool:
    released = False
    try:
        with ledger._tx_immediate() as conn:
            released = conn.execute("DELETE FROM bounty_leases WHERE repo_hash = ? AND bounty_id = ? AND lease_token = ? AND lease_epoch = ?", (handle.repo_hash, handle.bounty_id, handle.lease_token, handle.lease_epoch)).rowcount > 0
            if clear_active_fields:
                conn.execute("UPDATE bounties SET active_lease_token = '', owner_pid = NULL, active_pgid = NULL, lease_expires_mono = NULL WHERE repo_hash = ? AND id = ? AND active_lease_token = ? AND lease_epoch = ?", (handle.repo_hash, handle.bounty_id, handle.lease_token, handle.lease_epoch))
    finally:
        handle.close()
    return released


def reap_dead_leases(
    ledger: Any, repo_hash: str, *, active_ids: Sequence[str] = (), current_pid: Optional[int] = None,
    mono_fn: Callable[[], float] = mono_now, boot_id_fn: Callable[[], str] = get_boot_id,
    now_iso_fn: Callable[[], str] = utc_now_iso, is_pid_alive_fn: Optional[Callable[[int], bool]] = None,
) -> List[Dict[str, Any]]:
    eff_pid = os.getpid() if current_pid is None else int(current_pid)
    eff_boot, now_mono, now_iso = str(boot_id_fn()), float(mono_fn()), str(now_iso_fn())
    active_lower = {str(bid).lower() for bid in active_ids}
    reaped: List[Dict[str, Any]] = []
    with ledger._tx_immediate() as conn:
        leases = {str(r["bounty_id"]): dict(r) for r in conn.execute("SELECT * FROM bounty_leases WHERE repo_hash = ?", (repo_hash,)).fetchall()}
        bounties = conn.execute("SELECT * FROM bounties WHERE repo_hash = ? AND status IN ('PENDING', 'RUNNING')", (repo_hash,)).fetchall()
        active_bids = {str(r["id"]) for r in bounties}
        for bid, lrow in leases.items():
            if bid not in active_bids:
                conn.execute("DELETE FROM bounty_leases WHERE repo_hash = ? AND bounty_id = ? AND lease_epoch = ?", (repo_hash, bid, int(lrow.get("lease_epoch") or 0)))
        for raw_row in bounties:
            row = dict(raw_row)
            bid = str(row["id"])
            if str(row["status"]) == "PENDING" and str(row.get("phase") or "") == "awaiting_dependencies":
                continue
            lrow = leases.get(bid)
            if lrow is not None:
                is_dead, dead_reason = _is_lease_reclaimable(lrow, home_dir=ledger.home_dir, repo_hash=repo_hash, bounty_id=bid, current_boot_id=eff_boot, now_mono=now_mono, is_pid_alive_fn=is_pid_alive_fn)
            else:
                opid = row.get("owner_pid")
                is_dead = (bid.lower() not in active_lower) if (opid is None or int(opid) == eff_pid) else (not bool((is_pid_alive_fn or pid_is_alive)(int(opid))))
                dead_reason = "interrupted"
            if not is_dead:
                continue
            if lrow is not None:
                conn.execute("DELETE FROM bounty_leases WHERE repo_hash = ? AND bounty_id = ? AND lease_epoch = ?", (repo_hash, bid, int(lrow.get("lease_epoch") or 0)))
            cur = conn.execute(
                """UPDATE bounties SET status = 'GATE_BLOCKED', owner_pid = NULL, active_pgid = NULL,
                   active_lease_token = '', lease_epoch = ?, lease_expires_mono = NULL, phase = '',
                   stop_reason = 'interrupted', summary_line = 'Run interrupted before completion',
                   ready_at = ?, updated_at = ? WHERE repo_hash = ? AND id = ? AND status IN ('PENDING', 'RUNNING')""",
                (int(row.get("lease_epoch") or 0) + 1, row.get("ready_at") or now_iso, now_iso, repo_hash, bid),
            )
            if cur.rowcount > 0:
                row["reap_reason"] = dead_reason
                reaped.append(row)
    return reaped
