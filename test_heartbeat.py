"""Inline project transfers must never block the worker's lease loop."""

import base64
import os
import threading
import time
import zipfile
from unittest.mock import patch

import worker
from test_orchard import Coordinator


class Heartbeats(Coordinator):
    def project(self):
        path = self.dir / "slow.zip"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("data", os.urandom(1024 * 1024))
        return path

    def test_bounded_poll_and_attempt_scoped_download(self):
        archive = self.project()
        uid = self.user.run("true", project=archive, keep_project=True)
        p = {"host": "test", "cpu": 2, "ram": 4, "active": {}}
        self.assertTrue(
            self.worker.call("/poll", dict(p, paused=True))["deferred_bundles"]
        )
        job = self.worker.call("/poll", dict(p, deferred_bundles=True))["job"]
        self.assertEqual(job["id"], uid)
        self.assertTrue(job["deferred_bundle"])
        self.assertEqual(job["bundle"], "")
        self.assertLess(len(str(job)), 4096)
        path = f"/jobs/{uid}/bundle"
        body = {"lease": job["lease"]}
        self.rejected(409, self.issue("worker").call, path, body)
        self.rejected(403, self.user.call, path, body)
        self.rejected(409, self.worker.call, path, {"lease": "wrong"})
        self.assertEqual(self.worker.call(path, body, raw=True), archive.read_bytes())
        self.worker.call("/finish/" + uid, dict(body, code=0, log=""))
        self.rejected(409, self.worker.call, path, body)
        # An old worker must still receive a complete project.
        self.user.run("true", project=archive)
        old = self.worker.call("/poll", p)["job"]
        self.assertEqual(base64.b64decode(old["bundle"]), archive.read_bytes())

    def test_stalled_bundle_renews_both_leases(self):
        release, stalled, stop, renewed = [threading.Event() for _ in range(4)]
        hold = float(os.environ.get("ORCHARD_TEST_STALL_SECONDS", "0"))
        interval = 2 if hold else 0.12
        marker = self.dir / "release"
        first = self.user.run(
            f'echo ready; while [ ! -f "{marker}" ]; do sleep .1; done'
        )
        second = self.user.run("test -s data && echo verified", project=self.project())
        original = self.worker.http.open
        polls = []

        def slow(request, **kwargs):
            response = original(request, **kwargs)
            if request.full_url.endswith("/bundle"):
                stalled.set()
                release.wait(hold + 15)
            return response

        call = self.worker.call

        def observe(path, body):
            result = call(path, body)
            if (
                path == "/poll"
                and stalled.is_set()
                and not release.is_set()
                and {first, second}.issubset(result["keep"])
            ):
                polls.append(time.monotonic())
                if len(polls) >= 3 and polls[-1] - polls[0] >= hold:
                    renewed.set()
            return result

        policy = {
            "host": "test",
            "cpu": 2,
            "ram": 4,
            "gpu": False,
            "path": "/usr/bin:/bin",
        }
        thread = threading.Thread(
            target=worker.serve,
            args=(policy, self.worker, stop, threading.Event(), interval),
        )
        with (
            patch.object(self.worker.http, "open", side_effect=slow),
            patch.object(self.worker, "call", side_effect=observe),
        ):
            thread.start()
            try:
                self.assertTrue(stalled.wait(10))
                self.assertTrue(renewed.wait(hold + 12))
                self.assertIn("ready", self.user.status(first)["log"])
                self.assertIn(
                    "Downloading inline project", self.user.status(second)["log"]
                )
                marker.touch()
                release.set()
                for uid in (first, second):
                    for _ in range(80):
                        j = self.user.status(uid)
                        if j["ended"]:
                            break
                        time.sleep(0.1)
                    self.assertEqual(j["state"], "succeeded", j.get("log"))
                self.assertIn("verified", j["log"])
                if hold:
                    print(
                        f"{len(polls)} dual renewals over {polls[-1] - polls[0]:.1f}s",
                        flush=True,
                    )
            finally:
                marker.touch(exist_ok=True)
                release.set()
                stop.set()
                thread.join(10)

    def test_input_reconnect_requires_lease_handshake(self):
        from concurrent.futures import ThreadPoolExecutor

        project = self.project()
        self.user.run("true", project=project)
        poll = {
            "host": "test",
            "cpu": 2,
            "ram": 4,
            "active": {},
            "deferred_bundles": True,
            "hold_lease": True,
        }
        self.assertTrue(
            self.worker.call("/poll", dict(poll, paused=True))["recover_inputs"]
        )
        job = self.worker.call("/poll", dict(poll, recover_inputs=True))["job"]
        run = worker.Run(job, {})
        dest = self.dir / "inline.archive"
        original = self.worker.http.open
        offline = threading.Event()

        def interrupted(*args, **kwargs):
            if not offline.is_set():
                offline.set()
                raise ConnectionError()
            return original(*args, **kwargs)

        run.confirmed.set()
        with (
            patch.object(self.worker.http, "open", side_effect=interrupted) as fetch,
            patch("transfers.time"),
            ThreadPoolExecutor() as pool,
        ):
            download = pool.submit(run.download_bundle, self.worker, dest)
            try:
                self.assertTrue(offline.wait(3))
                time.sleep(0.3)
                self.assertEqual(fetch.call_count, 1)
                self.assertFalse(download.done())
                run.reconcile(True)
                download.result(timeout=4)
            finally:
                run.kill("cancel")
        self.assertEqual(dest.read_bytes(), project.read_bytes())
        expired = worker.Run(job, {})
        expired.start -= job["timeout"] + 1
        with self.assertRaises(TimeoutError):
            expired.reconnect_input()
        run.reconcile(False)
        with self.assertRaisesRegex(ValueError, "cancelled"):
            run.reconnect_input()

    def test_download_checks_integrity_deadline_and_cancellation(self):
        uid = self.user.run("true", project=self.project())
        job = self.worker.call(
            "/poll",
            {
                "host": "test",
                "cpu": 2,
                "ram": 4,
                "active": {},
                "deferred_bundles": True,
            },
        )["job"]
        self.assertEqual(job["id"], uid)
        run = worker.Run(job, {})
        dest = self.dir / "inline.archive"
        original = self.worker.http.open

        def corrupted(req, **kwargs):
            response = original(req, **kwargs)
            response.headers.replace_header("X-Orchard-SHA256", "0" * 64)
            return response

        with (
            patch.object(self.worker.http, "open", side_effect=corrupted),
            self.assertRaisesRegex(ValueError, "checksum mismatch"),
        ):
            run.download_bundle(self.worker, dest)
        run.start -= job["timeout"] + 1
        with self.assertRaisesRegex(ValueError, "Timed out"):
            run.download_bundle(self.worker, dest)
        run.kill("cancelled")
        with self.assertRaisesRegex(ValueError, "cancelled"):
            run.download_bundle(self.worker, dest)
