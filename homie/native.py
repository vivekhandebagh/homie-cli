"""Run jobs as plain processes, outside Docker.

Docker can't reach Apple GPUs, so Macs share theirs this way. There is no
sandbox: the job runs as the machine owner's user with access to their files
and network. It's off unless the owner sets allow_native_runs, and only makes
sense between people who trust each other's code.
"""

import codecs
import os
import signal
import subprocess
import threading
from typing import Callable, Optional

from .container import Execution

# Passed through from the worker's environment; everything else is dropped
_KEEP_ENV = ("PATH", "LANG", "LC_ALL", "TERM", "TMPDIR", "SYSTEMROOT", "USER", "LOGNAME")


class NativeExecutor:
    def __init__(self):
        self._procs: dict[str, subprocess.Popen] = {}
        self._lock = threading.Lock()

    def run(
        self,
        job_id: str,
        command: list[str],
        cwd: str,
        environment: dict[str, str],
        home: str,
        on_output: Callable[[str, str], None],
        timeout: Optional[int],
    ) -> Execution:
        env = {k: os.environ[k] for k in _KEEP_ENV if k in os.environ}
        env.update({
            "HOME": home,
            "XDG_CACHE_HOME": os.path.join(home, ".cache"),
            "MPLCONFIGDIR": os.path.join(home, ".matplotlib"),
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTORCH_ENABLE_MPS_FALLBACK": "1",  # ops MPS lacks fall back to CPU instead of failing
        })
        env.update(environment)

        proc = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,  # own process group, so stop() reaches child processes too
        )
        with self._lock:
            self._procs[job_id] = proc

        def pump(pipe, name):
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            for chunk in iter(lambda: pipe.read1(65536), b""):
                text = decoder.decode(chunk)
                if text:
                    on_output(name, text)
            tail = decoder.decode(b"", final=True)
            if tail:
                on_output(name, tail)

        readers = [
            threading.Thread(target=pump, args=(proc.stdout, "stdout"), daemon=True),
            threading.Thread(target=pump, args=(proc.stderr, "stderr"), daemon=True),
        ]
        for r in readers:
            r.start()

        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            self._signal(proc, signal.SIGKILL)
            proc.wait()
        finally:
            with self._lock:
                self._procs.pop(job_id, None)
        for r in readers:
            r.join(timeout=10)
        code = proc.returncode
        # Report signals like Docker does (128 + signal number)
        return Execution(exit_code=128 - code if code < 0 else code, timed_out=timed_out)

    @staticmethod
    def _signal(proc: subprocess.Popen, sig) -> None:
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.send_signal(sig)
            except Exception:
                pass

    def stop(self, job_id: str, grace: int) -> bool:
        with self._lock:
            proc = self._procs.get(job_id)
        if proc is None:
            return False
        self._signal(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            self._signal(proc, signal.SIGKILL)
        return True

    def kill_job(self, job_id: str) -> bool:
        with self._lock:
            proc = self._procs.get(job_id)
        if proc is None:
            return False
        self._signal(proc, signal.SIGKILL)
        return True
