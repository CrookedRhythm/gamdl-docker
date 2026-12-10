"""HTTP API. JSON in, JSON out. See docker/README.md for the endpoints."""

from __future__ import annotations

import hmac
import json
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .gamdl_config import (
    auth_status,
    validate_cookies,
    validate_input,
    validate_options,
)
from .jobs import JobQueue, JobStore
from .settings import Settings

MAX_BODY = 512 * 1024
MAX_WAIT = 300
JOB_PATH = re.compile(r"^/jobs/([0-9a-f]{32})$")


class App:
    def __init__(self, settings: Settings, gamdl_version: str | None = None):
        self.settings = settings
        self.gamdl_version = gamdl_version
        self.store = JobStore(settings)
        self.queue = JobQueue(settings, self.store, lambda: auth_status(settings))

    def health(self) -> dict[str, Any]:
        auth = auth_status(self.settings)
        return {
            "status": "ok" if auth.ready else "unconfigured",
            "version": __version__,
            "gamdl": self.gamdl_version,
            "auth": auth.as_dict(),
            "queue": self.queue.counts(),
            # What this API accepts beyond a link: "cookies" = a cookies.txt per job.
            "features": ["cookies"],
        }


class Handler(BaseHTTPRequestHandler):
    server_version = f"gamdl-api/{__version__}"
    app: App  # set on the subclass made by make_server

    # --- plumbing --------------------------------------------------------

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        print(f"[gamdl-api] {self.address_string()} {format % args}", flush=True)

    def _send(self, status: int, body: Any) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _error(self, status: int, message: str) -> None:
        self._send(status, {"ok": False, "error": message})

    def _authorized(self) -> bool:
        token = self.app.settings.token
        if not token:
            return True
        header = self.headers.get("Authorization", "")
        given = (
            header[7:].strip()
            if header.lower().startswith("bearer ")
            else self.headers.get("X-Api-Key", "")
        )
        return hmac.compare_digest(given.encode(), token.encode())

    def _body(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Body too large")
            return None
        raw = self.rfile.read(length) if length else b""
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "Body must be JSON")
            return None
        if not isinstance(data, dict):
            self._error(HTTPStatus.BAD_REQUEST, "Body must be a JSON object")
            return None
        return data

    def _route(self, method: str) -> None:
        parts = urlsplit(self.path)
        path = parts.path.rstrip("/") or "/"
        query = parse_qs(parts.query)
        if method == "GET" and path in {"/", "/health"}:
            return self._send(HTTPStatus.OK, self.app.health())
        if not self._authorized():
            return self._error(HTTPStatus.UNAUTHORIZED, "Missing or wrong API token")
        if path == "/jobs" and method == "GET":
            return self._list(query)
        if path == "/jobs" and method == "POST":
            return self._create(query)
        match = JOB_PATH.match(path)
        if match and method == "GET":
            return self._get(match.group(1), query)
        if match and method == "DELETE":
            return self._cancel(match.group(1))
        if path == "/jobs" or match:
            return self._error(HTTPStatus.METHOD_NOT_ALLOWED, "Method not allowed")
        return self._error(HTTPStatus.NOT_FOUND, "Not found")

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        self._route("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._route("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._route("DELETE")

    # --- endpoints -------------------------------------------------------

    def _list(self, query: dict[str, list[str]]) -> None:
        status = query.get("status", [None])[0]
        try:
            limit = max(1, min(500, int(query.get("limit", ["50"])[0])))
        except ValueError:
            return self._error(HTTPStatus.BAD_REQUEST, "limit must be a number")
        jobs = [j for j in self.app.store.list() if not status or j.status == status]
        self._send(
            HTTPStatus.OK,
            {
                "jobs": [j.public(with_log=False) for j in jobs[:limit]],
                "total": len(jobs),
            },
        )

    def _create(self, query: dict[str, list[str]]) -> None:
        body = self._body()
        if body is None:
            return
        try:
            url = validate_input(body.get("url"))
            options = validate_options(body.get("options"))
            cookies = validate_cookies(body.get("cookies"))
        except ValueError as exc:
            return self._error(HTTPStatus.BAD_REQUEST, str(exc))
        meta = body.get("meta") or {}
        if not isinstance(meta, dict) or len(json.dumps(meta)) > 4000:
            return self._error(
                HTTPStatus.BAD_REQUEST, "meta must be a small JSON object"
            )
        try:
            wait = float(body.get("wait", query.get("wait", [0])[0]) or 0)
        except (TypeError, ValueError):
            return self._error(
                HTTPStatus.BAD_REQUEST, "wait must be a number of seconds"
            )
        wait = max(0.0, min(MAX_WAIT, wait))

        auth = auth_status(self.app.settings)
        if cookies is None and not auth.ready:
            # Refuse now, so a caller with other downloaders can try the next one.
            return self._error(HTTPStatus.SERVICE_UNAVAILABLE, auth.detail)

        job, created = self.app.queue.submit(url, options, meta, cookies)
        if wait:
            self.app.queue.wait(job.id, wait)
        with self.app.store.lock:
            data = job.public()
        self._send(
            HTTPStatus.ACCEPTED if created else HTTPStatus.OK,
            {"ok": True, "created": created, "job": data},
        )

    def _get(self, job_id: str, query: dict[str, list[str]]) -> None:
        job = self.app.store.get(job_id)
        if not job:
            return self._error(HTTPStatus.NOT_FOUND, "Job not found")
        try:
            wait = max(0.0, min(MAX_WAIT, float(query.get("wait", [0])[0] or 0)))
        except ValueError:
            return self._error(
                HTTPStatus.BAD_REQUEST, "wait must be a number of seconds"
            )
        if wait:
            self.app.queue.wait(job_id, wait)
        with self.app.store.lock:
            data = job.public()
        self._send(HTTPStatus.OK, {"job": data})

    def _cancel(self, job_id: str) -> None:
        job = self.app.queue.cancel(job_id)
        if not job:
            return self._error(HTTPStatus.NOT_FOUND, "Job not found")
        self._send(HTTPStatus.OK, {"ok": True, "job": job.public(with_log=False)})


def make_server(app: App, host: str, port: int) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"app": app})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server
