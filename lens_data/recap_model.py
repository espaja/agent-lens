"""Small, single-flight client for the user's offline Qwen MLX installation."""

from __future__ import annotations

import atexit
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import threading

from .session_archive import archive_path

_SANDBOX = Path("/usr/bin/sandbox-exec")
_BUNDLE = "Qwen3.5-9B-4bit"
_IDLE_SECONDS = 8
_LOCK = threading.Lock()


def installation(home: Path):
    # A home supplied for an import, fixture or diagnostic is never a source
    # of executable code. Use only this user's installed runtime on macOS.
    if sys.platform != "darwin" or home.resolve() != Path.home().resolve() or not _SANDBOX.is_file():
        return None
    root = home / ".local/share/agent-lens-models" / _BUNDLE
    runtime = root / "runtime/bin/python"
    try:
        info = root.stat()
        if (root.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o022
                or not runtime.is_file() or not os.access(runtime, os.X_OK)
                or not (root / "model/config.json").is_file()):
            return None
    except OSError:
        return None
    return root


class LocalModel:
    """Share weights briefly between visible turns. Never share the model's conversation state."""

    def __init__(self):
        self.process = None
        self.scratch = None
        self.release = None

    def _start(self, home: Path):
        root = installation(home)
        if not root:
            raise OSError("Offline model unavailable")
        self.scratch = tempfile.TemporaryDirectory(prefix="backread-recap-")
        tmp = self.scratch.name
        env = {
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": tmp, "TMPDIR": tmp + "/",
            "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8", "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1",
            "DO_NOT_TRACK": "1", "TOKENIZERS_PARALLELISM": "false",
        }
        protected = [archive_path(home).parent, home / ".codex", home / ".claude", home / ".gemini"]
        profile = "(version 1)(allow default)(deny network*)"
        for folder in protected:
            profile += '(deny file-read* file-write* (subpath ' + json.dumps(str(folder.resolve())) + '))'
        profile += '(deny file-write* (subpath ' + json.dumps(str(root.resolve())) + '))'
        self.process = subprocess.Popen(
            [str(_SANDBOX), "-p", profile, str(root / "runtime/bin/python"), "-I", "-B",
             str(Path(__file__).with_name("_recap_worker.py").resolve()), str(root / "model")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, cwd=tmp, close_fds=True,
        )

    def _stop(self):
        if self.release:
            self.release.cancel()
            self.release = None
        if self.process is not None:
            worker, self.process = self.process, None
            with worker:
                if worker.poll() is None:
                    worker.terminate()
                    try:
                        worker.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        worker.kill()
        if self.scratch:
            self.scratch.cleanup()
            self.scratch = None

    def close(self):
        with _LOCK:
            self._stop()

    def _idle(self):
        with _LOCK:
            if self.release is threading.current_thread():
                self._stop()

    def complete(self, home: Path, messages: list) -> str:
        with _LOCK:
            try:
                if self.process is None or self.process.poll() is not None:
                    self._stop()
                    self._start(home)
                worker = self.process
                worker.stdin.write(json.dumps(messages, ensure_ascii=False).encode("utf-8") + b"\n")
                worker.stdin.flush()
                if not select.select([worker.stdout], [], [], 75)[0]:
                    raise TimeoutError("Summary deadline exceeded")
                line = worker.stdout.readline(16385)
                if not line.endswith(b"\n"):
                    raise OSError("Incomplete summary")
                result = json.loads(line)
                if not isinstance(result, str):
                    raise ValueError("Malformed summary")
            except subprocess.SubprocessError as exc:
                self._stop()
                raise OSError("Offline summarizer could not start") from exc
            except (OSError, ValueError):
                self._stop()
                raise
            if self.release:
                self.release.cancel()
            self.release = threading.Timer(_IDLE_SECONDS, self._idle)
            self.release.daemon = True
            self.release.start()
            return result


model = LocalModel()
atexit.register(model.close)
