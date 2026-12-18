"""Exercise connections against isolated coordinators, never the live fleet."""

import json
import sqlite3
import threading
import time
import zipfile
from contextlib import closing
from unittest.mock import patch

import worker
from test_orchard import Coordinator


class Resilience(Coordinator):
    def setUp(self):
        super().setUp()
        self.policy = {"cpu": 2, "ram": 4, "gpu": False, "host": "ci"}
        self.poll = dict(self.policy, active={}, observations=True)

    def test_missing_identity_and_legacy(self):
        missing = self.user.run("missing")
        legacy = self.admin.run("legacy")
        with closing(sqlite3.connect(self.dir / "test.db")) as db, db:
            db.execute("DELETE FROM keys WHERE role='submit'")
            db.execute(
                "UPDATE jobs SET spec=json_remove(spec,'$.agent') WHERE id=?", (legacy,)
            )
        self.restart()
        self.assertEqual(self.admin.status(missing)["state"], "cancelled")
        self.assertEqual(self.worker.call("/poll", self.poll)["job"]["id"], legacy)
        self.assertEqual(self.admin.status(missing)["state"], "cancelled")

    def test_revoke_poll_race(self):
        from concurrent.futures import ThreadPoolExecutor

        from orchard import Client

        for _ in range(4):
            key = self.admin.call("/keys", {"role": "agent", "name": "race"})
            uid = Client(self.url, key["key"]).run("true")
            gate = threading.Barrier(2)

            def poll(gate=gate):
                gate.wait()
                return self.worker.call("/poll", self.poll)["job"]

            with ThreadPoolExecutor() as pool:
                future = pool.submit(poll)
                gate.wait()
                self.admin.call("/keys/" + key["id"], method="DELETE")
                job = future.result()
            if job:
                self.assertEqual(job["id"], uid)
                self.worker.call(
                    "/finish/" + uid, {"lease": job["lease"], "code": 0, "log": ""}
                )
            self.assertEqual(
                self.admin.status(uid)["state"], "succeeded" if job else "cancelled"
            )
            self.assertIsNone(self.worker.call("/poll", self.poll)["job"])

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

    def age_lease(self, uid):
        with closing(sqlite3.connect(self.dir / "test.db")) as db, db:
            db.execute("UPDATE jobs SET expires=0 WHERE id=?", (uid,))

    def test_spin_down_is_per_worker_and_survives_polls(self):
        first = self.user.run("true", cpu=1, ram=1)
        job = self.worker.call("/poll", self.poll)["job"]
        node = self.user.status(first)["node"]
        route = f"/workers/{node}/dispatch"

        def machine():
            return next(
                k for k in self.user.fleet(compact=True)["keys"] if k["id"] == node
            )

        self.assertEqual(machine()["running_jobs"], 1)
        for client in (self.user, self.worker):
            self.rejected(403, client.call, route, {"paused": True})
        self.rejected(
            404, self.admin.call, "/workers/unused/dispatch", {"paused": True}
        )
        self.rejected(422, self.admin.call, route, {"paused": "false"})
        for _ in range(2):
            self.admin.call(route, {"paused": True})
        pinned = self.user.run("true", target=node)
        free = self.user.run("true")
        progress = {first: {"lease": job["lease"], "log": "uploading"}}
        reply = self.worker.call("/poll", dict(self.poll, active=progress))
        self.assertIsNone(reply["job"])
        self.assertEqual(reply["keep"], [first])
        self.assertEqual(self.user.status(first)["log"], "uploading")
        self.assertTrue(machine()["online"])
        self.assertEqual(machine()["availability"], "paused")
        self.assertIn("paused by an admin", self.user.status(pinned)["waiting"])
        self.assertEqual(
            self.issue("worker").call("/poll", self.poll)["job"]["id"], free
        )
        self.user.cancel(first)
        self.assertEqual(machine()["stopping_jobs"], 1)
        self.assertEqual(machine()["running_jobs"], 0)
        self.worker.call("/finish/" + first, dict(progress[first], code=0))
        self.assertEqual(machine()["stopping_jobs"], 0)
        self.assertIsNone(self.worker.call("/poll", self.poll)["job"])
        self.assertTrue(machine()["dispatch_paused"])
        self.admin.call(route, {"paused": False})
        self.assertIsNone(
            self.worker.call("/poll", dict(self.poll, paused=True))["job"]
        )
        self.assertEqual(self.worker.call("/poll", self.poll)["job"]["id"], pinned)

    def test_stopping_migration_never_extends_deadline(self):
        uid = self.user.run("true")
        self.worker.call("/poll", self.poll)
        self.user.cancel(uid, grace=5)
        with closing(sqlite3.connect(self.dir / "test.db")) as db, db:
            db.execute("UPDATE jobs SET deadline=NULL WHERE id=?", (uid,))
        self.restart()
        with closing(sqlite3.connect(self.dir / "test.db")) as db:
            deadline = db.execute(
                "SELECT deadline FROM jobs WHERE id=?", (uid,)
            ).fetchone()[0]
        self.assertLessEqual(deadline, time.time() + 35)
        self.restart()
        with closing(sqlite3.connect(self.dir / "test.db")) as db:
            self.assertEqual(
                db.execute("SELECT deadline FROM jobs WHERE id=?", (uid,)).fetchone()[
                    0
                ],
                deadline,
            )

    def test_stop_deadline(self):
        t = int(time.time()) + 5
        self.set_clock(t)
        uid = self.user.run("true")
        p = dict(self.poll, hold_lease=True)
        lease = self.worker.call("/poll", p)["job"]["lease"]
        active = {uid: {"lease": lease}}
        self.user.cancel(uid, grace=50)
        self.assertEqual(
            self.worker.call("/poll", dict(p, active=active))["terminate"][uid], 50
        )
        self.set_clock(t + 5)
        self.user.cancel(uid)
        self.restart()
        self.set_clock(t + 20)
        self.user.cancel(uid, grace=60)
        renewal = {"active": {uid: lease}}
        self.assertEqual(self.worker.call("/renew", renewal)["terminate"][uid], 0)
        self.set_clock(t + 35)
        self.rejected(
            409,
            self.worker.call,
            "/jobs/" + uid + "/logs",
            {"lease": lease, "offset": 0, "records": [{"time": 1, "text": "late"}]},
        )
        with closing(sqlite3.connect(self.dir / "test.db")) as db:
            self.assertEqual(
                db.execute(
                    "SELECT state,lease FROM jobs WHERE id=?", (uid,)
                ).fetchone(),
                ("cancelled", None),
            )
        self.assertFalse(self.worker.call("/renew", renewal)["keep"])
        self.rejected(
            409,
            self.worker.call,
            "/finish/" + uid,
            {"lease": lease, "code": 0, "log": ""},
        )
        next_id = self.user.run("true", cpu=2)
        reply = self.worker.call("/poll", dict(p, active=active))
        self.assertFalse(reply["keep"])
        self.assertEqual(reply["job"]["id"], next_id)

    def test_active_limit(self):
        self.rejected(
            422,
            self.worker.call,
            "/poll",
            dict(self.poll, active={str(i): {"lease": "x"} for i in range(1025)}),
        )

    def test_held_lease_reconciliation(self):
        other = self.issue("worker")
        self.assertTrue(self.worker.call("/poll", self.poll)["hold_lease"])
        uid = self.user.run("true", cpu=2)
        p = dict(self.poll, hold_lease=True)
        job = self.worker.call("/poll", p)["job"]
        self.assertTrue(job["hold_lease"])
        lease = job["lease"]
        finish = {"lease": lease, "log": "done", "code": 0}
        self.age_lease(uid)
        waiting = self.user.status(uid)
        self.assertEqual(waiting["state"], "running")
        self.assertTrue(waiting["awaiting_worker"])
        self.assertEqual(self.user.fleet(compact=True)["keys"][0]["awaiting_jobs"], 1)
        self.assertIn("reconnect", waiting["waiting"])
        self.assertNotIn("lease", waiting)
        self.assertTrue(
            self.user.call(f"/jobs/{uid}/wait?timeout=0")["awaiting_worker"]
        )
        self.rejected(409, other.call, "/finish/" + uid, finish)
        self.rejected(
            409, self.worker.call, "/finish/" + uid, dict(finish, lease="wrong")
        )
        self.assertFalse(other.call("/poll", p)["job"])
        self.assertFalse(self.worker.call("/renew", {"active": {}})["keep"])
        self.assertFalse(self.worker.call("/renew", {"active": {uid: "wrong"}})["keep"])
        self.assertEqual(
            self.worker.call("/renew", {"active": {uid: lease}})["keep"], [uid]
        )
        self.assertFalse(self.user.status(uid).get("awaiting_worker"))
        self.age_lease(uid)
        self.worker.call("/finish/" + uid, finish)
        self.rejected(409, self.worker.call, "/finish/" + uid, finish)
        self.assertEqual(self.user.status(uid)["state"], "succeeded")

    def test_missing_cancelled_and_revoked_held_attempts(self):
        p = dict(self.poll, hold_lease=True)
        for action in ("missing", "cancel", "revoke"):
            uid = self.user.run("true")
            job = self.worker.call("/poll", p)["job"]
            self.age_lease(uid)
            if action == "missing":
                self.worker.call("/poll", p)
                self.assertEqual(
                    self.user.status(uid)["failure"]["code"], "worker_attempt_missing"
                )
            elif action == "cancel":
                self.user.cancel(uid)
            else:
                node = self.user.status(uid)["node"]
                self.admin.call("/keys/" + node, method="DELETE")
            self.assertEqual(
                self.user.status(uid)["state"],
                "cancelled" if action == "cancel" else "lost",
            )
            self.rejected(
                401 if action == "revoke" else 409,
                self.worker.call,
                "/finish/" + uid,
                {"code": 0, "lease": job["lease"], "log": "late"},
            )

    def test_worker_keeps_finished_result_until_handshake(self):
        uid = self.user.run('echo saved > "$ORCHARD_OUTPUT/result"')
        call = self.worker.call
        stop = threading.Event()
        offline = threading.Event()
        resume = threading.Event()
        deliveries = []

        def simulate(path, body):
            if path == "/finish/" + uid:
                deliveries.append(body["result"])
                offline.set()
            if offline.is_set() and not resume.is_set():
                raise TimeoutError()
            return call(path, body)

        with (
            patch.object(worker, "LEASE_WATCHDOG_SECONDS", 0.3),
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
                self.assertTrue(offline.wait(6))
                time.sleep(0.9)
                self.age_lease(uid)
                self.assertTrue(self.user.status(uid)["awaiting_worker"])
                resume.set()
                detail = self.user.call(f"/jobs/{uid}/wait?timeout=8")
                self.assertEqual(detail["state"], "succeeded", detail)
                self.assertEqual(detail["attempt"], 1)
                self.assertEqual(len(deliveries), 2)
                self.assertEqual(deliveries[0], deliveries[1])
                path = self.dir / "result.zip"
                self.user.download(uid, path)
                with zipfile.ZipFile(path) as archive:
                    self.assertEqual(archive.read("result"), b"saved\n")
            finally:
                stop.set()
                thread.join(5)
                self.assertFalse(thread.is_alive())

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
            result = call(path, body)
            if path == "/poll" and not fallback:
                # Legacy coordinators must still trigger the old watchdog.
                result.pop("hold_lease", None)
            return result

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
