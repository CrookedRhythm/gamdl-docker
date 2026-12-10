"""Tests for the HTTP API, with a fake gamdl script standing in for the real one.

Run from the repository root: python -m unittest discover -s docker/api/tests -t docker/api
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import textwrap
import threading
import time
import unittest
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path

from gamdl_api.gamdl_config import (
    auth_status,
    build_command,
    parse_summary,
    seed_config,
    validate_input,
    validate_options,
)
from gamdl_api.server import App, make_server
from gamdl_api.settings import Settings

ALBUM = "https://music.apple.com/us/album/never-gonna-give-you-up/1624945511"

FAKE_GAMDL = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import sys, time
    args = sys.argv[1:]
    if args == ["--version"]:
        print("Gamdl, version 9.9.9")
        sys.exit(0)
    url = args[-1]
    with open(__file__ + ".calls", "a") as f:
        f.write(" ".join(args) + "\\n")
    print("✓ Authenticated", flush=True)
    if "slow" in url:
        time.sleep(30)
    if "fail" in url:
        print("Finished: 0 downloaded, 0 overwritten, 0 skipped, 1 failed, 0 finalization failures (1 discovered)")
        print("Errors (1):")
        print("  ✗ Song: Not streamable in this storefront")
        sys.exit(1)
    print("Finished: 2 downloaded, 0 overwritten, 1 skipped, 0 failed, 0 finalization failures (3 discovered)")
    """
)


class ValidationTests(unittest.TestCase):
    def test_accepts_apple_music_links_and_isrcs(self):
        self.assertEqual(validate_input(f"  {ALBUM} "), ALBUM)
        self.assertEqual(validate_input("isrc:usum71703085"), "isrc:USUM71703085")
        validate_input("https://classical.music.apple.com/us/album/x/1")

    def test_refuses_everything_else(self):
        for bad in [
            None,
            "",
            "/etc/passwd",
            "songs.txt",
            "http://music.apple.com/us/album/x/1",
            "https://evil.example.com/music.apple.com",
            "https://music.apple.com.evil.example/x",
            "https://user:pw@music.apple.com/x",
            "https://music.apple.com/x y",
            "isrc:123",
            "--help",
        ]:
            with self.assertRaises(ValueError, msg=bad):
                validate_input(bad)

    def test_options(self):
        self.assertEqual(validate_options(None), {})
        self.assertEqual(
            validate_options(
                {"artistAutoSelect": "main-albums, singles-eps", "overwrite": True}
            ),
            {"artistAutoSelect": ["main-albums", "singles-eps"], "overwrite": True},
        )
        for bad in [
            {"nope": 1},
            {"songCodec": "--x"},
            {"overwrite": "yes"},
            {"artistAutoSelect": ["a b"]},
            [],
        ]:
            with self.assertRaises(ValueError, msg=bad):
                validate_options(bad)

    def test_summary(self):
        self.assertEqual(
            parse_summary(
                "Finished: 1 downloaded, 2 overwritten, 3 skipped, 4 failed, 5 finalization failures (15 discovered)"
            ),
            {
                "downloaded": 1,
                "overwritten": 2,
                "skipped": 3,
                "failed": 4,
                "finalizationFailed": 5,
                "discovered": 15,
            },
        )
        self.assertIsNone(parse_summary("Downloading..."))


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.settings = Settings(
            data_dir=self.dir,
            config_path=self.dir / "config.yml",
            cookies_path=self.dir / "cookies.txt",
            output_dir=self.dir / "out",
        )

    def test_seed_once(self):
        self.assertTrue(seed_config(self.settings))
        text = (self.dir / "config.yml").read_text()
        self.assertIn(str(self.dir / "out"), text)
        self.assertIn("config_version: 1", text)
        self.assertFalse(seed_config(self.settings))

    def test_auth_detection(self):
        seed_config(self.settings)
        self.assertFalse(auth_status(self.settings).ready)
        (self.dir / "cookies.txt").write_text("# Netscape HTTP Cookie File\n")
        auth = auth_status(self.settings)
        self.assertTrue(auth.ready)
        self.assertIn("--auth-mode", auth.args)
        (self.dir / "config.yml").write_text("auth:\n  mode: media-user-token\n")
        self.assertFalse(auth_status(self.settings).ready)
        (self.dir / "config.yml").write_text(
            "auth:\n  mode: wrapper\n  wrapper_url: http://wrapper:8080\n"
        )
        auth = auth_status(self.settings)
        self.assertTrue(auth.ready)
        self.assertEqual(auth.args, ())

    def test_command(self):
        (self.dir / "cookies.txt").write_text("x")
        cmd = build_command(
            self.settings, ALBUM, auth_status(self.settings), {"songCodec": "alac"}
        )
        self.assertEqual(
            cmd[:4], ["gamdl", "--config", str(self.dir / "config.yml"), "rip"]
        )
        self.assertEqual(cmd[-2:], ["--", ALBUM])
        self.assertIn("--no-progress", cmd)
        self.assertIn("alac", cmd)
        self.assertIn("main-albums", cmd)


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        fake = self.dir / "gamdl"
        fake.write_text(FAKE_GAMDL)
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        (self.dir / "cookies.txt").write_text("x")
        self.settings = Settings(
            host="127.0.0.1",
            port=0,
            data_dir=self.dir,
            config_path=self.dir / "config.yml",
            cookies_path=self.dir / "cookies.txt",
            output_dir=self.dir / "out",
            gamdl_bin=str(fake),
            concurrency=1,
        )
        self.start()

    def start(self, **changes):
        self.settings = replace(self.settings, **changes)
        seed_config(self.settings)
        self.app = App(self.settings, "9.9.9")
        self.server = make_server(self.app, "127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.app.queue.start()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.app.queue.stop()
        self.server.shutdown()
        self.server.server_close()
        for t in self.app.queue.threads:
            t.join(5)

    def tearDown(self):
        self.stop()

    def call(self, method, path, body=None, token=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data:
            req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=20) as res:
                return res.status, json.loads(res.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def wait_for(self, job_id, status, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            _, body = self.call("GET", f"/jobs/{job_id}")
            if body["job"]["status"] == status:
                return body["job"]
            time.sleep(0.05)
        self.fail(f"job never reached {status}: {body}")

    def test_health(self):
        status, body = self.call("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["gamdl"], "9.9.9")
        self.assertTrue(body["auth"]["ready"])

    def test_download_completes_with_summary(self):
        status, body = self.call(
            "POST", "/jobs", {"url": ALBUM, "meta": {"requestId": "r1"}, "wait": 10}
        )
        self.assertEqual(status, 202)
        job = body["job"]
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["summary"]["downloaded"], 2)
        self.assertEqual(job["meta"], {"requestId": "r1"})
        calls = Path(self.settings.gamdl_bin + ".calls").read_text()
        self.assertIn("--output-dir " + str(self.dir / "out"), calls)
        self.assertIn("--auth-mode cookies", calls)
        _, listing = self.call("GET", "/jobs")
        self.assertEqual(listing["total"], 1)
        self.assertNotIn("log", listing["jobs"][0])

    def test_failure_reports_gamdl_error(self):
        _, body = self.call("POST", "/jobs", {"url": ALBUM + "?fail=1", "wait": 10})
        job = body["job"]
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["exitCode"], 1)
        self.assertEqual(job["error"], "Song: Not streamable in this storefront")

    def test_bad_input(self):
        status, body = self.call("POST", "/jobs", {"url": "/etc/passwd"})
        self.assertEqual(status, 400)
        self.assertFalse(body["ok"])
        status, _ = self.call("GET", "/jobs/" + "0" * 32)
        self.assertEqual(status, 404)

    def test_duplicate_and_cancel(self):
        _, first = self.call("POST", "/jobs", {"url": ALBUM + "?slow=1"})
        status, again = self.call("POST", "/jobs", {"url": ALBUM + "?slow=1"})
        self.assertEqual(status, 200)
        self.assertFalse(again["created"])
        self.assertEqual(again["job"]["id"], first["job"]["id"])
        _, queued = self.call("POST", "/jobs", {"url": ALBUM})
        self.wait_for(first["job"]["id"], "running")
        self.call("DELETE", f"/jobs/{queued['job']['id']}")
        self.assertEqual(
            self.wait_for(queued["job"]["id"], "cancelled")["error"],
            "Cancelled before it started.",
        )
        self.call("DELETE", f"/jobs/{first['job']['id']}")
        self.wait_for(first["job"]["id"], "cancelled")

    def test_refuses_when_auth_missing(self):
        os.remove(self.dir / "cookies.txt")
        status, body = self.call("POST", "/jobs", {"url": ALBUM})
        self.assertEqual(status, 503)
        self.assertIn("cookies.txt", body["error"])
        _, health = self.call("GET", "/health")
        self.assertEqual(health["status"], "unconfigured")

    def test_cookies_sent_with_a_job(self):
        os.remove(self.dir / "cookies.txt")  # no login on the server side
        cookies = "# Netscape HTTP Cookie File\n.music.apple.com\tTRUE\t/\tTRUE\t0\tmedia-user-token\tabc"
        status, body = self.call(
            "POST", "/jobs", {"url": ALBUM, "cookies": cookies, "wait": 10}
        )
        self.assertEqual(status, 202)
        job = body["job"]
        self.assertEqual(job["status"], "completed")
        self.assertTrue(job["customCookies"])
        calls = Path(self.settings.gamdl_bin + ".calls").read_text()
        self.assertIn(
            f"--cookies-path {self.dir / 'job-cookies' / job['id']}.txt", calls
        )
        # Deleted once the job is done, and never written to the history.
        self.assertFalse((self.dir / "job-cookies" / f"{job['id']}.txt").exists())
        self.assertNotIn("abc", (self.dir / "jobs.json").read_text())
        status, body = self.call(
            "POST", "/jobs", {"url": ALBUM, "cookies": "not cookies"}
        )
        self.assertEqual(status, 400)
        self.assertIn("media-user-token", body["error"])
        _, health = self.call("GET", "/health")
        self.assertIn("cookies", health["features"])

    def test_cookies_kept_for_queued_jobs_until_they_finish(self):
        cookies = "x media-user-token y\n"
        _, slow = self.call("POST", "/jobs", {"url": ALBUM + "?slow=1"})
        _, queued = self.call("POST", "/jobs", {"url": ALBUM, "cookies": cookies})
        path = self.dir / "job-cookies" / f"{queued['job']['id']}.txt"
        self.assertEqual(path.read_text(), cookies)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.call("DELETE", f"/jobs/{queued['job']['id']}")
        self.wait_for(queued["job"]["id"], "cancelled")
        self.assertFalse(path.exists())
        self.call("DELETE", f"/jobs/{slow['job']['id']}")

    def test_token(self):
        self.stop()
        self.start(token="s3cret")
        self.assertEqual(self.call("GET", "/health")[0], 200)
        self.assertEqual(self.call("GET", "/jobs")[0], 401)
        self.assertEqual(self.call("GET", "/jobs", token="wrong")[0], 401)
        self.assertEqual(self.call("GET", "/jobs", token="s3cret")[0], 200)

    def test_history_survives_restart(self):
        _, body = self.call("POST", "/jobs", {"url": ALBUM, "wait": 10})
        self.stop()
        self.start()
        _, again = self.call("GET", f"/jobs/{body['job']['id']}")
        self.assertEqual(again["job"]["status"], "completed")


if __name__ == "__main__":
    unittest.main()
