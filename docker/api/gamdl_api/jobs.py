"""The download queue: jobs, their history on disk, and the worker threads that run gamdl."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .gamdl_config import AuthStatus, build_command, parse_summary
from .settings import Settings

QUEUED, RUNNING, COMPLETED, FAILED, CANCELLED = (
    "queued",
    "running",
    "completed",
    "failed",
    "cancelled",
)
ACTIVE = {QUEUED, RUNNING}


def now() -> str:
    return (
        datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    )


@dataclass
class Job:
    id: str
    url: str
    options: dict[str, Any] = field(default_factory=dict)
    #: Free-form data from the caller (e.g. its own request id), returned as is.
    meta: dict[str, Any] = field(default_factory=dict)
    status: str = QUEUED
    createdAt: str = field(default_factory=now)
    startedAt: str | None = None
    finishedAt: str | None = None
    exitCode: int | None = None
    summary: dict[str, int] | None = None
    error: str | None = None
    #: The caller sent its own cookies.txt (kept in its own 0600 file, never in jobs.json).
    customCookies: bool = False
    log: list[str] = field(default_factory=list)

    def public(self, with_log: bool = True) -> dict[str, Any]:
        data = asdict(self)
        if not with_log:
            data.pop("log")
        return data


class JobStore:
    """Jobs in memory, saved to <data_dir>/jobs.json on every state change."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.path = settings.data_dir / "jobs.json"
        self.lock = threading.RLock()
        self.jobs: dict[str, Job] = {}
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            print(f"[gamdl-api] ignoring unreadable {self.path}: {exc}", flush=True)
            return
        fields = set(Job.__dataclass_fields__)
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict) or "id" not in item or "url" not in item:
                continue
            job = Job(**{k: v for k, v in item.items() if k in fields})
            if job.status == RUNNING:
                # The container stopped mid-download; gamdl skips finished files, so run it again.
                job.status, job.startedAt = QUEUED, None
                job.log.append(
                    "[gamdl-api] restarted after the API stopped during this download"
                )
            self.jobs[job.id] = job

    def save(self) -> None:
        with self.lock:
            self._prune()
            data = [job.public() for job in self.jobs.values()]
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)

    def _prune(self) -> None:
        done = [j for j in self.jobs.values() if j.status not in ACTIVE]
        extra = len(done) - self.settings.keep_jobs
        if extra > 0:
            for job in sorted(done, key=lambda j: j.finishedAt or j.createdAt)[:extra]:
                del self.jobs[job.id]

    def add(self, job: Job) -> None:
        with self.lock:
            self.jobs[job.id] = job
            self.save()

    def get(self, job_id: str) -> Job | None:
        with self.lock:
            return self.jobs.get(job_id)

    def list(self) -> list[Job]:
        with self.lock:
            return sorted(self.jobs.values(), key=lambda j: j.createdAt, reverse=True)

    def find_active(self, url: str) -> Job | None:
        with self.lock:
            return next(
                (j for j in self.jobs.values() if j.url == url and j.status in ACTIVE),
                None,
            )

    def queued(self) -> list[Job]:
        with self.lock:
            return sorted(
                (j for j in self.jobs.values() if j.status == QUEUED),
                key=lambda j: j.createdAt,
            )


class JobQueue:
    """Runs queued jobs on `settings.concurrency` worker threads."""

    def __init__(
        self,
        settings: Settings,
        store: JobStore,
        auth: Callable[[], AuthStatus],
    ):
        self.settings = settings
        self.store = store
        self.auth = auth
        self.cond = threading.Condition(store.lock)
        self.pending: deque[str] = deque(j.id for j in store.queued())
        self.procs: dict[str, subprocess.Popen] = {}
        self.cancelled: set[str] = set()
        self.done_events: dict[str, threading.Event] = {}
        self.stopping = False
        self.threads: list[threading.Thread] = []

    def start(self) -> None:
        for i in range(self.settings.concurrency):
            thread = threading.Thread(
                target=self._worker, name=f"gamdl-worker-{i}", daemon=True
            )
            thread.start()
            self.threads.append(thread)

    def stop(self) -> None:
        with self.cond:
            self.stopping = True
            self.cond.notify_all()
            procs = list(self.procs.values())
        for proc in procs:
            _terminate(proc)

    def cookies_file(self, job_id: str) -> Path:
        return self.settings.data_dir / "job-cookies" / f"{job_id}.txt"

    def submit(
        self,
        url: str,
        options: dict[str, Any],
        meta: dict[str, Any],
        cookies: str | None = None,
    ) -> tuple[Job, bool]:
        """Queues a download. A link that is already queued or running returns that job instead."""
        with self.cond:
            existing = self.store.find_active(url)
            if existing:
                return existing, False
            job = Job(
                id=uuid.uuid4().hex,
                url=url,
                options=options,
                meta=meta,
                customCookies=cookies is not None,
            )
            if cookies is not None:
                path = self.cookies_file(job.id)
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(cookies)
            self.store.add(job)
            self.pending.append(job.id)
            self.cond.notify()
            return job, True

    def wait(self, job_id: str, timeout: float) -> None:
        """Blocks until the job finishes or `timeout` seconds pass."""
        with self.cond:
            job = self.store.get(job_id)
            if not job or job.status not in ACTIVE:
                return
            event = self.done_events.setdefault(job_id, threading.Event())
        event.wait(timeout)

    def cancel(self, job_id: str) -> Job | None:
        with self.cond:
            job = self.store.get(job_id)
            if not job or job.status not in ACTIVE:
                return job
            if job.status == QUEUED:
                try:
                    self.pending.remove(job_id)
                except ValueError:
                    pass
                self._finish(job, CANCELLED, error="Cancelled before it started.")
                return job
            self.cancelled.add(job_id)
            proc = self.procs.get(job_id)
        if proc:
            _terminate(proc)
        return job

    def counts(self) -> dict[str, int]:
        with self.cond:
            jobs = self.store.jobs.values()
            return {
                "queued": sum(j.status == QUEUED for j in jobs),
                "running": sum(j.status == RUNNING for j in jobs),
            }

    # --- workers -------------------------------------------------------

    def _finish(
        self,
        job: Job,
        status: str,
        *,
        error: str | None = None,
        exit_code: int | None = None,
    ) -> None:
        if job.customCookies:
            self.cookies_file(job.id).unlink(missing_ok=True)
        job.status = status
        job.finishedAt = now()
        job.exitCode = exit_code
        if error:
            job.error = error
        self.store.save()
        event = self.done_events.pop(job.id, None)
        if event:
            event.set()

    def _worker(self) -> None:
        while True:
            with self.cond:
                while not self.pending and not self.stopping:
                    self.cond.wait()
                if self.stopping:
                    return
                job = self.store.get(self.pending.popleft())
                if not job or job.status != QUEUED:
                    continue
                job.status, job.startedAt = RUNNING, now()
                self.store.save()
            try:
                self._run(job)
            except Exception as exc:  # noqa: BLE001 - a broken job must not kill the worker
                with self.cond:
                    self._finish(
                        job, FAILED, error=f"The API couldn't run gamdl: {exc}"
                    )

    def _run(self, job: Job) -> None:
        if job.customCookies:
            path = self.cookies_file(job.id)
            auth = (
                AuthStatus(
                    "cookies",
                    True,
                    "Using the cookies sent with this job",
                    ("--auth-mode", "cookies", "--cookies-path", str(path)),
                )
                if path.is_file()
                else AuthStatus(None, False, "The cookies sent with this job are gone.")
            )
        else:
            auth = self.auth()
        if not auth.ready:
            with self.cond:
                self._finish(job, FAILED, error=auth.detail)
            return
        cmd = build_command(self.settings, job.url, auth, job.options)
        env = {
            **os.environ,
            "NO_COLOR": "1",
            "TERM": "dumb",
            "COLUMNS": "200",
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
        }
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
        with self.cond:
            self.procs[job.id] = proc
            stop_now = job.id in self.cancelled or self.stopping
        if stop_now:
            _terminate(proc)

        timer = threading.Timer(self.settings.job_timeout, _terminate, args=(proc,))
        timer.daemon = True
        timer.start()
        started = time.monotonic()
        tail: deque[str] = deque(job.log, maxlen=self.settings.log_lines)
        last_error = None
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.rstrip()
            if not line:
                continue
            summary = parse_summary(line)
            with self.cond:
                tail.append(line)
                job.log = list(tail)
                if summary:
                    job.summary = summary
                stripped = line.strip()
                # gamdl lists failures as "✗ label: message"; Click errors start with "Error:".
                if stripped.startswith(("✗", "Error:")):
                    last_error = stripped.lstrip("✗ ")
        code = proc.wait()
        proc.stdout.close()
        timer.cancel()

        with self.cond:
            self.procs.pop(job.id, None)
            cancelled = job.id in self.cancelled
            self.cancelled.discard(job.id)
            if self.stopping and not cancelled:
                # Shutting down: leave it queued so the next start runs it again.
                job.status, job.startedAt = QUEUED, None
                self.store.save()
                return
            if cancelled:
                self._finish(
                    job, CANCELLED, error="Cancelled while downloading.", exit_code=code
                )
            elif code == 0:
                self._finish(job, COMPLETED, exit_code=code)
            else:
                timed_out = time.monotonic() - started >= self.settings.job_timeout
                error = (
                    f"Stopped after the {self.settings.job_timeout}s time limit."
                    if timed_out
                    else last_error
                    or (tail[-1] if tail else f"gamdl exited with code {code}")
                )
                self._finish(job, FAILED, error=error, exit_code=code)


def _terminate(proc: subprocess.Popen) -> None:
    """SIGTERM gamdl's process group, then SIGKILL if it hasn't stopped after 10s."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return

    def kill_later() -> None:
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

    threading.Thread(target=kill_later, daemon=True).start()
