"""Exercise connections against isolated coordinators, never the live fleet."""

import json
import sqlite3
import threading
import time
from contextlib import closing
from unittest.mock import patch

import worker
from test_orchard import Coordinator


class Resilience(Coordinator):
    def setUp(self):
        super().setUp()
        self.policy = {"cpu": 2, "ram": 4, "gpu": False, "host": "ci"}
        self.poll = dict(self.policy, active={}, observations=True)

    def test_dashboard_reads_during_write_and_compact_payload(self):
        for i in range(12):
            uid = self.user.run("echo " + str(i) + "x" * 1024)
        full = self.user.fleet()
        with closing(sqlite3.connect(self.dir / "test.db")) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE jobs SET state='cancelled' WHERE id=?", (uid,))
            start = time.monotonic()
            small = self.user.call("/fleet?compact=true")
            self.assertEqual(self.user.status(uid)["state"], "queued")
            self.assertEqual(self.user.metrics(uid)["samples"], [])
            elapsed = time.monotonic() - start
            self.assertLess(elapsed, 3)
            self.assertEqual(self.user.call("/storage")["backend"], "local")
            self.assertIsNone(self.admin.call("/webhook")["url"])
            self.rejected(409, self.admin.call, f"/jobs/{uid}/inputs")
        self.assertEqual(
            [{"id": j["id"], "state": j["state"]} for j in full["jobs"]], small["jobs"]
        )
        sizes = [
            len(json.dumps(x, separators=(",", ":")).encode()) for x in (full, small)
        ]
        print(
            "Fleet JSON bytes (full, compact)",
            sizes,
            "three WAL reads ms",
            round(elapsed * 1000),
        )
        self.assertLess(sizes[1] * 10, sizes[0])

    def test_compact_progress_and_fallback_never_assign(self):
        uid = self.user.run("true")
        response = self.worker.call("/poll", self.poll)
        self.assertTrue(response["compact_heartbeats"])
        lease = response["job"]["lease"]
        self.poll["paused"] = True
        sample = {"elapsed": 1.0, "cpu": 5, "rss": 123, "processes": []}
        self.poll["active"][uid] = {
            "log": "a" * 32768,
            "lease": lease,
            "metrics": sample,
        }
        self.worker.call("/poll", self.poll)
        before = len(json.dumps(self.poll))
        del self.poll["active"][uid]["log"]
        sample["elapsed"] = 2.0
        self.worker.call("/poll", self.poll)
        print("Heartbeat bytes (full, unchanged)", before, len(json.dumps(self.poll)))
        self.assertEqual(self.user.status(uid)["log"], "a" * 32768)
        self.assertEqual(
            [
                x["elapsed"]
                for x in self.user.metrics(uid, attempt=1, after_elapsed=1)["samples"]
            ],
            [2],
        )
        queued = self.user.run("true")
        body = {"active": {uid: lease}}
        self.rejected(403, self.user.call, "/renew", body)
        self.assertFalse(self.issue("worker").call("/renew", body)["keep"])
        self.assertFalse(self.worker.call("/renew", {"active": {uid: "wrong"}})["keep"])
        self.assertEqual(
            self.worker.call("/renew", body), {"keep": [uid], "terminate": {}}
        )
        self.assertEqual(self.user.status(queued)["state"], "queued")
        self.user.cancel(uid, grace=3)
        self.assertEqual(self.worker.call("/renew", body)["terminate"], {uid: 3})
        with closing(sqlite3.connect(self.dir / "test.db")) as db, db:
            db.execute("UPDATE jobs SET expires=0 WHERE id=?", (uid,))
        self.assertFalse(self.worker.call("/renew", body)["keep"])

    def test_log_retry_with_larger_batch_and_live_tail(self):
        uid = self.user.run("true")
        lease = self.worker.call("/poll", self.poll)["job"]["lease"]
        path = f"/jobs/{uid}/logs"
        batch = {
            "lease": lease,
            "offset": 0,
            "records": [{"time": 1.0, "text": "first"}],
        }
        self.worker.call(path, batch)
        self.poll["active"][uid] = {"lease": lease, "log": "first second"}
        self.worker.call("/poll", self.poll)
        page = self.user.log_page(uid)
        self.assertEqual(page["chunks"], ["first second"])
        self.assertEqual(page["live_tail"], "first second")
        self.assertTrue(page["tail_only"])
        self.assertNotIn("live_tail", self.user.log_page(uid, q="first"))
        self.assertFalse(self.user.log_page(uid, after=page["next"])["chunks"])
        batch["records"].append({"time": 2.0, "text": " second"})
        for _ in range(2):
            self.assertEqual(self.worker.call(path, batch)["offset"], 2)
        self.assertEqual([r["text"] for r in self.user.logs(uid)], ["first", " second"])
        self.assertEqual(
            self.user.log_page(uid, after=page["next"])["chunks"], [" second"]
        )

    def test_renew_during_stall_and_watchdog_reconnect(self):
        for fallback in (True, False):
            with self.subTest(fallback=fallback):
                self.check_interruption(fallback)

    def check_interruption(self, fallback):
        stop = threading.Event()
        marker = self.dir / "release"
        cmd = (
            f'while [ ! -f "{marker}" ]; do sleep 0.1; done' if fallback else "sleep 25"
        )
        uid = self.user.run("echo ready; " + cmd)
        call = self.worker.call
        seen = []
        resumed = threading.Event()
        compact = threading.Event()

        def simulate(path, body):
            if path == "/renew":
                if not fallback:
                    raise TimeoutError()
                result = call(path, body)
                seen.append(result)
                return result
            if path == "/poll":
                if body["paused"] and compact.is_set():
                    resumed.set()
                if (
                    uid in body["active"]
                    and "log" not in body["active"][uid]
                    and not compact.is_set()
                ):
                    compact.set()
                    time.sleep(2.25)
                    raise TimeoutError()
            return call(path, body)

        with (
            patch.object(threading, "excepthook") as errors,
            patch.object(worker, "LEASE_WATCHDOG_SECONDS", 1.4),
            patch.object(worker, "RENEW_AFTER_SECONDS", 0.3),
            patch.object(self.worker, "call", side_effect=simulate),
        ):
            thread = threading.Thread(
                target=worker.serve,
                args=(
                    dict(self.policy, path="/usr/bin:/bin"),
                    self.worker,
                    stop,
                    threading.Event(),
                    0.1,
                ),
            )
            thread.start()
            try:
                self.assertTrue(compact.wait(6))
                if fallback:
                    self.assertFalse(resumed.wait(2.7))
                    self.assertGreaterEqual(len(seen), 2)
                    self.assertTrue(all(uid in r["keep"] for r in seen))
                    self.assertIn("ready", self.user.status(uid)["log"])
                    marker.touch()
                    for _ in range(50):
                        if self.user.status(uid)["state"] == "succeeded":
                            break
                        time.sleep(0.1)
                    self.assertEqual(self.user.status(uid)["state"], "succeeded")
                else:
                    self.assertTrue(resumed.wait(6))
                self.assertTrue(thread.is_alive())
                self.assertEqual(self.user.status(uid)["attempt"], 1)
            finally:
                stop.set()
                thread.join(5)
                self.assertFalse(thread.is_alive())
                errors.assert_not_called()
                if not fallback:
                    self.user.cancel(uid)
