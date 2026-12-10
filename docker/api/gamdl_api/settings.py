"""Settings for the HTTP API, read from GAMDL_API_* environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(f"{name} must be a whole number, got {raw!r}") from None
    if value < minimum:
        raise SystemExit(f"{name} must be at least {minimum}, got {value}")
    return value


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _list(name: str, default: str) -> list[str]:
    raw = os.environ.get(name, default)
    return [part.strip() for part in raw.split(",") if part.strip()]


@dataclass(frozen=True)
class Settings:
    host: str = "0.0.0.0"
    port: int = 8000
    #: Bearer token every request except GET /health must carry. Empty: no auth.
    token: str = ""
    #: How many gamdl processes run at once.
    concurrency: int = 1
    #: Where jobs.json lives.
    data_dir: Path = Path("/config")
    #: gamdl's YAML config (seeded with container defaults when missing).
    config_path: Path = Path("/config/config.yml")
    #: Default cookies file, used when the config doesn't pick an auth method.
    cookies_path: Path = Path("/config/cookies.txt")
    #: Passed to every download as --output-dir.
    output_dir: Path = Path("/downloads")
    #: A download that runs longer than this is stopped.
    job_timeout: int = 6 * 3600
    #: Artist links need categories, because the artist browser is interactive.
    artist_auto_select: list[str] = field(default_factory=lambda: ["main-albums"])
    #: Finished jobs kept in the history.
    keep_jobs: int = 500
    #: Log lines kept per job.
    log_lines: int = 300
    #: Hide Python tracebacks (they can hold signed URLs or tokens).
    no_tracebacks: bool = True
    #: The gamdl executable.
    gamdl_bin: str = "gamdl"

    @classmethod
    def from_env(cls) -> "Settings":
        data_dir = Path(os.environ.get("GAMDL_API_DATA_DIR", "/config"))
        return cls(
            host=os.environ.get("GAMDL_API_HOST", "0.0.0.0"),
            port=_int("GAMDL_API_PORT", 8000),
            token=os.environ.get("GAMDL_API_TOKEN", "").strip(),
            concurrency=_int("GAMDL_API_CONCURRENCY", 1),
            data_dir=data_dir,
            config_path=Path(os.environ.get("GAMDL_CONFIG") or data_dir / "config.yml"),
            cookies_path=Path(
                os.environ.get("GAMDL_API_COOKIES_PATH") or data_dir / "cookies.txt"
            ),
            output_dir=Path(os.environ.get("GAMDL_API_OUTPUT_DIR", "/downloads")),
            job_timeout=_int("GAMDL_API_JOB_TIMEOUT", 6 * 3600),
            artist_auto_select=_list("GAMDL_API_ARTIST_AUTO_SELECT", "main-albums"),
            keep_jobs=_int("GAMDL_API_KEEP_JOBS", 500),
            log_lines=_int("GAMDL_API_LOG_LINES", 300, minimum=10),
            no_tracebacks=_bool("GAMDL_API_NO_TRACEBACKS", True),
            gamdl_bin=os.environ.get("GAMDL_API_GAMDL_BIN", "gamdl"),
        )
