import json
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from orchard import Client
from worker import serve


def test_env(**extra):
    return {
        **{
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("ORCHARD_R2_", "ORCHARD_LOCAL_RESULT_"))
        },
        "ORCHARD_STORAGE_CONFIG": os.devnull,
        "ORCHARD_CHECK_UPDATES": "0",
        **extra,
    }


class Coordinator(unittest.TestCase):
    storage_env = None

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.url = "http://127.0.0.1:" + str(port)
        self.admin = Client(self.url, secrets.token_hex(32))
        self.clock_file = self.dir / "clock"
        self.start_server()
        self.worker = self.issue("worker")
        self.user = self.issue("submit")

    def start_server(self):
        port = int(self.url.rsplit(":", 1)[1])
        self.server = server = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import server,uvicorn,time,sys; from pathlib import Path; "
                    "clock=Path(sys.argv[1]); server.clock=lambda: float(clock.read_text()) if clock.exists() else time.time(); "
                    "uvicorn.run(server.app,port=int(sys.argv[2]),log_level='warning')"
                ),
                str(self.clock_file),
                str(port),
            ],
            env=test_env(
                **(self.storage_env or {}),
                ORCHARD_ADMIN=self.admin.key,
                ORCHARD_DB=str(self.dir / "test.db"),
            ),
        )
        self.addCleanup(server.wait)
        self.addCleanup(server.terminate)
        for _ in range(100):
            try:
                self.admin.call("/fleet")
                break
            except URLError:
                time.sleep(0.05)
        else:
            self.fail("Coordinator failed to start")

    def set_clock(self, seconds):
        tmp = self.dir / "next-clock"
        tmp.write_text(str(seconds))
        tmp.replace(self.clock_file)

    def restart(self):
        self.server.terminate()
        self.server.wait(10)
        self.start_server()

    def issue(self, role):
        return Client(
            self.url, self.admin.call("/keys", {"role": role, "name": role})["key"]
        )

    def rejected(self, code, fn, *args, **kwargs):
        with self.assertRaises(HTTPError) as err:
            fn(*args, **kwargs)
        err.exception.close()
        self.assertEqual(err.exception.code, code)


class Integration(Coordinator):
    def test_inline_project_admission_and_replay(self):
        import base64

        from test_agent import tar, zipped

        for make in (tar, zipped):
            blob = base64.b64encode(make({"src/orchard.db": b"inert"})).decode()
            self.rejected(
                422,
                self.user.call,
                "/jobs",
                {"command": "true", "cpu": 1, "ram": 2, "bundle": blob},
            )
        uid = self.user.run("true")
        self.user.cancel(uid)
        with closing(sqlite3.connect(self.dir / "test.db")) as db, db:
            db.execute(
                "UPDATE jobs SET bundle=?,spec=json_set(spec,'$.project',json('{}')) WHERE id=?",
                (blob, uid),
            )
        self.rejected(422, self.user.retry, uid)

    def test_local_result_validation(self):
        import base64

        from test_agent import tar, zipped

        p = {"host": "test", "cpu": 1, "ram": 2, "active": {}}
        uid = self.user.run("true")
        job = self.worker.call("/poll", p)["job"]
        path = "/finish/" + uid
        payload = {"lease": job["lease"], "log": "", "code": 1}
        for bad in [
            "",
            "bad!",
            "abcd",
            *(
                base64.b64encode(x).decode()
                for x in (
                    tar({"file": b"data"}),
                    zipped({"../bad": "data"}),
                    zipped({str(i): "" for i in range(5001)}),
                )
            ),
        ]:
            self.rejected(422, self.worker.call, path, dict(payload, result=bad))
        with (
            zipfile.ZipFile(self.dir / "oversize.zip", "w", zipfile.ZIP_DEFLATED) as z,
            z.open("data", "w") as out,
        ):
            for _ in range(129):
                out.write(bytes(1024**2))
        huge = base64.b64encode((self.dir / "oversize.zip").read_bytes()).decode()
        for bad in (huge, "A" * 16777220):
            self.rejected(422, self.worker.call, path, dict(payload, result=bad))
        self.assertEqual(self.user.status(uid)["state"], "running")
        blob = zipped({"output.key": "inert", "orchard.db": "inert"})
        data = base64.b64encode(blob).decode()
        self.worker.call(path, dict(payload, result=data, log="Timed out"))
        self.assertEqual(self.user.call(f"/jobs/{uid}/output", raw=True), blob)
        self.assertEqual(self.admin.call("/storage")["local_result_bytes"], len(data))
        self.storage_env = {"ORCHARD_LOCAL_RESULT_BUDGET_BYTES": str(len(data))}
        self.restart()
        other = self.user.run("true")
        lease = self.worker.call("/poll", p)["job"]["lease"]
        self.rejected(
            413,
            self.worker.call,
            "/finish/" + other,
            dict(payload, lease=lease, result=data),
        )
        self.worker.call("/finish/" + other, dict(payload, lease=lease))
        self.assertEqual(self.user.call(f"/jobs/{uid}/output", raw=True), blob)
        with closing(sqlite3.connect(self.dir / "test.db")) as db, db:
            db.execute("UPDATE jobs SET ended=1 WHERE id=?", (uid,))
        self.storage_env = {"ORCHARD_LOCAL_RESULT_DAYS": "1"}
        self.restart()
        self.rejected(404, self.user.call, f"/jobs/{uid}/output", raw=True)
        self.assertEqual(self.admin.call("/storage")["local_result_bytes"], 0)

    def test_legacy_result_and_unknown_lease(self):
        import base64

        from test_agent import zipped

        blob = zipped({"legacy": "data"})
        encoded = base64.b64encode(blob).decode()
        old = self.user.run("true")
        self.user.cancel(old)
        uid = self.user.run("true")
        job = self.worker.call(
            "/poll", {"host": "ci", "cpu": 1, "ram": 2, "active": {}}
        )["job"]
        with closing(sqlite3.connect(self.dir / "test.db")) as db, db:
            db.execute("UPDATE jobs SET result=? WHERE id=?", (encoded, old))
            db.execute("UPDATE jobs SET result_backend=NULL WHERE id=?", (uid,))
        self.restart()
        self.assertEqual(self.user.call(f"/jobs/{old}/output", raw=True), blob)
        payload = {"lease": job["lease"], "code": 0, "log": ""}
        self.rejected(
            422, self.worker.call, "/finish/" + uid, dict(payload, result=encoded)
        )
        self.worker.call("/finish/" + uid, payload)
        with closing(sqlite3.connect(self.dir / "test.db")) as db, db:
            db.execute("UPDATE jobs SET result='bad!' WHERE id=?", (old,))
        self.rejected(422, self.user.call, f"/jobs/{old}/output", raw=True)

    def test_worker_platform(self):
        p = {"host": "build", "cpu": 1, "ram": 2, "active": {}}
        self.assertTrue(self.worker.call("/poll", p)["worker_platform"])
        self.assertFalse(self.user.fleet()["keys"][0]["platform"])
        self.worker.call("/poll", dict(p, platform="linux", arch="x86_64"))
        node = self.user.fleet()["keys"][0]
        self.assertEqual((node["platform"], node["arch"]), ("linux", "x86_64"))
        self.rejected(422, self.worker.call, "/poll", dict(p, platform="<bad>"))

    def test_announced_disconnect_and_expired_heartbeat(self):
        def current():
            return self.user.fleet()["keys"][0]

        self.assertEqual(current()["availability"], "pending")
        p = {"host": "mini", "cpu": 1, "ram": 2, "active": {}}
        self.assertTrue(self.worker.call("/poll", p)["drain_status"])
        self.assertEqual(current()["availability"], "online")
        uid = self.user.run("true")
        for state in ("draining", "disconnected"):
            self.assertIsNone(self.worker.call("/poll", dict(p, drain=state))["job"])
            node = current()
            self.assertEqual(node["availability"], state)
            self.assertEqual(node["online"], state == "draining")
            self.assertTrue(node["paused"])
            self.assertIn("drain", self.user.status(uid)["waiting"])
        self.assertIsNone(self.worker.call("/poll", dict(p, paused=True))["job"])
        self.assertEqual(current()["availability"], "paused")
        with closing(sqlite3.connect(self.dir / "test.db")) as c:
            c.execute("UPDATE keys SET seen=seen-1095 WHERE role='worker'")
            c.commit()
        self.assertEqual(current()["availability"], "offline")
        self.assertIn("heartbeat", current()["availability_reason"])
        self.assertEqual(self.worker.call("/poll", p)["job"]["id"], uid)
        self.assertEqual(current()["availability_reason"], "")

    def test_fleet_during_worker_replacement(self):
        old = self.user.fleet()["keys"][0]["id"]
        replacement = self.issue("worker")
        nodes = {n["id"]: n for n in self.user.fleet()["keys"]}
        new = next(uid for uid in nodes if uid != old)
        self.assertFalse(nodes[new]["online"])
        poll = {"cpu": 8, "ram": 10, "gpu": True, "host": "mini", "active": {}}
        replacement.call("/poll", poll)
        both = {n["id"]: n for n in self.user.fleet()["keys"]}
        self.assertTrue(both[new]["online"])
        self.assertFalse(both[old]["online"])
        self.admin.call("/keys/" + old, method="DELETE")
        self.assertEqual([n["id"] for n in self.user.fleet()["keys"]], [new])

    def test_routing(self):
        for client, path, body in [
            (self.worker, "/jobs", {}),
            (self.user, "/keys", {}),
            (Client(self.url, "bad"), "/fleet", None),
        ]:
            with self.assertRaises(HTTPError) as err:
                client.call(path, body)
            self.assertIn(err.exception.code, [401, 403])
            err.exception.close()
        gpu = self.user.run("echo GPU", gpu=True)
        cpu = self.user.run("echo CPU")
        other = self.issue("worker")
        p = {"host": "test", "cpu": 3, "ram": 4, "gpu": False, "active": {}}
        j = self.worker.call("/poll", p)["job"]
        self.assertEqual(j["id"], cpu)
        p["gpu"] = True
        g = self.worker.call("/poll", p)["job"]
        self.assertEqual(g["id"], gpu)
        self.user.run("echo second", gpu=True, ram=1)
        self.assertIsNone(self.worker.call("/poll", p)["job"])
        with self.assertRaises(HTTPError) as err:
            other.call("/finish/" + gpu, {"lease": g["lease"], "log": "", "code": 0})
        err.exception.close()
        self.assertIsNotNone(other.call("/poll", p)["job"])

    def test_execution(self):
        project = self.dir / "project"
        project.mkdir()
        (project / "test.sh").write_text(
            'echo running; echo "$ORCHARD_CPU $ORCHARD_RAM $ORCHARD_RAM_GIB" > "$ORCHARD_OUTPUT/result"'
        )
        large = self.user.run("false", ram=9)
        uid = self.user.run("bash test.sh", project=project, cpu=2, ram=3)
        cancel = self.user.run("sleep 100", cpu=2)
        proc = subprocess.Popen(
            [sys.executable, "worker.py"], stdin=subprocess.PIPE, text=True
        )
        self.addCleanup(proc.wait, 10)
        self.addCleanup(proc.stdin.close)
        proc.stdin.write(
            json.dumps(
                {
                    "url": self.url,
                    "key": self.worker.key,
                    "cpu": 2,
                    "ram": 4,
                    "gpu": False,
                    "host": "ci",
                }
            )
            + "\n"
        )
        proc.stdin.flush()

        def until(uid, state):
            for _ in range(100):
                j = self.user.call("/jobs/" + uid)
                if j["state"] == state:
                    return j
                time.sleep(0.15)
            self.fail(str(j))

        self.assertIn("running", until(uid, "succeeded")["log"])
        self.user.download(uid, self.dir / "out.zip")
        with zipfile.ZipFile(self.dir / "out.zip") as z:
            self.assertEqual(z.read("result"), b"2 3 3\n")
        until(cancel, "running")
        self.user.call("/jobs/" + cancel + "/cancel", {})
        until(cancel, "cancelled")
        until(large, "queued")

    def test_viewer(self):
        viewer = self.issue("viewer")
        uid = self.user.run("date")
        self.assertEqual(viewer.fleet()["role"], "viewer")
        self.assertEqual(viewer.status(uid)["command"], "date")
        self.rejected(403, viewer.run, "date")
        self.rejected(403, viewer.cancel, uid)
        self.rejected(403, viewer.retry, uid)
        self.rejected(403, viewer.call, "/keys", {"role": "worker", "name": "test"})

    def test_queue_and_revocation(self):
        node = self.user.fleet()["keys"][0]["id"]
        uid = self.user.run("date", target=node, gpu=True, cpu=3)

        def reason():
            return self.user.status(uid)["waiting"]

        self.assertEqual(reason(), "Target worker offline")
        p = {"host": "Mac", "active": {}, "cpu": 2, "ram": 4, "paused": True}
        for settings, expected in [
            ({}, "Eligible workers paused"),
            ({"paused": False}, "Needs a GPU-enabled worker"),
            ({"gpu": True}, "Needs more CPU cores"),
            ({"cpu": 3, "ram": 1}, "Needs more memory"),
        ]:
            p.update(settings)
            self.worker.call("/poll", p)
            self.assertEqual(reason(), expected)
        request = Request(
            self.url + "/keys/" + node,
            method="DELETE",
            headers={"Authorization": "Bearer " + self.admin.key},
        )
        with urlopen(request) as r:
            self.assertEqual(r.status, 200)
        self.assertEqual(self.user.status(uid)["state"], "cancelled")
        self.rejected(401, self.worker.call, "/poll", p)
        self.rejected(422, self.user.retry, uid)
        copy = self.user.retry(uid, target="")
        self.assertEqual(self.user.status(copy)["parent"], uid)
        self.assertEqual(self.user.status(copy)["waiting"], "No workers registered")

    def test_retention(self):
        project = self.dir / "source"
        project.mkdir()
        (project / "hello").write_text("example")
        p = {"host": "Mac", "active": {}, "cpu": 2, "ram": 4}
        for retain in [False, True]:
            uid = self.user.run("cat hello", project=project, keep_project=retain)
            j = self.worker.call("/poll", p)["job"]
            self.rejected(409, self.user.retry, uid)
            self.worker.call(
                "/finish/" + uid, {"lease": j["lease"], "code": 0, "log": "ok"}
            )
            self.assertEqual(self.user.status(uid)["replayable"], retain)
            with closing(sqlite3.connect(self.dir / "test.db")) as c:
                self.assertEqual(
                    c.execute("SELECT bundle FROM jobs WHERE id=?", (uid,)).fetchone()[
                        0
                    ],
                    j["bundle"] if retain else "",
                )
            if not retain:
                self.rejected(409, self.user.retry, uid)
            else:
                copy = self.user.retry(uid)
                rerun = self.worker.call("/poll", p)["job"]
                self.assertEqual(rerun["id"], copy)
                self.assertEqual(rerun["bundle"], j["bundle"])
                self.assertNotEqual(rerun["lease"], j["lease"])
                self.assertEqual(self.user.status(uid)["state"], "succeeded")

    def test_expiry_and_stale_completion(self):
        p = {"host": "test", "active": {}, "cpu": 2, "ram": 4}
        uid = self.user.run("date")
        j = self.worker.call("/poll", p)["job"]
        with closing(sqlite3.connect(self.dir / "test.db")) as c, c:
            c.execute("UPDATE jobs SET expires=0 WHERE id=?", (uid,))
        self.rejected(
            409,
            self.worker.call,
            "/finish/" + uid,
            {"lease": j["lease"], "code": 0, "log": "late"},
        )
        self.assertEqual(self.user.status(uid)["failure"]["code"], "lease_expired")
        self.assertEqual(self.user.status(uid)["state"], "lost")
        self.assertIsNone(self.worker.call("/poll", p)["job"])

    def test_cli(self):
        def cli(*args):
            return subprocess.check_output(
                [sys.executable, "orchard.py", *args],
                env=dict(os.environ, ORCHARD_KEY=self.user.key, ORCHARD_URL=self.url),
                text=True,
            ).strip()

        uid = cli("--detach", "echo hello")
        self.assertEqual(json.loads(cli("--jobs", "--json"))[0]["id"], uid)
        machines = cli("--machines")
        self.assertIn("offline", machines)
        self.assertIn("Waiting for the first heartbeat", machines)
        self.assertEqual(
            json.loads(cli("--machines", "--json"))[0]["availability"], "pending"
        )
        self.assertEqual(cli("--cancel", uid), "cancelled")
        copy = cli("--retry", uid, "--detach")
        self.assertEqual(json.loads(cli("--status", copy, "--json"))["parent"], uid)

    def test_stalled_upload_does_not_block_worker(self):
        first = self.user.run("echo one")
        second = self.user.run("echo two")
        stalled, release, finished, stop = [threading.Event() for _ in range(4)]
        client = self.worker

        class Delayed:
            attempts = 0

            def call(self, path, body):
                if path == "/finish/" + first:
                    self.attempts += 1
                    if self.attempts == 1:
                        stalled.set()
                        release.wait(8)
                        raise TimeoutError("test transport failure")
                response = client.call(path, body)
                if path == "/finish/" + second:
                    finished.set()
                return response

        delayed = Delayed()
        policy = {
            "host": "Mac",
            "cpu": 2,
            "ram": 4,
            "gpu": False,
            "path": "/usr/bin:/bin",
        }
        thread = threading.Thread(
            target=serve, args=(policy, delayed, stop, threading.Event(), 0.12)
        )
        thread.start()
        try:
            self.assertTrue(stalled.wait(4))
            self.assertTrue(finished.wait(4))
            self.assertEqual(self.user.status(first)["state"], "running")
            self.assertEqual(self.user.status(second)["state"], "succeeded")
            release.set()
            for _ in range(50):
                if self.user.status(first)["state"] == "succeeded":
                    break
                time.sleep(0.1)
            self.assertEqual(delayed.attempts, 2)
            self.assertEqual(self.user.status(first)["state"], "succeeded")
        finally:
            release.set()
            stop.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_drain_waits_for_timeout_and_leaves_queue(self):
        uid = self.user.run(
            'echo completed > "$ORCHARD_OUTPUT/partial"; sleep 20', timeout=1, retries=2
        )
        other = self.user.run("echo queued")
        stop, paused, draining = [threading.Event() for _ in range(3)]
        policy = {
            "host": "Mac",
            "cpu": 1,
            "ram": 2,
            "gpu": False,
            "path": "/usr/bin:/bin",
        }
        thread = threading.Thread(
            target=serve, args=(policy, self.worker, stop, paused, 0.15, draining)
        )
        thread.start()
        try:
            for _ in range(100):
                if self.user.status(uid)["state"] == "running":
                    break
                time.sleep(0.02)
            paused.set()
            draining.set()
            thread.join(6)
            self.assertFalse(thread.is_alive())
            job = self.user.status(uid)
            self.assertEqual(job["state"], "failed")
            self.assertIn("Timed out", job["log"])
            self.assertEqual(job["failure"]["code"], "timeout")
            self.assertEqual(job["attempt"], 1)
            self.assertEqual(job["code"], -9)
            self.assertTrue(job["inline"])
            path = self.dir / "partial.zip"
            self.user.download(uid, path)
            with zipfile.ZipFile(path) as archive:
                self.assertEqual(archive.read("partial"), b"completed\n")
            self.assertEqual(self.user.status(other)["state"], "queued")
            node = self.user.fleet()["keys"][0]
            self.assertEqual(node["availability"], "disconnected")
            self.assertFalse(node["online"])
        finally:
            stop.set()
            thread.join(5)


def exercise_stale_result():
    """Run only in a child with its own temporary database."""
    import base64
    from unittest.mock import patch

    import server
    from test_agent import zipped

    check = unittest.TestCase()
    node = server.issue(server.Key(role="worker", name="ci"), who="admin")["id"]
    uid = server.submit(server.Job(cpu=1, ram=2, command="true"), who="admin")["id"]
    job = server.poll(server.Poll(host="ci", cpu=1, ram=2, active={}), node=node)["job"]
    payload = server.Finish(
        lease=job["lease"],
        code=0,
        log="",
        result=base64.b64encode(zipped({"out": "ok"})).decode(),
    )
    decode = server.decode_result

    def concurrent_stop(data):
        # Must be able to acquire the writer while decoding is in progress.
        with closing(sqlite3.connect(server.db, timeout=0)) as db, db:
            db.execute("UPDATE jobs SET state='stopping',deadline=0 WHERE id=?", (uid,))
        return decode(data)

    with patch.object(server, "decode_result", side_effect=concurrent_stop):
        with check.assertRaises(server.HTTPException) as rejected:
            server.finish(uid, payload, node=node)
        check.assertEqual(rejected.exception.status_code, 409)
    with closing(sqlite3.connect(server.db)) as db:
        check.assertEqual(
            db.execute("SELECT state,result,result_bytes FROM jobs").fetchone(),
            ("cancelled", None, 0),
        )


class Migration(unittest.TestCase):
    def test_deadline_during_result_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = test_env(
                ORCHARD_ADMIN=secrets.token_hex(32),
                ORCHARD_DB=str(Path(tmp) / "race.db"),
            )
            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import test_orchard; test_orchard.exercise_stale_result()",
                ],
                env=env,
                check=True,
            )

    def test_old_database(self):
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "old.db")
            with closing(sqlite3.connect(db)) as c, c:
                c.execute("""CREATE TABLE jobs(id TEXT PRIMARY KEY, created REAL, spec TEXT, bundle TEXT,
                state TEXT, node TEXT, lease TEXT, expires REAL, log TEXT DEFAULT '', result TEXT,
                code INTEGER, started REAL, ended REAL)""")
                c.execute("""INSERT INTO jobs(id,created,spec,bundle,state,ended,log)
                VALUES ('old',1,'{}','','succeeded',2,'old log'), ('new',3,'{}','','queued',NULL,'')""")
            env = test_env(ORCHARD_ADMIN=secrets.token_hex(32), ORCHARD_DB=db)
            for _ in range(2):
                subprocess.run(
                    [sys.executable, "-c", "import server"], env=env, check=True
                )
            with closing(sqlite3.connect(db)) as c:
                self.assertEqual(
                    c.execute(
                        "SELECT id,log,replayable FROM jobs ORDER BY created"
                    ).fetchall(),
                    [("old", "old log", 0), ("new", "", 1)],
                )


if __name__ == "__main__":
    unittest.main()
