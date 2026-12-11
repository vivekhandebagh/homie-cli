"""Sees one run through to the end, in a background process.

    python -m homie.supervisor <run_id>

It waits for a suitable peer, uploads what that peer is missing, streams the
job's output into the run's event log, keeps a local copy of the job's
checkpoints, and when a peer disappears or shuts down, starts the next
attempt elsewhere from the latest checkpoint. `homie run` only follows the
event log, so closing the terminal or Ctrl+C never stops the run.
"""

import os
import queue
import secrets
import socket
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Optional

from .compat import force_unlink
from .blobs import BlobStore
from .bundle import SKIP_DIRS, human_bytes
from .client import Client, ConnectionLost, PeerError, describe_connect_error
from .config import homie_dir, load_config
from .history import append_job_start, update_job_completion
from .jobs import Job, JobResult, safe_relpath
from .protocol import ErrorCode
from .runs import EventLog, RunSpec, RunState, cancel_requested, run_dir
from .scheduler import Peer, PeerSource, Requirements, choose, why_none

QUEUE_POLL = 5.0
RECONNECT_DELAY = 3.0
MAX_INFRA_FAILURES = 30
STATE_SAVE_INTERVAL = 2.0

# Peer refused before running anything: try someone else for a while (seconds)
COOLDOWN = {
    ErrorCode.BUSY: 15,
    ErrorCode.DRAINING: 120,
    ErrorCode.UNSUPPORTED: 600,
    ErrorCode.DISK_FULL: 600,
    ErrorCode.MISSING_BLOBS: 5,
    ErrorCode.VERSION: 3600,
    ErrorCode.AUTH: 3600,
    ErrorCode.INTERNAL: 120,
    "connect": 60,
}


class _Addr:
    """Enough of a Peer to talk to it."""

    def __init__(self, name: str, ip: str, port: int):
        self.name, self.ip, self.port = name, ip, port


class CheckpointSync:
    """Downloads checkpoint files as the job saves them, newest version per path."""

    def __init__(self, sup: "Supervisor"):
        self.sup = sup
        self._q: "queue.Queue" = queue.Queue()
        self._pending = 0
        self._cv = threading.Condition()
        threading.Thread(target=self._loop, daemon=True).start()

    def enqueue(self, peer, job_id: str, token: str, event: dict) -> None:
        with self._cv:
            self._pending += 1
        self._q.put((peer, job_id, token, event))

    def _loop(self) -> None:
        while True:
            peer, job_id, token, event = self._q.get()
            try:
                self._apply(peer, job_id, token, event)
            except Exception as e:
                self.sup.log.append("warn", f"Couldn't copy checkpoint {event.get('path')}: {e}")
            finally:
                with self._cv:
                    self._pending -= 1
                    self._cv.notify_all()

    def _apply(self, peer, job_id: str, token: str, event: dict) -> None:
        state = self.sup.state
        rel = safe_relpath(event["path"])
        dest = run_dir(state.run_id) / "checkpoints" / rel
        if event.get("deleted"):
            with state._lock:
                state.checkpoints.pop(rel, None)
            try:
                force_unlink(dest)
            except OSError:
                pass
            return
        h, size = event["hash"], int(event["size"])
        with state._lock:
            if state.checkpoints.get(rel, [None])[0] == h:
                return
        self.sup.client.fetch(peer, job_id, token, h, self.sup.store)
        self.sup.store.copy_out(h, dest)
        with state._lock:
            state.checkpoints[rel] = [h, size]
        state.save()
        self.sup.log.append("ckpt", f"{rel} ({human_bytes(size)})", path=rel, size=size)

    def flush(self, timeout: float) -> bool:
        deadline = time.time() + timeout
        with self._cv:
            while self._pending and time.time() < deadline:
                self._cv.wait(timeout=1.0)
            return self._pending == 0


class Supervisor:
    def __init__(self, run_id: str):
        self.config = load_config()
        self.spec = RunSpec.load(run_id)
        self.state = RunState.load(run_id) or RunState(run_id=run_id)
        self.req = Requirements.from_dict(self.spec.needs)
        self.log = EventLog(run_id)
        self.store = BlobStore(homie_dir() / "cache" / "blobs")
        self.client = Client(self.config)
        self.peers = PeerSource(self.config)
        self.ckpt = CheckpointSync(self)
        self.cooldown: dict[str, float] = {}
        self.infra_failures = 0
        self.last_error = ""
        self._current: Optional[tuple] = None  # (addr, job_id, token) of the attempt in progress
        self._kill_sent = False
        self._last_kill_try = 0.0
        self._last_save = 0.0
        self._reap_lock = threading.Lock()

    # ------------------------------------------------------------------

    def run(self) -> None:
        import psutil
        self.state.pid = os.getpid()
        self.state.pid_started = psutil.Process().create_time()
        self.state.save()
        threading.Thread(target=self._housekeeping, daemon=True).start()
        try:
            self._main()
        except Exception as e:
            traceback.print_exc()
            self._finish("failed", error=f"Supervisor crashed: {type(e).__name__}: {e}")
        finally:
            self.peers.close()

    def _main(self) -> None:
        # A restarted supervisor first tries to pick the current attempt back up
        if self.state.job_id and self.state.status in ("starting", "running") and self.state.peer_ip:
            addr = _Addr(self.state.peer, self.state.peer_ip, self.state.peer_port)
            self.state.offset = max(self.state.offset, self._logged_offset(self.state.job_id))
            self.log.append("info", f"Reconnecting to {addr.name} (attempt {self.state.attempt})")
            if self._handle(self._follow(addr, None, self.state.job_id, self.state.job_token or ""), addr):
                return

        while True:
            if cancel_requested(self.state.run_id):
                self._finish("killed", error="Killed before it started")
                return
            if self.state.attempt > self.spec.max_attempts:
                self._finish("failed", error=f"Gave up after {self.spec.max_attempts} attempts ({self.last_error})")
                return
            if self.infra_failures >= MAX_INFRA_FAILURES:
                self._finish("failed", error=f"Too many failures reaching peers; last: {self.last_error}")
                return
            choice = self._wait_for_peer()
            if choice is None:
                continue  # cancelled or timed out; the checks above end the run
            peer, runtime = choice
            outcome = self._attempt(peer, runtime)
            if self._handle(outcome, peer):
                return

    # ------------------------------------------------------------------
    # Picking a peer
    # ------------------------------------------------------------------

    def _wait_for_peer(self) -> Optional[tuple[Peer, str]]:
        announced = None
        waiting_since = time.time()
        while True:
            if cancel_requested(self.state.run_id):
                return None
            now = time.time()
            avoid = {name for name, until in self.cooldown.items() if until > now}
            peers = self.peers.peers()
            choice = choose(peers, self.req, avoid)
            if choice:
                return choice
            why = why_none(peers, self.req, avoid)
            if why != announced:
                self._set(status="queued", message=f"Waiting for a {self.req.describe()} peer: {why}")
                self.log.append("wait", self.state.message)
                announced = why
            if self.spec.queue_timeout and now - waiting_since > self.spec.queue_timeout:
                self._finish("failed", error=f"No suitable peer within {self.spec.queue_timeout}s ({why})")
                sys.exit(0)
            time.sleep(QUEUE_POLL)

    # ------------------------------------------------------------------
    # One attempt
    # ------------------------------------------------------------------

    def _build_job(self, runtime: str) -> Job:
        s = self.spec
        self.state.submissions += 1
        return Job(
            job_id=f"{s.run_id}.{self.state.submissions}",
            run_id=s.run_id,
            sender=self.config.name,
            entry=s.entry,
            manifest={p: h for p, (h, _) in s.manifest.items()},
            args=list(s.args),
            attempt=self.state.attempt,
            cwd=s.cwd,
            image=s.image,
            runtime=runtime,
            requirements=s.requirements,
            env_id=s.env_ids.get(runtime, ""),
            data_manifest={p: h for p, (h, _) in s.data_manifest.items()},
            data_id=s.data_id,
            checkpoint_manifest={p: h for p, (h, _) in self._checkpoints().items()},
            require_gpu=self.req.gpu and runtime == "docker",
            network=self.req.network,
            environment=dict(s.environment),
        )

    def _checkpoints(self) -> dict:
        with self.state._lock:
            return dict(self.state.checkpoints)

    def _sources(self) -> dict[str, tuple[int, str]]:
        """hash -> (size, local path) for everything a job may need."""
        src = {}
        fallbacks = [(rel, h, size, Path(self.spec.project_root) / rel) for rel, (h, size) in self.spec.manifest.items()]
        fallbacks += [(rel, h, size, run_dir(self.state.run_id) / "checkpoints" / rel)
                      for rel, (h, size) in self._checkpoints().items()]
        for rel, h, size, backup in fallbacks:
            if not self.store.has(h) and backup.is_file():
                # The cache was pruned: restore from the project / run folder if still identical
                try:
                    self.store.put_file(backup, known_hash=h)
                except Exception:
                    pass
            src[h] = (size, str(self.store.path(h)))
        root = Path(self.spec.data_root) if self.spec.data_root else None
        for rel, (h, size) in self.spec.data_manifest.items():
            src.setdefault(h, (size, str(root / rel)))
        return src

    def _attempt(self, peer: Peer, runtime: str) -> tuple:
        addr = _Addr(peer.name, peer.ip, peer.port)
        job = self._build_job(runtime)
        job.token = secrets.token_hex(16)
        self._set(status="uploading", peer=peer.name, peer_ip=peer.ip, peer_port=peer.port,
                  job_id=None, job_token=None, offset=0, message=f"Sending files to {peer.name}")

        # ---- upload what the peer is missing -------------------------
        sources = self._sources()
        try:
            missing = self.client.missing(addr, list(job.all_hashes()))
            items = []
            for h in missing:
                size, path = sources[h]
                if not os.path.exists(path):
                    return ("fatal", f"{path} is gone (needed by this run, and no longer in the cache)")
                items.append((h, size, path))
            total = sum(i[1] for i in items)
            if items:
                self.log.append("info", f"Uploading {len(items)} file(s) ({human_bytes(total)}) to {peer.name}",
                                upload_bytes=total, upload_files=len(items), peer=peer.name)
            else:
                self.log.append("info", f"{peer.name} already has all {len(sources)} file(s)",
                                upload_bytes=0, upload_files=0, peer=peer.name)
            self._upload(addr, items, total)
        except OSError as e:
            return ("refused", "connect", describe_connect_error(peer.name, peer.ip, peer.port, e))
        except PeerError as e:
            if "changed while being sent" in str(e) or "shrank" in str(e):
                return ("fatal", f"{e}. Data files must not change while a run uses them.")
            return ("refused", e.code or ErrorCode.INTERNAL, str(e))

        # ---- submit and follow ---------------------------------------
        try:
            sock = self.client.submit(addr, job)
        except OSError as e:
            return ("refused", "connect", describe_connect_error(peer.name, peer.ip, peer.port, e))
        self._set(status="starting", job_id=job.job_id, job_token=job.token, offset=0,
                  started=self.state.started or time.time(), message=f"Starting on {peer.name}")
        self.state.attempts.append({"attempt": self.state.attempt, "peer": peer.name, "start": time.time()})
        append_job_start(
            job_id=job.job_id, sender=job.sender, peer=peer.name, filename=job.entry, args=job.args,
            image=job.image, require_gpu=self.req.gpu, role="mooch",
        )
        return self._follow(addr, sock, job.job_id, job.token)

    def _upload(self, addr: _Addr, items: list, total: int) -> None:
        if not items:
            return
        sent = [0, 0]  # bytes, last reported bucket

        def progress(n: int) -> None:
            sent[0] += n
            if total > 50 * 1024 * 1024:
                bucket = int(sent[0] * 10 / total)
                if bucket > sent[1]:
                    sent[1] = bucket
                    self.log.append("info", f"  {bucket * 10}% ({human_bytes(sent[0])} of {human_bytes(total)})")

        self.client.upload(addr, items, progress)

    def _follow(self, addr: _Addr, sock: Optional[socket.socket], job_id: str, token: str) -> tuple:
        """Stream events until a result; re-attach through drops; give up if the peer is gone."""
        received = [self.state.offset]
        self._current = (addr, job_id, token)
        self._kill_sent = False
        lost_since = None
        last_data = time.time()
        try:
            while True:
                if sock is None:
                    try:
                        sock = self.client.attach(addr, job_id, token, received[0])
                    except OSError as e:
                        last_error = str(e)
                        lost_since = lost_since or time.time()
                        if time.time() - lost_since > self.spec.lost_after:
                            return ("lost", f"{addr.name} unreachable for {int(time.time() - lost_since)}s ({last_error})")
                        time.sleep(RECONNECT_DELAY)
                        continue
                try:
                    for kind, data in self.client.events(sock, received):
                        last_data = time.time()
                        if lost_since:
                            self.log.append("info", f"Reconnected to {addr.name}")
                            lost_since = None
                        if kind == "result":
                            return ("result", data, sock)
                        self._on_event(addr, job_id, token, kind, data, received[0])
                except ConnectionLost as e:
                    try:
                        sock.close()
                    except OSError:
                        pass
                    sock = None
                    last_error = str(e)
                    if lost_since is None:
                        # The silence before the drop was noticed counts too
                        lost_since = last_data
                        self.log.append("warn", f"Lost connection to {addr.name} ({e}); reconnecting...")
                    elif time.time() - lost_since > self.spec.lost_after:
                        # Connections open but die at once (a proxy or NAT in front of a dead peer)
                        return ("lost", f"{addr.name} unreachable for {int(time.time() - lost_since)}s ({last_error})")
                    time.sleep(RECONNECT_DELAY)
        finally:
            self._current = None

    def _on_event(self, addr: _Addr, job_id: str, token: str, kind: str, data, offset: int) -> None:
        if kind in ("out", "err"):
            # j/o let a restarted supervisor skip events it already logged
            self.log.append(kind, data, peer=addr.name, j=job_id, o=offset)
        elif kind == "status":
            phase = data.get("phase")
            if phase == "building" and data.get("log"):
                self.log.append("build", data["log"], peer=addr.name)
            elif phase == "running" and self.state.status != "running":
                self.infra_failures = 0  # it reached a peer and started: earlier refusals don't count
                where = f"{addr.name}" + (" (native)" if data.get("runtime") == "native" else "")
                resumed = " from checkpoint" if self.state.checkpoints else ""
                self._set(status="running", message=f"Running on {where}")
                self.log.append("start", f"Running on {where}, attempt {self.state.attempt}{resumed}",
                                peer=addr.name, attempt=self.state.attempt)
        elif kind == "checkpoint":
            self.ckpt.enqueue(addr, job_id, token, data)
        elif kind == "note":
            self.log.append("warn", f"{data.get('skipped', 0)} output chunk(s) were dropped by {addr.name}")
        self.state.offset = offset
        if time.time() - self._last_save > STATE_SAVE_INTERVAL:
            self.state.save()
            self._last_save = time.time()

    # ------------------------------------------------------------------
    # Deciding what happens next
    # ------------------------------------------------------------------

    def _handle(self, outcome: tuple, peer) -> bool:
        """Act on an attempt's outcome; True when the run is over."""
        kind = outcome[0]
        name = peer.name

        if kind == "fatal":
            self._finish("failed", error=outcome[1])
            return True

        if kind == "refused":
            code, message = outcome[1], outcome[2]
            self._refused(name, code, message)
            return False

        if kind == "lost":
            self.ckpt.flush(timeout=30)
            with self.state._lock:
                self.state.zombies.append({"name": name, "ip": peer.ip, "port": peer.port,
                                           "job_id": self.state.job_id, "token": self.state.job_token})
            if cancel_requested(self.state.run_id):
                self._finish("killed", error="Killed (the peer was unreachable; it will be stopped when it's back)")
                return True
            self._end_attempt("lost")
            self.cooldown[name] = time.time() + 300
            self.log.append("warn", f"{outcome[1]}. {self._resume_note()}")
            self.last_error = outcome[1]
            self._next_attempt()
            return False

        result: JobResult = outcome[1]
        sock = outcome[2]
        try:
            return self._handle_result(result, peer)
        finally:
            try:
                sock.close()  # tells a draining peer we're done downloading
            except OSError:
                pass

    def _handle_result(self, result: JobResult, peer) -> bool:
        name = peer.name
        code = result.error_code
        addr = _Addr(peer.name, peer.ip, peer.port)
        job_id = result.job_id if result.job_id not in ("", "error") else self.state.job_id
        token = self.state.job_token or ""

        if code in COOLDOWN and code not in (ErrorCode.INTERNAL,) or (code == ErrorCode.INTERNAL and self.state.status != "running"):
            if self.state.attempts and self.state.attempts[-1].get("end") is None and self.state.job_id == job_id:
                self.state.attempts.pop()  # it never really started
            self._finish_history(job_id, result)
            self._refused(name, code, result.error or code)
            return False

        self._finish_history(job_id, result)
        self._collect_checkpoints(addr, job_id, token, result)

        if code == ErrorCode.KILLED and cancel_requested(self.state.run_id):
            self._download_outputs(addr, job_id, token, result)
            self._finish("killed", error="Killed", exit_code=result.exit_code)
            return True

        if code in (ErrorCode.PREEMPTED, ErrorCode.KILLED, ErrorCode.NOT_FOUND, ErrorCode.INTERNAL):
            why = {
                ErrorCode.PREEMPTED: f"{name} is shutting down",
                ErrorCode.KILLED: f"{name}'s owner stopped the job",
                ErrorCode.NOT_FOUND: f"{name} restarted and lost the job",
                ErrorCode.INTERNAL: f"{name} hit an error ({result.error})",
            }[code]
            self._end_attempt(code)
            self.cooldown[name] = time.time() + (60 if code == ErrorCode.PREEMPTED else 600)
            self.log.append("warn", f"{why}. {self._resume_note()}")
            self.last_error = why
            self._next_attempt()
            return False

        if code == ErrorCode.TIMEOUT:
            self._end_attempt("timeout")
            if self._made_progress():
                self.cooldown[name] = time.time() + 3600
                self.log.append("warn", f"{result.error}. {self._resume_note()}")
                self.last_error = result.error
                self._next_attempt()
                return False
            self._download_outputs(addr, job_id, token, result)
            self._finish("failed", error=f"{result.error}; no checkpoint was saved, so it can't continue elsewhere",
                         exit_code=result.exit_code)
            return True

        if code in (ErrorCode.BUILD_FAILED, ErrorCode.OOM, ErrorCode.BAD_REQUEST):
            self._end_attempt(code)
            self._download_outputs(addr, job_id, token, result)
            self._finish("failed", error=result.error, exit_code=result.exit_code)
            return True

        # The script ran to completion
        self._end_attempt("ok" if result.exit_code == 0 else f"exit {result.exit_code}")
        self._download_outputs(addr, job_id, token, result)
        if result.exit_code == 0 and not result.error:
            self._finish("succeeded", exit_code=0, runtime=result.runtime_seconds)
            return True
        retries_used = sum(1 for a in self.state.attempts if str(a.get("outcome", "")).startswith("exit "))
        if retries_used <= self.spec.retries:
            self.log.append("warn", f"Exited with code {result.exit_code}; retrying ({retries_used}/{self.spec.retries})")
            self._next_attempt()
            return False
        self._finish("failed", error=result.error or f"Exit code {result.exit_code}", exit_code=result.exit_code)
        return True

    def _refused(self, name: str, code: str, message: str) -> None:
        self.cooldown[name] = time.time() + COOLDOWN.get(code, 60)
        if code != ErrorCode.BUSY:
            self.infra_failures += 1
            self.log.append("warn", f"{message}; trying another peer")
        self.last_error = message
        self._set(status="queued", peer=None, job_id=None)

    def _resume_note(self) -> str:
        if self.state.checkpoints:
            newest = max(self.state.checkpoints)
            return f"Continuing elsewhere from checkpoints ({len(self.state.checkpoints)} file(s), e.g. {newest})"
        return "Restarting elsewhere (no checkpoints saved yet)"

    def _made_progress(self) -> bool:
        return any(e.get("k") == "ckpt" for e in self._attempt_events())

    def _attempt_events(self) -> list:
        from .runs import read_events
        events, _ = read_events(self.state.run_id)
        start = 0
        for i, e in enumerate(events):
            if e.get("k") == "start":
                start = i
        return events[start:]

    def _next_attempt(self) -> None:
        self._set(attempt=self.state.attempt + 1, status="queued", peer=None, job_id=None, offset=0)

    def _end_attempt(self, outcome: str) -> None:
        if self.state.attempts and self.state.attempts[-1].get("end") is None:
            self.state.attempts[-1]["end"] = time.time()
            self.state.attempts[-1]["outcome"] = outcome
        self.state.save()

    def _finish_history(self, job_id: Optional[str], result: JobResult) -> None:
        if job_id:
            update_job_completion(
                job_id=job_id, exit_code=result.exit_code, runtime_seconds=result.runtime_seconds,
                error=result.error, output_file_count=len(result.outputs),
            )

    # ------------------------------------------------------------------
    # Files coming back
    # ------------------------------------------------------------------

    def _collect_checkpoints(self, addr: _Addr, job_id: str, token: str, result: JobResult) -> None:
        final = result.checkpoints
        if not final and not result.outputs and result.error_code in (ErrorCode.NOT_FOUND,):
            return
        have = self._checkpoints()
        for rel, (h, size) in final.items():
            if have.get(rel, [None])[0] != h:
                self.ckpt.enqueue(addr, job_id, token, {"path": rel, "hash": h, "size": size})
        for rel in have:
            if final and rel not in final:
                self.ckpt.enqueue(addr, job_id, token, {"path": rel, "deleted": True})
        self.ckpt.flush(timeout=600)

    def _output_target(self, out_root: Path, rel: str) -> tuple[Optional[Path], str]:
        """Where an output file may be written locally, or (None, reason).

        Outputs come from another machine, so they never go into hidden or
        tool folders (.git, .venv, ...), never through a symlink, and never
        replace a file you sent: changed sources are saved next to it.
        """
        parts = rel.split("/")
        if any(p.startswith(".") or p in SKIP_DIRS for p in parts):
            return None, "hidden or tool folders aren't written to"
        d = out_root
        for part in parts[:-1]:
            d = d / part
            if d.is_symlink() or (d.exists() and not d.is_dir()):
                return None, f"{d} is a symlink or not a folder"
        target = out_root / rel
        if target.is_symlink():
            return None, "it's a symlink locally"
        if rel in self.spec.manifest:
            alt = target.with_name(f"{target.name}.from-{self.spec.run_id}")
            return alt, f"the job changed {rel}, a file you sent; saved as {alt.name} instead"
        return target, ""

    def _download_outputs(self, addr: _Addr, job_id: str, token: str, result: JobResult) -> None:
        if not result.outputs:
            return
        out_root = Path(self.spec.output_dir or self.spec.project_root)
        saved = []
        total = sum(size for _, size in result.outputs.values())
        if total > 50 * 1024 * 1024:
            self.log.append("info", f"Downloading {len(result.outputs)} output file(s) ({human_bytes(total)})")
        for rel, (h, size) in sorted(result.outputs.items()):
            try:
                rel = safe_relpath(rel)
                target, note = self._output_target(out_root, rel)
                if target is None:
                    self.log.append("warn", f"Not saving {rel}: {note}")
                    continue
                if note:
                    self.log.append("warn", note)
                self.client.fetch(addr, job_id, token, h, self.store)
                self.store.copy_out(h, target)
                saved.append(str(target.relative_to(out_root)))
            except Exception as e:
                self.log.append("warn", f"Couldn't download {rel}: {e}")
        with self.state._lock:
            self.state.outputs = saved
        self.state.save()

    def _logged_offset(self, job_id: str) -> int:
        """Highest stream offset already written to the event log for this attempt."""
        from .runs import read_events
        events, _ = read_events(self.state.run_id)
        offsets = [e.get("o", 0) for e in events if e.get("j") == job_id]
        return max(offsets, default=0)

    # ------------------------------------------------------------------
    # Background: kill requests and zombie attempts
    # ------------------------------------------------------------------

    def _housekeeping(self) -> None:
        last_reap = 0.0
        while True:
            time.sleep(0.5)
            try:
                current = self._current
                if (current and not self._kill_sent and cancel_requested(self.state.run_id)
                        and time.time() - self._last_kill_try > 3):
                    addr, job_id, token = current
                    if not self._last_kill_try:
                        self.log.append("info", f"Stopping the job on {addr.name}...")
                    self._last_kill_try = time.time()
                    # Retried until the peer confirms (it may not have registered the job yet)
                    self._kill_sent = self.client.kill_job(addr, job_id, token)
                if time.time() - last_reap > 30 and self.state.zombies:
                    last_reap = time.time()
                    self._reap_zombies()
            except Exception:
                traceback.print_exc()

    def _reap_zombies(self) -> None:
        """Stop attempts we gave up on, once their peer is reachable again."""
        if not self._reap_lock.acquire(blocking=False):
            return
        try:
            with self.state._lock:
                pending = list(self.state.zombies)
            handled = []
            for z in pending:
                addr = _Addr(z["name"], z["ip"], z["port"])
                jobs = self.client.list_jobs(addr, timeout=5)
                if jobs is None:
                    continue  # still unreachable
                if any(j.get("job_id") == z["job_id"] and j.get("status") == "running" for j in jobs):
                    if not self.client.kill_job(addr, z["job_id"], z.get("token") or ""):
                        continue
                    self.log.append("info", f"{addr.name} is back; stopped the abandoned attempt there")
                handled.append(z)
            with self.state._lock:
                self.state.zombies = [z for z in self.state.zombies if z not in handled]
            self.state.save()
        finally:
            self._reap_lock.release()

    # ------------------------------------------------------------------

    def _set(self, **changes) -> None:
        with self.state._lock:
            for k, v in changes.items():
                setattr(self.state, k, v)
        self.state.save()

    def _finish(self, status: str, error: Optional[str] = None, exit_code: Optional[int] = None,
                runtime: Optional[float] = None) -> None:
        self._set(status=status, error=error, exit_code=exit_code, finished=time.time(), message="",
                  job_id=self.state.job_id)
        self.log.append(
            "end", error or "", status=status, exit_code=exit_code, outputs=self.state.outputs,
            runtime=runtime, checkpoints=len(self.state.checkpoints),
        )
        # Keep reaping abandoned attempts for a little while if any remain
        deadline = time.time() + 120
        while self.state.zombies and time.time() < deadline:
            time.sleep(10)
            self._reap_zombies()


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python -m homie.supervisor <run_id>", file=sys.stderr)
        return 2
    Supervisor(argv[1]).run()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
