"""Starts the API: python -m gamdl_api"""

from __future__ import annotations

import signal
import sys
import threading

from . import __version__
from .gamdl_config import auth_status, gamdl_version, seed_config
from .server import App, make_server
from .settings import Settings


def main() -> None:
    settings = Settings.from_env()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    if seed_config(settings):
        print(
            f"[gamdl-api] wrote a starter gamdl config to {settings.config_path}",
            flush=True,
        )

    app = App(settings, gamdl_version(settings))
    auth = auth_status(settings)
    print(
        f"[gamdl-api] {__version__} with gamdl {app.gamdl_version or '?'} on {settings.host}:{settings.port}; "
        f"auth: {auth.detail}; downloads go to {settings.output_dir}",
        flush=True,
    )
    if not settings.token:
        print(
            "[gamdl-api] GAMDL_API_TOKEN is not set: anyone who can reach this port can queue downloads",
            flush=True,
        )

    server = make_server(app, settings.host, settings.port)
    app.queue.start()

    def shutdown(signum, _frame) -> None:
        print(f"[gamdl-api] got signal {signum}, stopping", flush=True)
        app.queue.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        for thread in app.queue.threads:
            thread.join(timeout=15)
    sys.exit(0)


if __name__ == "__main__":
    main()
