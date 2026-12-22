"""Process-group subprocess runner and PID liveness helpers for the Bounty Control Plane."""

from __future__ import annotations

import os
import pathlib
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple


@dataclass(frozen=True)
class CommandResult:
    argv: Tuple[str, ...]
    cwd: str
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    killed_by_sigkill: bool
    duration_ms: int
    timeout_kind: str = ""
    stdout_bytes: int = 0
    stderr_bytes: int = 0


def read_log_file_tail(path: pathlib.Path, *, max_bytes: int = 256_000) -> Tuple[str, int]:
    try:
        total = int(path.stat().st_size)
    except OSError:
        return "", 0
    if total <= 0:
        return "", 0
    try:
        with path.open("rb") as fh:
            if total > max_bytes:
                fh.seek(total - max_bytes)
                return "... (truncated)\n" + fh.read(max_bytes).decode("utf-8", errors="replace"), total
            return fh.read().decode("utf-8", errors="replace"), total
    except OSError:
        return "", total


def _decode_partial(value: Any) -> str:
    if value is None:
        return ""
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)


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


class ProcessGroupRunner:
    def __init__(self, grace_period_sec: float = 5.0) -> None:
        self.grace_period_sec: float = max(0.0, float(grace_period_sec))

    @staticmethod
    def _signal_pgid(pgid: int, sig: int) -> None:
        try:
            os.killpg(pgid, sig)
        except PermissionError:
            try:
                os.kill(pgid, sig)
            except OSError:
                return
        except OSError:
            return

    @staticmethod
    def _pgid_is_alive(pgid: int) -> bool:
        try:
            os.killpg(pgid, 0)
            return True
        except PermissionError:
            return True
        except OSError:
            return False

    def _terminate_pgid(self, pgid: int, proc: subprocess.Popen, *, grace_sec: Optional[float] = None) -> bool:
        eff_grace = self.grace_period_sec if grace_sec is None else max(0.0, float(grace_sec))
        self._signal_pgid(pgid, signal.SIGTERM)
        deadline = time.monotonic() + eff_grace
        while True:
            if proc.poll() is not None and not self._pgid_is_alive(pgid):
                return False
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            time.sleep(min(0.05, rem))
        self._signal_pgid(pgid, signal.SIGKILL)
        try:
            proc.kill()
        except OSError:
            self._signal_pgid(pgid, signal.SIGKILL)
        kill_deadline = time.monotonic() + 1.0
        while self._pgid_is_alive(pgid) and time.monotonic() < kill_deadline:
            time.sleep(0.02)
        return True

    @staticmethod
    def _file_size(path: Optional[pathlib.Path]) -> int:
        try:
            return int(path.stat().st_size) if path is not None else 0
        except OSError:
            return 0

    def run(
        self, argv: Sequence[str], *, cwd: Optional[pathlib.Path] = None,
        env: Optional[Mapping[str, str]] = None, timeout_sec: float = 60.0,
        input_text: Optional[str] = None, stdout_path: Optional[pathlib.Path] = None,
        stderr_path: Optional[pathlib.Path] = None, idle_timeout_sec: Optional[float] = None,
        max_timeout_sec: Optional[float] = None,
        activity_probe_fn: Optional[Callable[[int, float], Optional[str]]] = None,
        on_heartbeat: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_proc_start: Optional[Callable[[subprocess.Popen, int], None]] = None,
        on_pgid_change: Optional[Callable[[Optional[int]], None]] = None,
        is_cancelled_fn: Optional[Callable[[], bool]] = None,
        poll_interval_sec: float = 0.2, probe_interval_sec: float = 2.0, heartbeat_interval_sec: float = 2.5,
    ) -> CommandResult:
        argv_tuple = tuple(str(arg) for arg in argv)
        cwd_str = str(cwd) if cwd is not None else os.getcwd()
        env_dict = dict(env) if env is not None else None
        if any(x is not None for x in (stdout_path, stderr_path, idle_timeout_sec, max_timeout_sec, activity_probe_fn, on_heartbeat, on_proc_start, on_pgid_change, is_cancelled_fn)):
            return self._run_streaming(
                argv_tuple, cwd_str=cwd_str, env_dict=env_dict, timeout_sec=timeout_sec, input_text=input_text,
                stdout_path=stdout_path, stderr_path=stderr_path, idle_timeout_sec=idle_timeout_sec,
                max_timeout_sec=max_timeout_sec, activity_probe_fn=activity_probe_fn, on_heartbeat=on_heartbeat,
                on_proc_start=on_proc_start, on_pgid_change=on_pgid_change, is_cancelled_fn=is_cancelled_fn,
                poll_interval_sec=poll_interval_sec, probe_interval_sec=probe_interval_sec, heartbeat_interval_sec=heartbeat_interval_sec,
            )

        start_mono = time.monotonic()
        proc = subprocess.Popen(
            list(argv_tuple), cwd=cwd_str, env=env_dict,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", start_new_session=True,
        )
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = proc.pid

        timed_out, timeout_kind, killed, stdout, stderr = False, "", False, "", ""
        try:
            stdout, stderr = proc.communicate(input=input_text, timeout=timeout_sec)
        except subprocess.TimeoutExpired as exc:
            timed_out, timeout_kind = True, "ceiling"
            so_part, se_part = _decode_partial(exc.output), _decode_partial(exc.stderr)
            killed = self._terminate_pgid(pgid, proc)
            try:
                ro, re_ = proc.communicate(timeout=2.0)
                stdout, stderr = so_part + _decode_partial(ro), se_part + _decode_partial(re_)
            except subprocess.TimeoutExpired:
                killed = True
                self._signal_pgid(pgid, signal.SIGKILL)
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except (OSError, subprocess.TimeoutExpired):
                    killed = True
                stdout, stderr = so_part, se_part
        except BaseException:
            self._signal_pgid(pgid, signal.SIGKILL)
            try:
                proc.wait(timeout=1.0)
            except (OSError, subprocess.TimeoutExpired):
                self._signal_pgid(pgid, signal.SIGKILL)
            raise

        rc = proc.returncode if proc.returncode is not None else (-9 if killed else (-15 if timed_out else -1))
        return CommandResult(
            argv=argv_tuple, cwd=cwd_str, exit_code=rc, stdout=stdout, stderr=stderr,
            timed_out=timed_out, killed_by_sigkill=killed, duration_ms=max(0, int((time.monotonic() - start_mono) * 1000)),
            timeout_kind=timeout_kind, stdout_bytes=len(stdout.encode("utf-8", errors="replace")), stderr_bytes=len(stderr.encode("utf-8", errors="replace")),
        )

    def _run_streaming(
        self, argv_tuple: Tuple[str, ...], *, cwd_str: str, env_dict: Optional[Dict[str, str]],
        timeout_sec: float, input_text: Optional[str], stdout_path: Optional[pathlib.Path],
        stderr_path: Optional[pathlib.Path], idle_timeout_sec: Optional[float], max_timeout_sec: Optional[float],
        activity_probe_fn: Optional[Callable[[int, float], Optional[str]]],
        on_heartbeat: Optional[Callable[[Dict[str, Any]], None]],
        on_proc_start: Optional[Callable[[subprocess.Popen, int], None]],
        on_pgid_change: Optional[Callable[[Optional[int]], None]],
        is_cancelled_fn: Optional[Callable[[], bool]],
        poll_interval_sec: float, probe_interval_sec: float, heartbeat_interval_sec: float,
    ) -> CommandResult:
        if is_cancelled_fn is not None and is_cancelled_fn():
            return CommandResult(argv_tuple, cwd_str, -15, "", "Cancelled before execution.", False, False, 0)

        eff_max = max(0.05, float(max_timeout_sec if max_timeout_sec is not None else timeout_sec))
        eff_idle = min(max(0.05, float(idle_timeout_sec if idle_timeout_sec is not None else eff_max)), eff_max)
        eff_poll = max(0.02, min(float(poll_interval_sec), eff_idle / 4.0, eff_max / 4.0))
        eff_probe = max(0.1, min(float(probe_interval_sec), eff_idle / 3.0))
        eff_hb = max(0.25, float(heartbeat_interval_sec))

        tmp_dir: Optional[pathlib.Path] = None
        if stdout_path is None or stderr_path is None:
            tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="agent-lens-stream-"))
        out_p = stdout_path or (tmp_dir / "stdout.log")  # type: ignore[operator]
        err_p = stderr_path or (tmp_dir / "stderr.log")  # type: ignore[operator]
        out_p.parent.mkdir(parents=True, exist_ok=True)
        err_p.parent.mkdir(parents=True, exist_ok=True)

        start_mono = time.monotonic()
        with out_p.open("wb", buffering=0) as ofh, err_p.open("wb", buffering=0) as efh:
            proc = subprocess.Popen(
                list(argv_tuple), cwd=cwd_str, env=env_dict,
                stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                stdout=ofh, stderr=efh, start_new_session=True,
            )
        if input_text is not None and proc.stdin is not None:
            try:
                proc.stdin.write(input_text.encode("utf-8"))
            except OSError:
                input_text = None
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    input_text = None

        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = proc.pid
        if on_proc_start is not None:
            on_proc_start(proc, pgid)
        if on_pgid_change is not None:
            on_pgid_change(pgid)

        timed_out, timeout_kind, killed = False, "", False
        last_act_mono, last_act_src = start_mono, "spawn"
        last_out_sz = last_err_sz = 0
        last_probe_mono, last_hb_mono = start_mono, 0.0

        def _emit_hb(now_val: float, force: bool = False) -> None:
            nonlocal last_hb_mono
            if on_heartbeat is None or (not force and (now_val - last_hb_mono) < eff_hb):
                return
            last_hb_mono = now_val
            on_heartbeat({
                "source": last_act_src, "elapsed_sec": max(0.0, now_val - start_mono),
                "idle_sec": max(0.0, now_val - last_act_mono), "stdout_bytes": last_out_sz, "stderr_bytes": last_err_sz,
            })

        def _check_io_or_probe(now_val: float, force_probe: bool = False) -> bool:
            nonlocal last_out_sz, last_err_sz, last_act_mono, last_act_src, last_probe_mono
            seen = False
            os_sz = self._file_size(out_p)
            if os_sz > last_out_sz:
                last_out_sz, last_act_mono, last_act_src, seen = os_sz, now_val, "stdout", True
            es_sz = self._file_size(err_p)
            if es_sz > last_err_sz:
                last_err_sz, last_act_mono, last_act_src, seen = es_sz, now_val, "stderr", True
            if activity_probe_fn is not None and (force_probe or (now_val - last_probe_mono) >= eff_probe):
                last_probe_mono = now_val
                if (src := activity_probe_fn(pgid, max(0.0, now_val - start_mono))):
                    last_act_mono, last_act_src, seen = now_val, str(src), True
            return seen

        try:
            _emit_hb(start_mono, force=True)
            while proc.poll() is None:
                if is_cancelled_fn is not None and is_cancelled_fn():
                    killed = self._terminate_pgid(pgid, proc, grace_sec=0.5)
                    break
                now = time.monotonic()
                seen = _check_io_or_probe(now)
                elapsed, idle_elapsed = now - start_mono, now - last_act_mono
                _emit_hb(now, force=seen and (now - last_hb_mono) >= 0.5)
                if elapsed >= eff_max:
                    timed_out, timeout_kind, killed = True, "ceiling", self._terminate_pgid(pgid, proc)
                    break
                if idle_elapsed >= eff_idle:
                    if _check_io_or_probe(now, force_probe=True):
                        continue
                    timed_out, timeout_kind, killed = True, "idle", self._terminate_pgid(pgid, proc)
                    break
                time.sleep(min(eff_poll, max(0.01, eff_max - elapsed), max(0.01, eff_idle - idle_elapsed)))
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                killed = True
                self._signal_pgid(pgid, signal.SIGKILL)
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    killed = True
        except BaseException:
            self._terminate_pgid(pgid, proc, grace_sec=0.2)
            try:
                proc.wait(timeout=1.0)
            except (OSError, subprocess.TimeoutExpired):
                self._signal_pgid(pgid, signal.SIGKILL)
            raise
        finally:
            if on_pgid_change is not None:
                on_pgid_change(None)

        out_text, out_b = read_log_file_tail(out_p)
        err_text, err_b = read_log_file_tail(err_p)
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        rc = proc.returncode if proc.returncode is not None else (-9 if killed else (-15 if timed_out else -1))
        return CommandResult(argv_tuple, cwd_str, rc, out_text, err_text, timed_out, killed, max(0, int((time.monotonic() - start_mono) * 1000)), timeout_kind, out_b, err_b)

    def run_shell(self, cmd: str, *, cwd: pathlib.Path, **kwargs: Any) -> CommandResult:
        kwargs.setdefault("timeout_sec", 300.0)
        return self.run(["/bin/sh", "-c", cmd], cwd=cwd, **kwargs)
