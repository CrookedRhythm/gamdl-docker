# gamdl in Docker, with an HTTP API

This folder adds a Docker image that runs gamdl behind a small HTTP API: send it
an Apple Music link, it queues a `gamdl rip` and lets you follow the job. It's
what [UpNext](https://github.com/crookedrhythm/upnext) talks to, but anything
that can send JSON can use it.

Everything for Docker lives in `docker/` plus `.github/workflows/docker-api.yml`.
No upstream file is changed, so "Sync fork" with
[glomatico/gamdl](https://github.com/glomatico/gamdl) never conflicts, and every
sync rebuilds the image with the new gamdl.

## Run it

```yaml
services:
  gamdl:
    image: ghcr.io/crookedrhythm/gamdl-docker:latest
    restart: unless-stopped
    # user: "1000:1000"   # who owns the downloaded files
    environment:
      GAMDL_API_TOKEN: a-long-random-string
    volumes:
      - ./config:/config
      - /path/to/your/music:/downloads
    ports:
      - "8000:8000"
```

`docker compose -f docker/compose.yaml up -d --build` builds it from this checkout instead.

Then give it an Apple Music login, one of:

- **Cookies (simplest):** export your cookies from music.apple.com while signed in, in Netscape
  `cookies.txt` format (it must contain `media-user-token`), and save the file as `config/cookies.txt`.
  It's picked up automatically, no restart needed.
- **Media user token:** set `auth.mode: media-user-token` and `auth.media_user_token: ...` in `config/config.yml`.
- **[Wrapper v2](https://github.com/glomatico/wrapper-v2):** set `auth.mode: wrapper` and
  `auth.wrapper_url: http://wrapper:8080` in `config/config.yml`, with both containers on one private network.

`GET /health` says whether a login is set up. On first start the API writes a starter `config/config.yml`
(downloads to `/downloads`, cookies at `/config/cookies.txt`, gamdl's database in `/config`); gamdl adds the
rest of its settings with their defaults on first use. Every gamdl setting (codecs, templates, lyrics...) is
set there, see [gamdl's configuration](../README.md#configuration). Downloads always go to `/downloads`.

Folders:

| Path | What's in it |
| --- | --- |
| `/config` | `config.yml`, `cookies.txt`, `jobs.json` (job history), `media.sqlite3` (gamdl's index) |
| `/downloads` | The music. Mount your Navidrome/Jellyfin library folder here. |

The image runs as uid/gid 1000. If you set `user:` to someone else, both folders must be writable by that user.

### Settings

| Variable | Default | |
| --- | --- | --- |
| `GAMDL_API_TOKEN` | *(none)* | Callers must send `Authorization: Bearer <token>` (or `X-Api-Key`). Set it unless the port is only on a private network. `GET /health` is always open. |
| `GAMDL_API_PORT` | `8000` | |
| `GAMDL_API_CONCURRENCY` | `1` | gamdl processes at once. Each one already downloads 2 tracks in parallel (`download.concurrent_downloads`). |
| `GAMDL_API_ARTIST_AUTO_SELECT` | `main-albums` | What an artist link downloads (comma separated: `main-albums`, `singles-eps`, `top-songs`, `music-videos`...). gamdl's artist browser is interactive, so artist links need this. |
| `GAMDL_API_JOB_TIMEOUT` | `21600` | Seconds before a download is stopped. |
| `GAMDL_API_KEEP_JOBS` | `500` | Finished jobs kept in the history. |
| `GAMDL_API_LOG_LINES` | `300` | gamdl output lines kept per job. |
| `GAMDL_API_NO_TRACEBACKS` | `true` | Passes `--no-tracebacks`, since tracebacks can contain signed URLs or tokens and job logs are served by the API. |
| `GAMDL_API_COOKIES_PATH` | `/config/cookies.txt` | The cookies file used when `config.yml` sets no `auth.mode`. |

## API

All bodies are JSON. Errors are `{"ok": false, "error": "..."}` with a 4xx/5xx status.

### `GET /health`

```json
{"status": "ok", "version": "1.0.0", "gamdl": "4.1.3",
 "auth": {"mode": "cookies", "ready": true, "detail": "Using cookies from /config/cookies.txt"},
 "queue": {"queued": 0, "running": 1}, "features": ["cookies"]}
```

`status` is `unconfigured` while no login is set up (jobs that send their own `cookies` still work).
`features` lists optional request fields this version accepts (`cookies`). `ready` only means credentials are present; Apple can
still reject them, which shows up as a failed job.

### `POST /jobs`

```json
{"url": "https://music.apple.com/us/album/never-gonna-give-you-up/1624945511",
 "options": {"songCodec": "alac", "artistAutoSelect": ["main-albums", "singles-eps"], "overwrite": false},
 "meta": {"requestId": "anything you like"},
 "cookies": "# Netscape HTTP Cookie File\n.music.apple.com\tTRUE\t/\tTRUE\t0\tmedia-user-token\t…",
 "wait": 15}
```

- `url` (required): an `https://music.apple.com/...` link (song, album, playlist, music video, artist) or
  `isrc:CODE`. Anything else is refused, because gamdl reads other inputs as file paths.
- `options` (optional): `songCodec` (a gamdl codec name), `artistAutoSelect`, `overwrite`.
- `meta` (optional): stored with the job and returned as is.
- `cookies` (optional): the text of an Apple Music `cookies.txt` (must contain `media-user-token`). The job
  logs in with it instead of the server's login, so the server needs no login of its own. It's kept in a
  private file (`/config/job-cookies/<id>.txt`, mode 600) until the job ends, then deleted; it's never
  written to the job history or returned. Since cookies travel in the request, use HTTPS or a private
  network between the caller and the API.
- `wait` (optional, seconds, max 300): hold the answer until the job finishes or the time runs out. Handy
  for catching quick failures (bad link, rejected login) before telling a user the request went through.

Answers `202` with `{"ok": true, "created": true, "job": {...}}`. If the same link is already queued or
running, answers `200` with that job and `"created": false`. Answers `503` when no login is set up and no
`cookies` were sent.

### `GET /jobs/{id}`

```json
{"job": {"id": "…", "url": "…", "status": "completed", "options": {}, "meta": {},
  "createdAt": "2026-12-10T03:40:40Z", "startedAt": "…", "finishedAt": "…", "exitCode": 0,
  "summary": {"downloaded": 11, "overwritten": 0, "skipped": 1, "failed": 0, "finalizationFailed": 0, "discovered": 12},
  "error": null, "log": ["…gamdl output…"]}}
```

`status` is `queued`, `running`, `completed`, `failed` or `cancelled`. A job is `failed` when gamdl exits
non-zero, which includes a single track failing in an album; `summary` says how many. Add `?wait=30` to
wait for it to finish.

### `GET /jobs?status=running&limit=50`

The newest jobs first, without their logs.

### `DELETE /jobs/{id}`

Cancels a queued job, or stops a running one.

Jobs survive restarts (`/config/jobs.json`). A download that was running when the container stopped is run
again on start; gamdl skips the files it already finished.

## Development

```bash
python -m unittest discover -s docker/api/tests -t docker/api   # needs pyyaml; uses a fake gamdl
docker build -f docker/Dockerfile -t gamdl-api .
```

The API only uses the Python standard library and PyYAML (already a gamdl dependency), and it runs gamdl
through its command line, never its internals, so upstream refactors don't break it.
