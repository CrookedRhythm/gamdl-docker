"""Everything the API knows about gamdl itself: its config file and its command line.

gamdl is only ever run as a subprocess, through its public CLI, so this
wrapper keeps working when upstream changes its internals.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from .settings import Settings

APPLE_MUSIC_HOSTS = {"music.apple.com", "classical.music.apple.com"}
ISRC_RE = re.compile(r"^isrc:[A-Za-z]{2}[A-Za-z0-9]{3}\d{7}$")
ARTIST_CATEGORY_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
AUTH_MODES = {"wrapper", "cookies", "media-user-token"}


def validate_input(value: object) -> str:
    """An Apple Music https link or isrc:CODE. Anything else is refused.

    gamdl treats inputs that aren't links as paths to URL list files, so a
    bare string must never reach it.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError("url is required")
    value = value.strip()
    if len(value) > 2000:
        raise ValueError("url is too long")
    if value.lower().startswith("isrc:"):
        if not ISRC_RE.match(value):
            raise ValueError("isrc: needs a 12-character ISRC, like isrc:USUM71703085")
        return "isrc:" + value[5:].upper()
    parts = urlsplit(value)
    if (
        parts.scheme != "https"
        or (parts.hostname or "").lower() not in APPLE_MUSIC_HOSTS
    ):
        raise ValueError("url must be an https://music.apple.com link or isrc:CODE")
    if parts.username or parts.password or any(c.isspace() for c in value):
        raise ValueError("url is not a valid Apple Music link")
    return value


MAX_COOKIES = 256 * 1024


def validate_cookies(value: object) -> str | None:
    """A Netscape cookies.txt sent with a job. None when there is none."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("cookies must be the text of a cookies.txt file")
    if len(value) > MAX_COOKIES:
        raise ValueError("cookies is too large")
    if "\x00" in value:
        raise ValueError("cookies must be text")
    if "media-user-token" not in value:
        raise ValueError(
            "cookies must be an Apple Music cookies.txt with a media-user-token cookie"
        )
    return value if value.endswith("\n") else value + "\n"


def seed_config(settings: Settings) -> bool:
    """Writes a starter config with container paths when there is none. gamdl fills in the rest."""
    path = settings.config_path
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    seed = {
        "config_version": 1,
        "auth": {"cookies_path": str(settings.cookies_path)},
        "output": {"directory": str(settings.output_dir)},
        "database": {"path": str(path.parent / "media.sqlite3")},
        "ui": {"no_progress": True},
    }
    header = (
        "# gamdl configuration, seeded by the gamdl-docker HTTP API.\n"
        "# gamdl adds every other setting with its default on first use.\n"
        "# See https://github.com/glomatico/gamdl#configuration\n\n"
    )
    with path.open("x", encoding="utf-8") as stream:
        stream.write(header + yaml.safe_dump(seed, sort_keys=False))
    path.chmod(0o600)
    return True


def read_config(settings: Settings) -> dict[str, Any]:
    try:
        loaded = yaml.safe_load(settings.config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


@dataclass(frozen=True)
class AuthStatus:
    mode: str | None
    ready: bool
    detail: str
    #: Extra CLI flags that pick the auth method when the config doesn't.
    args: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "ready": self.ready, "detail": self.detail}


def auth_status(settings: Settings) -> AuthStatus:
    """Which auth method downloads will use, and whether it looks usable.

    The config's auth.mode wins. Without one, a cookies file at the default
    path is used. This only checks that credentials are present; Apple Music
    can still reject them when a download starts.
    """
    auth = read_config(settings).get("auth")
    auth = auth if isinstance(auth, dict) else {}
    mode = auth.get("mode")
    cookies = Path(str(auth.get("cookies_path") or settings.cookies_path))

    if mode is None:
        if settings.cookies_path.is_file():
            return AuthStatus(
                "cookies",
                True,
                f"Using cookies from {settings.cookies_path}",
                (
                    "--auth-mode",
                    "cookies",
                    "--cookies-path",
                    str(settings.cookies_path),
                ),
            )
        return AuthStatus(
            None,
            False,
            f"No authentication set up. Put an Apple Music cookies.txt at {settings.cookies_path}, "
            f"or set auth.mode in {settings.config_path}.",
        )
    if mode not in AUTH_MODES:
        return AuthStatus(
            str(mode), False, f"Unknown auth.mode {mode!r} in {settings.config_path}"
        )
    if mode == "cookies":
        if not cookies.is_file():
            return AuthStatus(mode, False, f"Cookies file not found: {cookies}")
        return AuthStatus(mode, True, f"Using cookies from {cookies}")
    if mode == "media-user-token":
        if not auth.get("media_user_token"):
            return AuthStatus(mode, False, "auth.media_user_token is empty")
        return AuthStatus(mode, True, "Using the configured media user token")
    return AuthStatus(
        mode,
        True,
        f"Using the wrapper at {auth.get('wrapper_url') or 'http://127.0.0.1:8080'}",
    )


def build_command(
    settings: Settings, url: str, auth: AuthStatus, options: dict[str, Any]
) -> list[str]:
    """The gamdl command line for one job. `url` must have passed validate_input."""
    cmd = [
        settings.gamdl_bin,
        "--config",
        str(settings.config_path),
        "rip",
        "--no-progress",
    ]
    cmd += ["--output-dir", str(settings.output_dir)]
    if settings.no_tracebacks:
        cmd.append("--no-tracebacks")
    cmd += list(auth.args)
    artist = options.get("artistAutoSelect") or settings.artist_auto_select
    if artist:
        cmd += ["--artist-auto-select", ",".join(artist)]
    if options.get("songCodec"):
        cmd += ["--song-codec", options["songCodec"]]
    if options.get("overwrite"):
        cmd.append("--overwrite")
    cmd += ["--", url]
    return cmd


def validate_options(raw: object) -> dict[str, Any]:
    """Per-job options. Unknown keys are refused so typos don't pass silently."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("options must be an object")
    known = {"artistAutoSelect", "songCodec", "overwrite"}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"unknown option(s): {', '.join(sorted(unknown))}")
    out: dict[str, Any] = {}
    artist = raw.get("artistAutoSelect")
    if artist is not None:
        if isinstance(artist, str):
            artist = [p.strip() for p in artist.split(",") if p.strip()]
        if not isinstance(artist, list) or not all(
            isinstance(a, str) and ARTIST_CATEGORY_RE.match(a) for a in artist
        ):
            raise ValueError(
                "artistAutoSelect must be a list of category names like main-albums"
            )
        out["artistAutoSelect"] = artist
    codec = raw.get("songCodec")
    if codec is not None:
        if not isinstance(codec, str) or not ARTIST_CATEGORY_RE.match(codec):
            raise ValueError("songCodec must be a gamdl codec name like aac or alac")
        out["songCodec"] = codec
    if raw.get("overwrite") is not None:
        if not isinstance(raw["overwrite"], bool):
            raise ValueError("overwrite must be true or false")
        out["overwrite"] = raw["overwrite"]
    return out


SUMMARY_RE = re.compile(
    r"Finished:\s*(\d+) downloaded, (\d+) overwritten, (\d+) skipped, (\d+) failed, "
    r"(\d+) finalization failures \((\d+) discovered\)"
)


def parse_summary(line: str) -> dict[str, int] | None:
    """Reads gamdl's closing 'Finished: ...' line. None when the line isn't it."""
    match = SUMMARY_RE.search(line)
    if not match:
        return None
    keys = (
        "downloaded",
        "overwritten",
        "skipped",
        "failed",
        "finalizationFailed",
        "discovered",
    )
    return dict(zip(keys, (int(g) for g in match.groups())))


def gamdl_version(settings: Settings) -> str | None:
    try:
        out = subprocess.run(
            [settings.gamdl_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"(\d+\.\d+[^\s]*)", out)
    return match.group(1) if match else None
