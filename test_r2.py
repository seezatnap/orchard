"""Exercise the direct S3 data path without any cloud credentials or account."""

import hashlib
import importlib.util
import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
import unittest
import zipfile
from contextlib import closing, contextmanager
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import transfers
from orchard import Client, OrchardError
from storage import DAY, PART, Store
from test_orchard import Coordinator
from test_orchard import test_env as isolated_env


def check_busy_validators(oid):
    """Run in a separate interpreter with the temporary database and R2 emulator."""
    import projects
    import server

    test = unittest.TestCase()
    with patch.object(server.validation_slots, "acquire", return_value=False):
        result = server.validate_project("", oid, "admin", ["data"])
        test.assertEqual(result["files"], 1)
        with test.assertRaises(projects.InvalidProject):
            server.validate_project("", oid, "admin", ["missing"])
        with server.transaction() as (c, _):
            c.execute("UPDATE objects SET validation=NULL WHERE id=?", (oid,))
        for bundle, source in [("", oid), ("eA==", "")]:
            with test.assertRaises(server.HTTPException) as error:
                server.validate_project(bundle, source, "admin", [])
            test.assertEqual(error.exception.status_code, 503)


@unittest.skipUnless(
    importlib.util.find_spec("moto"),
    "Install moto[server] for the S3 integration tests",
)
class R2(Coordinator):
    def setUp(self):
        from moto.server import ThreadedMotoServer

        logging.getLogger("werkzeug").setLevel(logging.ERROR)
        srv = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
        srv.start()
        self.addCleanup(srv.stop)
        host, port = srv.get_host_and_port()
        config = {
            "ENDPOINT": f"http://{host}:{port}",
            "ACCESS_KEY_ID": "test",
            "SECRET_ACCESS_KEY": "test-secret",
            "BUCKET": "orchard-" + os.urandom(6).hex(),
            "REGION": "us-east-1",
        }
        self.storage_env = {"ORCHARD_R2_" + k: v for k, v in config.items()}
        self.store = Store(config)
        self.store.client.create_bucket(Bucket=config["BUCKET"])
        super().setUp()

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.dir / "test.db")) as c, c:
            c.row_factory = sqlite3.Row
            yield c, time.time()

    def run_worker(self, uid, expected="succeeded"):
        proc = subprocess.Popen(
            [sys.executable, "worker.py"], stdin=subprocess.PIPE, text=True
        )
        self.addCleanup(proc.wait, 10)
        self.addCleanup(proc.stdin.close)
        print(
            json.dumps(
                {
                    "url": self.url,
                    "key": self.worker.key,
                    "cpu": 2,
                    "ram": 4,
                    "gpu": False,
                    "host": "ci",
                }
            ),
            file=proc.stdin,
            flush=True,
        )
        for _ in range(200):
            j = self.user.status(uid)
            if j["ended"]:
                break
            time.sleep(0.15)
        self.assertEqual(j["state"], expected, j["log"])
        return j

    def test_upload_waits_for_worker_reconciliation_after_lost_response(self):
        import threading

        import worker

        uid = self.user.run('echo checkpoint > "$ORCHARD_OUTPUT/data"')
        p = {
            "host": "ci",
            "cpu": 2,
            "ram": 4,
            "gpu": False,
            "active": {},
            "r2": True,
            "hold_lease": True,
        }
        job = self.worker.call("/poll", p)["job"]
        run = worker.Run(job, dict(p, path="/usr/bin:/bin"))
        registered = threading.Event()
        stop = threading.Event()
        call = self.worker.call
        ids = []

        def interrupt(path, body):
            result = call(path, body)
            if path.endswith("/uploads"):
                ids.append(result["id"])
                if len(ids) == 1:
                    registered.set()
                    raise TimeoutError()
            return result

        with (
            patch.object(self.worker, "call", side_effect=interrupt),
            patch("transfers.time"),
        ):
            thread = threading.Thread(
                target=run.run,
                args=(self.worker, stop, threading.Semaphore(), threading.Semaphore()),
            )
            thread.start()
            try:
                self.assertTrue(registered.wait(5))
                with self.transaction() as (db, _):
                    db.execute("UPDATE jobs SET expires=0 WHERE id=?", (uid,))
                self.assertFalse(run.done.wait(0.5))
                self.assertEqual(len(ids), 1)
                self.assertTrue(self.user.status(uid)["awaiting_worker"])
                reply = call("/poll", dict(p, active={uid: run.progress()}))
                run.reconcile(uid in reply["keep"])
                self.assertTrue(run.done.wait(8))
            finally:
                stop.set()
                thread.join(5)
        self.assertEqual(ids, [ids[0], ids[0]])
        self.assertEqual(self.user.status(uid)["state"], "succeeded")
        dest = self.dir / "checkpoint"
        self.user.download_file(uid, ids[0], dest)
        self.assertEqual(dest.read_text(), "checkpoint\n")

    def test_checkpoint_retry_after_lost_registration_and_console_failure(self):
        import io
        import threading
        from urllib.error import HTTPError

        import worker

        # Use ORCHARD_TEST_CHECKPOINT_BYTES=121000000 for the reported size.
        size = int(os.environ.get("ORCHARD_TEST_CHECKPOINT_BYTES", PART + 1234))
        uid = self.user.run(
            f'echo trained; for x in best last; do truncate -s {size} "$ORCHARD_OUTPUT/$x.pt"; done'
        )
        policy = {
            "host": "ci",
            "cpu": 2,
            "ram": 4,
            "gpu": False,
            "path": "/usr/bin:/bin",
        }
        job = self.worker.call(
            "/poll",
            {
                "host": "ci",
                "cpu": 2,
                "ram": 4,
                "gpu": False,
                "active": {},
                "r2": True,
                "observations": True,
            },
        )["job"]
        call = self.worker.call
        registrations = []

        def flaky(path, body):
            if path.endswith("/uploads"):
                if body["kind"] == "log":
                    raise HTTPError(
                        path, 500, "Internal Server Error", {}, io.BytesIO()
                    )
                result = call(path, body)
                registrations.append(result["id"])
                if len(registrations) == 1:
                    raise TimeoutError()
                return result
            return call(path, body)

        with (
            patch.object(self.worker, "call", side_effect=flaky),
            patch("transfers.time", **{"sleep.return_value": None}),
        ):
            worker.Run(job, policy).run(
                self.worker,
                threading.Event(),
                threading.Semaphore(),
                threading.Semaphore(),
            )
        detail = self.user.status(uid)
        self.assertEqual(len(registrations), 3, detail["log"])
        self.assertEqual(registrations[0], registrations[1])
        self.assertEqual(detail["failure"]["code"], "output_failed")
        self.assertIn("console.jsonl during registration (HTTP 500", detail["log"])
        self.assertEqual({f["name"] for f in detail["files"]}, {"best.pt", "last.pt"})
        digest = hashlib.sha256()
        for _ in range(size // 1000000):
            digest.update(bytes(1000000))
        digest.update(bytes(size % 1000000))
        for f in detail["files"]:
            self.assertEqual(f["size"], size)
            self.assertEqual(f["sha256"], digest.hexdigest())
            with self.store.client.get_object(**self.store.params(f["id"]))[
                "Body"
            ] as stream:
                check = hashlib.sha256()
                while block := stream.read(1024**2):
                    check.update(block)
                self.assertEqual(check.hexdigest(), f["sha256"])
        self.assertEqual(self.user.call("/storage")["used"], 2 * size)
        print("Verified checkpoint bytes", size, "x2")

    def test_timeout_publishes_partial_files_without_retry(self):
        uid = self.user.run(
            'echo started; mkdir "$ORCHARD_OUTPUT/logs"; '
            'echo built > "$ORCHARD_OUTPUT/logs/build.log"; '
            'printf partial > "$ORCHARD_OUTPUT/results"; '
            'ln -s /etc/hosts "$ORCHARD_OUTPUT/link"; sleep 30',
            timeout=2,
            retries=2,
        )
        job = self.run_worker(uid, expected="failed")
        self.assertEqual((job["code"], job["attempt"]), (-9, 1))
        self.assertEqual(job["failure"]["code"], "timeout")
        self.assertEqual(job["failure"]["phase"], "execution")
        self.assertIn("partial", job["failure"]["hint"])
        self.assertIn("incomplete", job["log"])
        self.assertTrue(job["output"])
        self.assertFalse(job["inline"])
        self.assertEqual(
            {x["name"] for x in job["files"]},
            {"console.jsonl", "logs/build.log", "results"},
        )
        path = self.dir / "partial.zip"
        self.user.download(uid, path)
        with zipfile.ZipFile(path) as archive:
            self.assertEqual(archive.read("logs/build.log"), b"built\n")
            self.assertEqual(archive.read("results"), b"partial")
            self.assertNotIn("link", archive.namelist())

    def test_agent_source_reuse_deadline(self):
        from datetime import datetime

        path = self.dir / "source.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("data", "sample")
        agent = self.dir / "agent.pyz"
        agent.write_bytes(self.user.call("/orchard-agent.pyz", raw=True))

        def stage(hours):
            return json.loads(
                subprocess.check_output(
                    [
                        sys.executable,
                        str(agent),
                        "upload-source",
                        "--project",
                        str(path),
                        "--reuse-hours",
                        str(hours),
                        "--json",
                    ],
                    env={
                        "ORCHARD_URL": self.url,
                        "ORCHARD_KEY": self.user.key,
                        "PATH": os.environ["PATH"],
                    },
                    timeout=15,
                )
            )

        first = stage(4)
        self.assertFalse(first["reused"])
        again = stage(1)
        self.assertTrue(again["reused"])
        self.assertEqual(first["id"], again["id"])
        self.assertEqual(first["reuse_until_utc"], again["reuse_until_utc"])
        self.assertAlmostEqual(
            datetime.fromisoformat(again["reuse_until_utc"]).timestamp(),
            first["reuse_until"],
            delta=1,
        )
        self.assertAlmostEqual(first["reuse_until"], time.time() + 14400, delta=20)

    def test_failed_output_zip_from_agent(self):
        uid = self.user.run('echo partial > "$ORCHARD_OUTPUT/result.txt"; exit 3')
        self.run_worker(uid, expected="failed")
        with self.assertRaises(OrchardError) as error:
            self.user.call(f"/jobs/{uid}/output", raw=True)
        with error.exception as problem:
            self.assertEqual(problem.kind, "r2_output")
            self.assertIn(f"/jobs/{uid}/files", problem.message)
            self.assertIn("orchard-agent output", problem.hint)
        archive = self.dir / "out.zip"
        agent = self.dir / "agent.pyz"
        agent.write_bytes(self.user.call("/orchard-agent.pyz", raw=True))

        def download():
            return subprocess.run(
                [sys.executable, str(agent), "output", uid, str(archive), "--json"],
                check=False,
                env={
                    "ORCHARD_URL": self.url,
                    "ORCHARD_KEY": self.user.key,
                    "PATH": os.environ["PATH"],
                },
                capture_output=True,
                text=True,
                timeout=20,
            )

        result = download()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(json.loads(result.stdout)["file"], str(archive))
        with zipfile.ZipFile(archive) as z:
            self.assertEqual(z.namelist(), ["result.txt"])
            self.assertEqual(z.read("result.txt"), b"partial\n")
        archive.write_bytes(b"existing")
        self.assertEqual(download().returncode, 2)
        self.assertEqual(archive.read_bytes(), b"existing")

    def test_backend_bound_to_attempt(self):
        import base64

        from test_agent import zipped

        inline = base64.b64encode(zipped({"src": "inert"})).decode()
        p = {"cpu": 1, "ram": 2, "active": {}, "host": "ci", "r2": True}
        for use_input in (False, True):
            uid = self.user.call(
                "/jobs",
                {
                    "bundle": inline if use_input else "",
                    "command": "true",
                    "cpu": 1,
                    "ram": 2,
                },
            )["id"]
            job = self.worker.call("/poll", p)["job"]
            self.assertEqual(job["storage"]["backend"], "r2")
            payload = {"lease": job["lease"], "log": "ok", "code": 0}
            before = self.admin.call("/storage")
            self.rejected(
                422, self.worker.call, "/finish/" + uid, dict(payload, result=inline)
            )
            self.assertEqual(before, self.admin.call("/storage"))
            self.assertEqual(self.user.status(uid)["state"], "running")
            with self.transaction() as (db, _):
                self.assertIsNone(
                    db.execute("SELECT result FROM jobs WHERE id=?", (uid,)).fetchone()[
                        0
                    ]
                )
            path = self.dir / "file"
            path.write_text("ok")
            transfers.upload(self.worker, path, "file", "artifact", job)
            self.worker.call(
                "/finish/" + uid, dict(payload, result=None) if use_input else payload
            )
            self.rejected(
                409, self.worker.call, "/finish/" + uid, dict(payload, result=inline)
            )
            self.assertEqual(self.user.status(uid)["files"][0]["name"], "file")
            self.assertFalse(self.user.status(uid)["inline"])

    def test_storage_change_at_restart(self):
        import base64

        from test_agent import zipped

        p = {
            "cpu": 1,
            "ram": 2,
            "active": {},
            "host": "ci",
            "r2": True,
            "observations": True,
        }
        uid = self.user.run("true", retries=1, backoff=1)
        job = self.worker.call("/poll", p)["job"]
        r2 = self.storage_env
        self.storage_env = {}
        self.restart()
        inline = base64.b64encode(zipped({"out": "ok"})).decode()
        payload = {"lease": job["lease"], "log": "", "code": 1, "command_failed": True}
        self.rejected(
            422, self.worker.call, "/finish/" + uid, dict(payload, result=inline)
        )
        retry = self.worker.call("/finish/" + uid, payload)
        self.set_clock(retry["retry_at"] + 1)
        job = self.worker.call("/poll", p)["job"]
        self.assertEqual(job["storage"]["backend"], "local")
        self.storage_env = r2
        self.restart()
        self.rejected(
            422,
            self.worker.call,
            "/jobs/" + uid + "/uploads",
            {"lease": job["lease"], "kind": "artifact", "name": "out", "size": 2},
        )
        self.worker.call(
            "/finish/" + uid, dict(payload, lease=job["lease"], result=inline)
        )
        self.assertTrue(self.user.status(uid)["inline"])

    def test_input_policy_and_cached_manifest(self):
        from test_agent import zipped

        path = self.dir / "input.zip"
        path.write_bytes(zipped({"orchard.db-shm": "inert"}))
        self.rejected(400, transfers.upload, self.user, path, "input.zip", "source")
        with self.transaction() as (c, _):
            self.assertFalse(
                c.execute("SELECT 1 FROM objects WHERE state!='deleting'").fetchone()
            )
        path.write_bytes(zipped({"clean": "data"}))
        oid = self.user.upload_source(path)
        with self.transaction() as (c, _):
            c.execute(
                "UPDATE objects SET validation=json_set(validation,'$.paths[0]','nested/id_rsa') WHERE id=?",
                (oid,),
            )
        self.rejected(422, self.user.run, "true", source=oid)
        self.rejected(422, self.user.upload_source, path)
        with self.transaction() as (c, _):
            c.execute(
                "UPDATE objects SET validation=json_remove(validation,'$.paths') WHERE id=?",
                (oid,),
            )
        self.assertTrue(self.user.run("true", source=oid))

    def test_source_digest_only_reuses_available_same_key_archives(self):
        path = self.dir / "data.zip"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("data", "original")
        self.assertTrue(self.user.call("/storage")["source_digest_lookup"])
        first = self.user.upload_source(path, reuse_hours=1)
        with patch("transfers.request", side_effect=AssertionError("unexpected part")):
            self.assertEqual(self.user.upload_source(path, reuse_hours=4), first)
            self.assertEqual(self.user.upload_source(path, reuse_hours=1), first)
            uid = self.user.run("true", project=path)
        entry = self.user.sources()["sources"][0]
        self.assertAlmostEqual(entry["reuse_until"], time.time() + 14400, delta=10)
        self.assertEqual(self.user.status(uid)["source"], first)
        self.assertEqual(self.user.call("/storage")["used"], path.stat().st_size)
        self.assertNotEqual(self.issue("agent").upload_source(path), first)
        self.user.cancel(uid)
        with self.transaction() as (c, _):
            c.execute("UPDATE objects SET reuse_until=1 WHERE id=?", (first,))
        second = self.user.upload_source(path)
        self.assertNotEqual(second, first)
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("data", "modified")
        self.assertNotEqual(self.user.upload_source(path), second)
        self.rejected(
            422,
            self.user.call,
            "/sources",
            {"kind": "source", "name": "x", "size": 123, "reuse_sha256": "invalid"},
        )

    def produce_trace(self, code=0):
        uid = self.user.run("true")
        policy = {"cpu": 1, "ram": 2, "active": {}, "host": "test", "r2": True}
        job = self.worker.call("/poll", policy)["job"]
        trace = self.dir / "trace"
        trace.write_bytes(b"ab\0cd")
        oid = transfers.upload(self.worker, trace, "ord2m.bin", "artifact", job)
        self.rejected(422, self.user.run, "true", input_artifact=oid)
        self.worker.call(
            "/finish/" + uid, {"lease": job["lease"], "code": code, "log": ""}
        )
        return uid, oid, policy

    def test_artifact_trust_boundaries(self):
        _, oid, policy = self.produce_trace()
        self.rejected(422, self.user.run, "true", input_artifact=oid, sensitive=False)
        key = self.admin.call(
            "/keys", {"role": "worker", "name": "remote", "untrusted": True}
        )
        remote = Client(self.url, key["key"])
        uid = self.admin.run("true", target=key["id"], sensitive=False)
        job = remote.call("/poll", policy)["job"]
        self.assertEqual(set(job["storage"]), {"backend", "file_limit", "job_limit"})
        file_id = transfers.upload(
            remote, self.dir / "trace", "trace.bin", "artifact", job
        )
        remote.call("/finish/" + uid, {"lease": job["lease"], "code": 0, "log": ""})
        self.assertTrue(self.admin.status(uid)["files"][0]["untrusted"])
        self.rejected(422, self.admin.run, "true", input_artifact=file_id)
        self.admin.run(
            "true", target=key["id"], sensitive=False, input_artifact=file_id
        )

    def test_input_artifact_private_copies(self):
        uid, oid, _ = self.produce_trace(code=1)
        archive = self.dir / "compare.zip"
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("reference", b"ab\0cd")
        source = self.user.upload_source(archive)
        cmd = 'set -e; cmp reference "$ORCHARD_INPUT_ARTIFACT"; chmod u+w "$ORCHARD_INPUT_ARTIFACT"; echo changed > "$ORCHARD_INPUT_ARTIFACT"'
        job = self.user.submit(
            cmd, source=source, input_artifact=oid, keep_project=True
        )
        result = self.run_worker(job.id)
        info = result["artifact_info"]
        self.assertEqual((info["job"], info["attempt"], info["size"]), (uid, 1, 5))
        self.assertNotIn("url", info)
        self.assertIn("default 3600", result["timeout_warning"])
        retry = self.user.retry(job.id)
        for _ in range(150):
            detail = self.user.status(retry)
            if detail["ended"]:
                break
            time.sleep(0.1)
        self.assertEqual(detail["state"], "succeeded", detail["log"])
        self.assertEqual(
            self.store.client.get_object(**self.store.params(oid))["Body"].read(),
            b"ab\0cd",
        )

    def test_input_artifact_access_and_lifetime(self):
        uid, oid, policy = self.produce_trace()
        other = self.issue("submit")
        self.rejected(422, other.run, "true", input_artifact=oid)
        self.rejected(
            422,
            self.user.call,
            "/jobs",
            {"command": "true", "cpu": 1, "ram": 2, "input_artifact": uid},
        )
        owner = self.user.status(uid)["agent"]["id"]
        with self.transaction() as (c, _):
            for field, value in [
                ("sha256", None),
                ("kind", "log"),
                ("state", "deleting"),
                ("size", self.store.file_limit + 1),
            ]:
                old = c.execute(
                    f"SELECT {field} FROM objects WHERE id=?", (oid,)
                ).fetchone()[0]
                c.execute(f"UPDATE objects SET {field}=? WHERE id=?", (value, oid))
                self.assertIsNone(self.store.artifact_input(c, time.time(), oid, owner))
                c.execute(f"UPDATE objects SET {field}=? WHERE id=?", (old, oid))
        follow = self.user.run("true", input_artifact=oid)
        reply = self.worker.call("/poll", policy)
        self.assertTrue(reply["artifact_inputs"])
        self.assertIsNone(reply["job"])
        self.assertIn("0.6.12", self.user.status(follow)["waiting"])
        with self.transaction() as (c, now):
            c.execute(
                "UPDATE jobs SET ended=? WHERE id=?",
                (now - (self.store.days + 1) * DAY, uid),
            )
        self.store.cleanup(self.transaction)
        self.rejected(422, self.user.run, "true", input_artifact=oid)
        job = self.worker.call("/poll", dict(policy, artifact_inputs=True))["job"]
        path = f"/jobs/{follow}/input-artifact"
        body = {"lease": job["lease"]}
        self.rejected(409, self.issue("worker").call, path, body)
        self.rejected(409, self.worker.call, path, {"lease": "wrong"})
        self.rejected(403, self.user.call, path, body)
        self.rejected(422, self.worker.call, path, dict(body, id=oid))
        self.store.cleanup(self.transaction)
        self.assertEqual(
            self.worker.call(path, body)["sha256"], job["artifact_info"]["sha256"]
        )
        self.worker.call("/finish/" + follow, dict(body, code=0, log=""))
        self.rejected(409, self.worker.call, path, body)
        self.assertFalse(self.user.status(follow)["replayable"])
        self.rejected(422, self.user.retry, follow)
        pin = f"/jobs/{uid}/files/{oid}/pin"
        self.admin.call(pin, {"pinned": True})
        self.assertTrue(self.user.status(follow)["replayable"])
        self.rejected(422, other.retry, follow)
        self.user.cancel(self.user.retry(follow))
        self.admin.call(pin, {"pinned": False})
        self.store.cleanup(self.transaction)
        self.assertEqual(self.user.artifacts(uid), [])

    def test_input_artifact_integrity(self):
        _, oid, _ = self.produce_trace()
        self.store.client.put_object(**self.store.params(oid), Body=b"wrong")
        uid = self.user.run("echo should-never-run", input_artifact=oid)
        result = self.run_worker(uid, expected="failed")
        self.assertIn("checksum mismatch", result["log"])
        self.assertNotIn("should-never-run", result["log"])
        self.assertEqual(result["failure"]["phase"], "infrastructure")
        self.assertEqual(result["failure"]["code"], "artifact_input_failed")

    def test_attempt_archives(self):
        job = self.user.submit(
            'echo "run $ORCHARD_ATTEMPT"; echo "$ORCHARD_ATTEMPT" > "$ORCHARD_OUTPUT/marker"; test "$ORCHARD_ATTEMPT" = 2',
            retries=1,
            backoff=1,
        )
        self.run_worker(job.id)
        for number in (1, 2):
            items = job.artifacts(attempt=number)
            self.assertEqual(len(items), 2)
            for item in items:
                self.assertEqual(item["attempt"], number)
                target = self.dir / item["name"]
                job.download_file(item["id"], target)
                if item["kind"] == "log":
                    archive = [
                        json.loads(line) for line in target.read_text().splitlines()
                    ]
                    indexed = list(job.logs(attempt=number))
                    self.assertEqual(
                        archive,
                        [{"time": r["time"], "text": r["text"]} for r in indexed],
                    )
                    self.assertEqual(archive[0]["text"], f"run {number}\n")
                else:
                    self.assertEqual(target.read_text(), f"{number}\n")

        def cli(*args):
            result = subprocess.run(
                [sys.executable, "orchard_agent.py", "--json", *args],
                check=False,
                env={
                    "ORCHARD_KEY": self.user.key,
                    "ORCHARD_URL": self.url,
                    "PATH": os.environ["PATH"],
                },
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return json.loads(result.stdout)

        entries = cli("files", job.id, "--attempt", "1")["files"]
        self.assertTrue(all("url" not in f for f in entries))
        oid = next(f["id"] for f in entries if f["kind"] == "artifact")
        log = next(f["id"] for f in entries if f["kind"] == "log")
        self.rejected(422, self.user.run, "true", input_artifact=log)
        uid = cli("submit", "--input-artifact", oid, 'cat "$ORCHARD_INPUT_ARTIFACT"')[
            "id"
        ]
        for _ in range(150):
            detail = self.user.status(uid)
            if detail["ended"]:
                break
            time.sleep(0.1)
        self.assertEqual(detail["state"], "succeeded", detail["log"])
        self.assertEqual(detail["artifact_info"]["attempt"], 1)
        self.assertEqual(detail["log"].strip(), "1")

    def test_multipart_roundtrip(self):
        folder = self.dir / "source"
        folder.mkdir()
        original = os.urandom(PART + 523)
        (folder / "input.bin").write_bytes(original)
        # A broken socket on the second PUT must only retry that part.
        put = transfers.request
        sent = []

        def interrupt(client, url, body, headers):
            sent.append(
                (parse_qs(urlsplit(url).query)["partNumber"][0], headers["Content-MD5"])
            )
            if len(sent) == 2:
                raise BrokenPipeError()
            return put(client, url, body, headers)

        with patch.object(transfers, "request", side_effect=interrupt):
            uid = self.user.run(
                'mkdir "$ORCHARD_OUTPUT/nested"; cp input.bin "$ORCHARD_OUTPUT/nested/output.bin"; touch "$ORCHARD_OUTPUT/empty"; echo done',
                project=folder,
                keep_project=True,
            )
        self.assertEqual([part for part, _ in sent], ["1", "2", "2"])
        self.assertEqual(sent[1], sent[2])
        job = self.run_worker(uid)
        self.assertEqual(self.user.call(f"/jobs/{uid}/wait"), job)
        self.assertTrue(job["output"])
        self.assertFalse(job["inline"])
        self.assertEqual(len(job["files"]), 3)
        file = next(f for f in job["files"] if f["name"] == "nested/output.bin")
        self.assertEqual(file["sha256"], hashlib.sha256(original).hexdigest())
        path = f"/jobs/{uid}/files/{file['id']}"
        viewer = self.issue("viewer")
        link = viewer.call(path)
        self.assertIn("X-Amz-Signature", parse_qs(urlsplit(link["url"]).query))
        self.assertNotIn("test-secret", json.dumps(link))
        self.rejected(403, self.worker.call, path)
        self.rejected(403, viewer.call, path + "/pin", {"pinned": True})
        viewer.download_file(uid, file["id"], self.dir / "result")
        self.assertEqual((self.dir / "result").read_bytes(), original)
        self.assertTrue(all("url" not in f for f in job["files"]))
        manifest = viewer.job(uid).artifacts(signed=True)
        self.assertEqual(len(manifest), 3)
        self.assertEqual({f["kind"] for f in manifest}, {"artifact", "log"})
        for entry in manifest:
            self.assertEqual(
                parse_qs(urlsplit(entry["url"]).query)["X-Amz-Expires"], ["900"]
            )
        self.rejected(403, self.worker.call, f"/jobs/{uid}/files?signed=true")
        with patch.object(self.user, "call", wraps=self.user.call) as api:
            self.user.download(uid, self.dir / "result.zip")
        self.assertEqual(len(api.call_args_list), 2)
        self.assertIn("signed=true", api.call_args_list[1].args[0])
        with zipfile.ZipFile(self.dir / "result.zip") as z:
            self.assertEqual(z.read("nested/output.bin"), original)
            self.assertEqual(z.read("empty"), b"")
        self.admin.call(path + "/pin", {"pinned": True})
        pinned = viewer.call("/artifacts?pinned=true&q=output.bin")
        self.assertEqual([f["id"] for f in pinned["files"]], [file["id"]])
        with self.transaction() as (c, now):
            row = c.execute(
                "SELECT result,bundle FROM jobs WHERE id=?", (uid,)
            ).fetchone()
            self.assertEqual(tuple(row), (None, ""))
            c.execute("UPDATE jobs SET ended=? WHERE id=?", (now - 31 * DAY, uid))
        self.store.cleanup(self.transaction)
        self.assertEqual([f["id"] for f in viewer.status(uid)["files"]], [file["id"]])
        self.admin.call(path + "/pin", {"pinned": False})
        self.store.cleanup(self.transaction)
        self.rejected(404, viewer.call, path)
        copy = self.user.retry(uid)
        self.assertEqual(self.user.status(copy)["source"], job["source"])

    def test_setup_and_budget(self):
        from configure_r2 import verify

        verify(self.store)
        self.assertEqual(
            self.store.client.list_objects_v2(Bucket=self.store.bucket)["KeyCount"], 0
        )
        with self.transaction() as (c, now):
            c.execute(
                """INSERT INTO objects (id,owner,kind,name,size,created,state)
              VALUES ('hold','admin','source','project.zip',?,?,'pending')""",
                (self.store.budget, now),
            )
        self.rejected(
            413,
            self.user.call,
            "/sources",
            {"size": 1, "name": "project.zip", "kind": "source"},
        )
        with self.transaction() as (c, now):
            c.execute("UPDATE objects SET created=? WHERE id='hold'", (now - 2 * DAY,))
        self.store.cleanup(self.transaction)
        self.assertEqual(self.user.call("/storage")["used"], 0)

    def test_permissions_and_quotas(self):
        uid = self.user.run("date")
        policy = {"cpu": 1, "ram": 2, "active": {}, "host": "test"}
        self.assertIsNone(self.worker.call("/poll", policy)["job"])
        policy["r2"] = True
        job = self.worker.call("/poll", policy)["job"]
        route = f"/jobs/{uid}/uploads"
        body = {"kind": "artifact", "name": "file", "size": 5, "lease": job["lease"]}
        self.rejected(403, self.user.call, route, body)
        self.rejected(409, self.issue("worker").call, route, body)
        self.rejected(409, self.worker.call, route, dict(body, lease="wrong"))
        self.rejected(422, self.worker.call, route, dict(body, name="../escape"))
        self.rejected(413, self.worker.call, route, dict(body, size=101 * 10**9))
        upload = self.worker.call(route, body)
        op = "/uploads/" + upload["id"] + "/part"
        args = {"lease": job["lease"], "number": 1}
        self.rejected(404, self.user.call, op, args)
        signed = self.worker.call(op, args)
        self.assertIn(
            "content-length",
            parse_qs(urlsplit(signed["url"]).query)["X-Amz-SignedHeaders"][0],
        )
        self.user.cancel(uid)
        self.rejected(409, self.worker.call, op, args)
        self.worker.call(
            "/finish/" + uid, {"lease": job["lease"], "code": 1, "log": ""}
        )
        self.store.cleanup(self.transaction)
        self.assertEqual(self.user.call("/storage")["used"], 0)

    def test_parallel_source_without_extra_retention(self):
        from concurrent.futures import ThreadPoolExecutor

        path = self.dir / "shared.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("input", "same bytes")
        agent = self.issue("agent")
        oid = transfers.upload(agent, path, path.name, "source")
        with ThreadPoolExecutor(2) as pool:
            jobs = list(
                pool.map(
                    lambda name: agent.run(
                        "cat input", name=name, cpu=2, ram=3, source=oid
                    ),
                    ["first", "second"],
                )
            )
        self.assertEqual(len(set(jobs)), 2)
        self.assertEqual(agent.call("/storage")["used"], path.stat().st_size)
        self.assertEqual([agent.status(uid)["source"] for uid in jobs], [oid, oid])

        def conflict(client, source):
            with self.assertRaises(OrchardError) as caught:
                client.run("true", source=source)
            with caught.exception as exc:
                self.assertEqual(exc.code, 409)
                self.assertEqual(exc.kind, "source_unavailable")
                self.assertEqual(exc.problem["field"], "body.source")
                self.assertEqual(exc.problem["phase"], "preparation")
                self.assertIn("GET /sources", exc.hint)
                self.assertIn("reuse_hours", exc.hint)
                return exc.problem

        rejected = conflict(self.issue("agent"), oid)
        self.assertEqual(conflict(agent, "0" * 32), rejected)
        agent.cancel(jobs[0])
        self.assertEqual(agent.sources()["sources"][0]["id"], oid)
        agent.cancel(jobs[1])
        self.assertEqual(conflict(agent, oid), rejected)
        self.assertEqual(agent.jobs()["total"], 2)

    def test_validated_source_when_archive_validators_are_busy(self):
        path = self.dir / "verified.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("data", "constant")
        oid = self.admin.upload_source(path)
        # Import the coordinator in isolation on a copy of the fixture database.
        db = self.dir / "busy.db"
        with self.transaction() as (c, _), closing(sqlite3.connect(db)) as copy:
            c.backup(copy)
        subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, test_r2; test_r2.check_busy_validators(sys.argv[1])",
                oid,
            ],
            env=isolated_env(
                **self.storage_env, ORCHARD_ADMIN=self.admin.key, ORCHARD_DB=str(db)
            ),
            timeout=15,
            check=True,
        )

    def test_source_access_and_expiration(self):
        import transfers

        folder = self.dir / "p"
        folder.mkdir()
        path = folder / "sample"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("file", "1234")
        oid = transfers.upload(self.user, path, "project.zip", "source")
        body = {"cpu": 1, "ram": 2, "command": "true", "source": oid}
        self.rejected(409, self.issue("submit").call, "/jobs", body)
        self.rejected(
            422, self.user.call, "/jobs", dict(body, required=["missing.txt"])
        )
        uid = self.user.call("/jobs", dict(body, required=["file"]))["id"]
        self.assertNotIn("paths", self.user.status(uid)["project"])
        with self.transaction() as (c, _):
            self.assertIsNotNone(
                c.execute(
                    "SELECT validation FROM objects WHERE id=?", (oid,)
                ).fetchone()[0]
            )
        second = self.user.run("true", source=oid)
        self.user.cancel(uid)
        self.rejected(409, self.user.retry, uid)
        self.store.cleanup(self.transaction)
        self.assertEqual(self.user.sources()["sources"][0]["id"], oid)
        self.user.cancel(second)
        self.rejected(409, self.user.call, "/jobs", body)
        self.store.cleanup(self.transaction)
        self.assertEqual(self.user.call("/storage")["used"], 0)
        self.assertEqual(
            self.store.client.list_objects_v2(Bucket=self.store.bucket)["KeyCount"], 0
        )

    def test_reusable_source(self):
        from concurrent.futures import ThreadPoolExecutor

        path = self.dir / "project.zip"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("data", "constant")
        oid = self.user.upload_source(path, reuse_hours=2)
        entry = self.user.sources()["sources"][0]
        self.assertEqual(entry["id"], oid)
        self.assertNotIn("paths", entry)
        self.assertNotIn("url", entry)
        self.assertAlmostEqual(entry["reuse_until"], time.time() + 7200, delta=10)
        self.assertEqual(self.user.sources(1)["sources"], [])
        other = self.issue("agent")
        self.assertEqual(other.sources()["sources"], [])
        self.rejected(409, other.run, "true", source=oid)
        self.rejected(403, self.issue("viewer").sources)
        self.rejected(422, self.user.upload_source, path, reuse_hours=169)
        self.rejected(422, self.user.run, "true", source=oid, required=["missing"])
        with self.assertRaises(ValueError):
            self.user.run("true", source=oid, project=path)
        with ThreadPoolExecutor(3) as pool:
            jobs = list(
                pool.map(
                    lambda size: self.user.run("cat data", source=oid, ram=size),
                    [2, 3, 4],
                )
            )
        self.assertEqual(len(set(jobs)), 3)
        for uid in jobs:
            self.user.cancel(uid)
        self.store.cleanup(self.transaction)
        self.assertEqual(self.user.call("/storage")["used"], path.stat().st_size)
        uid = self.user.run("cat data", source=oid, required=["data"])
        self.assertEqual(self.run_worker(uid)["log"].strip(), "constant")
        self.store.cleanup(self.transaction)
        after = self.user.run("true", source=oid, ram=8)
        with self.transaction() as (c, _):
            c.execute("UPDATE objects SET reuse_until=1 WHERE id=?", (oid,))
        self.store.cleanup(self.transaction)
        self.assertEqual(self.user.sources()["sources"][0]["id"], oid)
        self.user.cancel(after)
        self.assertEqual(self.user.sources()["sources"], [])
        self.rejected(409, self.user.run, "true", source=oid)
        self.store.cleanup(self.transaction)
        with self.transaction() as (c, _):
            self.assertIsNone(
                c.execute("SELECT 1 FROM objects WHERE id=?", (oid,)).fetchone()
            )

    def test_reusable_source_cli(self):
        source = self.dir / "project"
        source.mkdir()
        (source / "sample.txt").write_text("abc")
        agent = self.issue("agent")
        bundle = self.dir / "orchard-agent.pyz"
        bundle.write_bytes(agent.call("/orchard-agent.pyz", raw=True))

        def cli(*args):
            result = subprocess.run(
                [sys.executable, str(bundle), "--json", *args],
                env={
                    "ORCHARD_KEY": agent.key,
                    "ORCHARD_URL": self.url,
                    "PATH": os.environ["PATH"],
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return json.loads(result.stdout)

        info = cli("upload-source", "--project", str(source))
        oid = info["id"]
        self.assertFalse(info["reused"])
        duplicate = cli("upload-source", "--project", str(source))
        self.assertTrue(duplicate["reused"])
        self.assertEqual(duplicate["id"], oid)
        self.assertEqual(cli("sources")["sources"][0]["id"], oid)
        uid = cli(
            "submit", "--source", oid, "--require", "sample.txt", "cat sample.txt"
        )["id"]
        self.assertEqual(cli("resize", uid, "--ram", "3")["ram"], 3)
        agent.cancel(uid)
        self.assertNotEqual(uid, cli("submit", "--source", oid, "true")["id"])

        archive = self.dir / "large.zip"
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("data.bin", bytes(PART + 1))
        result = cli("submit", "--bundle-file", str(archive), "true")
        self.assertGreater(result["project"]["archive_bytes"], PART)
        self.assertIn("default 3600", result["timeout_warning"])
        staged = agent.status(result["id"])["source"]
        short = agent.call(
            "/jobs",
            {"source": staged, "timeout": 300, "command": "true", "cpu": 1, "ram": 2},
        )
        self.assertIn("300 seconds", short["timeout_warning"])
        self.assertEqual(
            agent.status(short["id"])["timeout_warning"], short["timeout_warning"]
        )
        self.assertIsNone(agent.resize(short["id"], timeout=14400)["timeout_warning"])
        self.assertEqual(agent.status(short["id"])["source"], staged)
        with self.transaction() as (c, _):
            row = c.execute(
                "SELECT bundle, spec FROM jobs WHERE id=?", (result["id"],)
            ).fetchone()
            self.assertEqual(row["bundle"], "")
            self.assertTrue(json.loads(row["spec"])["source"])

    def test_validation_and_shared_failed_source(self):
        import transfers

        path = self.dir / "p.zip"
        path.write_bytes(b"invalid")
        with self.assertRaises(OrchardError) as err:
            transfers.upload(self.user, path, "p.zip", "source")
        # transfers.retry closes the response before propagating its parsed fields.
        problem = err.exception
        self.assertEqual(problem.code, 400)
        self.assertTrue(problem.url.endswith("/complete"))
        self.assertEqual(problem.kind, "invalid_archive")
        self.assertIn("tar.gz", problem.hint)
        with self.transaction() as (c, _):
            self.assertFalse(
                c.execute("SELECT 1 FROM objects WHERE state='ready'").fetchone()
            )
        self.assertEqual(self.user.jobs()["total"], 0)
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("file", "data")
        uid = self.user.run("false", project=path)
        job = self.worker.call(
            "/poll", {"host": "mac", "active": {}, "r2": True, "cpu": 2, "ram": 4}
        )["job"]
        self.worker.call(
            "/finish/" + uid,
            {"lease": job["lease"], "log": "", "code": 1, "command_failed": True},
        )
        child = self.user.retry(uid)
        corrected = self.user.run("cat file", source=job["source"])
        self.user.cancel(corrected)
        with self.transaction() as (c, _):
            c.execute("UPDATE jobs SET inputs_until=1 WHERE id=?", (uid,))
        self.assertFalse(self.user.status(uid)["replayable"])
        self.store.cleanup(self.transaction)
        self.assertEqual(
            self.store.client.head_object(**self.store.params(job["source"]))[
                "ContentLength"
            ],
            path.stat().st_size,
        )
        self.user.cancel(child)
        self.store.cleanup(self.transaction)
        self.assertEqual(self.user.call("/storage")["used"], 0)
