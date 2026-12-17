import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from orchard import Client, OrchardError
from test_orchard import Coordinator


class Wait(Coordinator):
    def wait_http(self, uid, timeout=5, client=None):
        client = client or self.user
        req = urllib.request.Request(
            f"{self.url}/jobs/{uid}/wait?timeout={timeout}",
            headers={"Authorization": "Bearer " + client.key},
        )
        with urllib.request.urlopen(req, timeout=timeout + 4) as r:
            return r.status, json.load(r)

    def test_timeout_and_auth(self):
        uid = self.user.run("exit 1")
        route = f"/jobs/{uid}/wait"
        self.rejected(404, self.user.call, "/jobs/unknown/wait")
        self.rejected(404, self.user.call, "/jobs/unknown/wait?stream=true")
        self.rejected(403, self.worker.call, route)
        self.rejected(422, self.user.call, route + "?timeout=-1")
        self.rejected(401, Client(self.url, "invalid").call, route)
        before = time.monotonic()
        status, j = self.wait_http(uid, 0.15, self.issue("viewer"))
        self.assertGreaterEqual(time.monotonic() - before, 0.13)
        self.assertEqual(status, 202)
        self.assertEqual(j["state"], "queued")
        self.assertIsNone(j["ended"])
        self.user.cancel(uid)
        self.assertEqual(self.wait_http(uid, 0), (200, self.user.status(uid)))

    def test_wait_across_retries(self):
        uid = self.user.run("true", retries=1, backoff=1)
        payload = {
            "host": "mini",
            "active": {},
            "cpu": 2,
            "ram": 4,
            "observations": True,
        }
        with ThreadPoolExecutor(4) as pool:
            futures = [pool.submit(self.wait_http, uid) for _ in range(3)]
            with patch.object(
                self.user.http, "open", wraps=self.user.http.open
            ) as requests:
                future = pool.submit(self.user.wait, uid)
                time.sleep(0.15)
                for code in (1, 0):
                    task = self.worker.call("/poll", payload)["job"]
                    self.worker.call(
                        "/finish/" + uid,
                        {
                            "lease": task["lease"],
                            "code": code,
                            "log": "tail",
                            "command_failed": bool(code),
                        },
                    )
                    if code:
                        time.sleep(1.05)
                        self.assertFalse(any(f.done() for f in futures + [future]))
                outcome = future.result(timeout=3)
                self.assertEqual(requests.call_count, 1)
                self.assertIn("/wait?stream=true", requests.call_args.args[0].full_url)
            self.assertEqual(outcome, self.user.status(uid))
            self.assertEqual(outcome["state"], "succeeded")
            self.assertEqual(len(outcome["attempts"]), 2)
            for f in futures:
                self.assertEqual(f.result(timeout=3), (200, outcome))

    def test_revoked_and_disconnected(self):
        key = self.admin.call("/keys", {"role": "viewer", "name": "observer"})
        viewer = Client(self.url, key["key"])
        uid = self.user.run("true")
        stream = viewer.wait_updates(uid)
        self.assertEqual(next(stream)["state"], "queued")
        self.admin.call("/keys/" + key["id"], method="DELETE")
        with self.assertRaises(OrchardError) as err:
            next(stream)
        self.assertEqual(err.exception.code, 401)
        err.exception.close()
        stream = self.user.wait_updates(uid)
        next(stream)
        stream.close()
        self.assertEqual(self.user.status(uid)["state"], "queued")
        self.user.cancel(uid)

    def test_terminal_failure(self):
        uid = self.user.run("false")
        lease = self.worker.call(
            "/poll", {"host": "test", "active": {}, "cpu": 1, "ram": 2}
        )["job"]["lease"]
        self.worker.call(
            "/finish/" + uid,
            {"lease": lease, "code": 1, "command_failed": True, "log": "bad"},
        )
        status, job = self.wait_http(uid)
        self.assertEqual(status, 200)
        self.assertEqual(job["failure"]["phase"], "execution")
        self.assertEqual(job, self.user.status(uid))
        self.assertIn("files", job)

    def test_idle_stream_timeout(self):
        uid = self.user.run("true")
        req = urllib.request.Request(
            f"{self.url}/jobs/{uid}/wait?stream=true&timeout=10.3",
            headers={"Authorization": "Bearer " + self.user.key},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            self.assertEqual(r.headers.get_content_type(), "text/event-stream")
            self.assertEqual(r.headers["X-Accel-Buffering"], "no")
            self.assertEqual(r.readline(), b"event: job.update\n")
            update = json.loads(r.readline()[5:])
            self.assertEqual(update["state"], "queued")
            self.assertEqual((update["queue_position"], update["queue_size"]), (1, 1))
            tail = r.read()
            self.assertIn(b": keep-alive", tail)
            self.assertIn(b"event: wait.timeout", tail)
        self.assertEqual(self.user.status(uid)["state"], "queued")
        self.user.cancel(uid)
