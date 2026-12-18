"""Run with the actual packaged executable as argv[1]."""

import json
import os
import secrets
import select
import socket
import ssl
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from urllib.error import HTTPError

ENGINE = (
    Path(sys.argv.pop(1))
    if __name__ == "__main__"
    else Path("build/coordinator/bin/orchard-server")
).resolve()


def port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@unittest.skipUnless(ENGINE.is_file(), "Build the coordinator helper first")
class Engine(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.config = {
            "action": "start",
            "port": port(),
            "admin": secrets.token_hex(32),
            "database": str(self.path / "data folder" / "orchard.db"),
            "access": "local",
            "r2": {},
        }

    def start(self, **changes):
        proc = subprocess.Popen(
            [str(ENGINE)],
            cwd=self.path,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": str(self.path),
                "ORCHARD_CHECK_UPDATES": "0",
                "TMPDIR": str(self.path),
            },
        )

        def cleanup():
            proc.stdin.close()
            try:
                proc.wait(12)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise
            finally:
                proc.stdout.close()

        self.addCleanup(cleanup)
        print(json.dumps(dict(self.config, **changes)), file=proc.stdin, flush=True)
        self.assertTrue(
            select.select([proc.stdout], [], [], 30)[0], "Server did not respond"
        )
        line = proc.stdout.readline()
        self.assertTrue(line, "Unexpected coordinator exit")
        self.assertNotIn(self.config["admin"], line)
        return proc, json.loads(line)

    def stop(self, proc):
        proc.stdin.close()
        self.assertEqual(proc.wait(12), 0)

    @unittest.skipUnless(
        ENGINE.parents[2].name == "Orchard Coordinator.app",
        "Requires installed bundle layout",
    )
    def test_managed_updates_capability(self):
        proc, msg = self.start(managedUpdates=True)
        self.assertEqual(msg["kind"], "ready", msg)
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.config['port']}/fleet",
            headers={"Authorization": "Bearer " + self.config["admin"]},
        )
        with urllib.request.urlopen(req, timeout=3) as res:
            self.assertEqual(json.load(res)["coordinator_update"], {"state": "idle"})
        self.stop(proc)

    def test_local_result_policy(self):
        proc, msg = self.start(localBudgetMiB="64", localDays="14")
        self.assertEqual(msg["kind"], "ready", msg)
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.config['port']}/storage",
            headers={"Authorization": "Bearer " + self.config["admin"]},
        )
        with urllib.request.urlopen(request, timeout=3) as res:
            storage = json.load(res)
        self.assertEqual(storage["local_result_budget_bytes"], 64 * 1024**2)
        self.assertEqual(storage["local_result_days"], 14)
        self.stop(proc)

    def test_lifecycle(self):
        proc, msg = self.start()
        self.assertEqual(msg["kind"], "ready", msg)
        url = f"http://127.0.0.1:{self.config['port']}"
        for name in [
            "/",
            "/ui.js",
            "/style.css",
            "/landscape.svg",
            "/icon.svg",
            "/docs",
            "/docs.js",
            "/docs.css",
            "/docs/guides",
            "/orchard-agent.pyz",
            "/orchard-linux.tar.gz",
            "/openapi.json",
        ]:
            with urllib.request.urlopen(url + name, timeout=3) as res:
                self.assertGreater(len(res.read()), 100)
        with self.assertRaises(HTTPError) as e:
            urllib.request.urlopen(url + "/fleet", timeout=3)
        self.assertEqual(e.exception.code, 401)
        e.exception.close()

        def request(path, data=None):
            req = urllib.request.Request(
                url + path,
                headers={
                    "Authorization": "Bearer " + self.config["admin"],
                    "Content-Type": "application/json",
                },
                data=data,
            )
            with urllib.request.urlopen(req, timeout=3) as res:
                return json.load(res)

        with urllib.request.urlopen(url + "/docs/guides", timeout=3) as response:
            text = response.read().decode()
            self.assertNotIn(self.config["admin"], text)
            guides = json.loads(text)
            for name, phrase in {
                "OPERATIONS": "Submit from a laptop",
                "COORDINATOR": "First launch",
                "ACCESS": "Choose a key",
                "QUICKSTART": "Run your first job",
                "JOBS": "Async Python",
                "R2": "AllowedOrigins",
                "HTTP": "REST API",
                "AGENT": "Agent CLI",
            }.items():
                self.assertIn(phrase, guides[name])
        uid = request("/jobs", b'{"command":"true","cpu":1,"ram":1}')["id"]
        _, msg = self.start(port=port())
        self.assertIn("already using", msg["message"])
        _, msg = self.start(database=str(self.path / "different.db"))
        self.assertIn("Port in use", msg["message"])
        self.stop(proc)
        with socket.socket() as probe:
            self.assertNotEqual(probe.connect_ex(("127.0.0.1", self.config["port"])), 0)
        proc, msg = self.start()
        self.assertEqual(msg["kind"], "ready", msg)
        self.assertEqual(request("/fleet")["jobs"][0]["id"], uid)
        self.stop(proc)

    def test_reject_other_file(self):
        path = self.path / "other.db"
        path.write_bytes(b"existing data")
        _, message = self.start(database=str(path))
        self.assertIn("not an Orchard database", message["message"])
        self.assertEqual(path.read_bytes(), b"existing data")

    def test_worker(self):
        self.check_worker(False)

    @unittest.skipUnless(
        sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").exists(),
        "requires macOS sandbox-exec",
    )
    def test_restricted_worker(self):
        self.check_worker(True)

    def check_worker(self, restricted):
        proc, msg = self.start()
        self.assertEqual(msg["kind"], "ready", msg)
        url = f"http://127.0.0.1:{self.config['port']}"

        def call(path, body=None):
            req = urllib.request.Request(
                url + path,
                headers={
                    "Authorization": "Bearer " + self.config["admin"],
                    "Content-Type": "application/json",
                },
                data=json.dumps(body).encode() if body else None,
            )
            with urllib.request.urlopen(req, timeout=15) as response:
                return json.load(response)

        worker = call("/keys", {"role": "worker", "name": "Coordinator check"})
        command = "echo coordinator-check"
        if restricted:
            command = 'test "$ORCHARD_RESTRICTED" = 1 && test -d "$HOME" && echo coordinator-check'
        uid = call(
            "/jobs", {"cpu": 1, "ram": 1, "restricted": restricted, "command": command}
        )["id"]
        script = Path(
            os.environ.get(
                "ORCHARD_TEST_WORKER", Path(__file__).resolve().parents[1] / "worker.py"
            )
        ).resolve()
        with subprocess.Popen(
            [os.environ.get("ORCHARD_TEST_PYTHON", sys.executable), "-B", str(script)],
            cwd=self.path,
            stdin=subprocess.PIPE,
            text=True,
        ) as runner:
            print(
                json.dumps(
                    {
                        "key": worker["key"],
                        "url": url,
                        "cpu": 1,
                        "ram": 1,
                        "gpu": False,
                        "host": "check",
                        "restricted": restricted,
                    }
                ),
                file=runner.stdin,
                flush=True,
            )
            try:
                job = call(f"/jobs/{uid}/wait?timeout=10")
                self.assertEqual(job, call("/jobs/" + uid))
                self.assertEqual(job["state"], "succeeded")
                self.assertEqual(job["restricted"], restricted)
                self.assertEqual(job["log"].strip(), "coordinator-check")
                self.assertEqual(
                    call("/jobs/" + uid + "/logs")["records"][0]["text"].strip(),
                    "coordinator-check",
                )
            finally:
                runner.stdin.close()
                runner.wait(10)
        self.stop(proc)

    def test_restart_with_active_worker(self):
        """Preserve an overdue attempt and an admin pause across a coordinator restart."""
        import sqlite3
        import time

        proc, msg = self.start()
        self.assertEqual(msg["kind"], "ready", msg)
        url = f"http://127.0.0.1:{self.config['port']}"

        def call(path, body=None):
            req = urllib.request.Request(
                url + path,
                headers={
                    "Authorization": "Bearer " + self.config["admin"],
                    "Content-Type": "application/json",
                },
                data=json.dumps(body).encode() if body else None,
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.load(resp)

        key = call("/keys", {"role": "worker", "name": "handoff"})
        marker = self.path / "running"
        release = self.path / "continue"
        job = call(
            "/jobs",
            {
                "cpu": 1,
                "ram": 1,
                "timeout": 45,
                "command": f'echo $$ >> "{marker}"; while [ ! -f "{release}" ]; do sleep 0.2; done; echo $$',
            },
        )["id"]
        script = Path(__file__).resolve().parents[1] / "worker.py"
        with subprocess.Popen(
            [sys.executable, "-B", str(script)],
            cwd=self.path,
            stdin=subprocess.PIPE,
            text=True,
        ) as runner:
            try:
                print(
                    json.dumps(
                        {
                            "key": key["key"],
                            "url": url,
                            "cpu": 1,
                            "ram": 1,
                            "gpu": False,
                            "host": "handoff",
                        }
                    ),
                    file=runner.stdin,
                    flush=True,
                )
                for _ in range(100):
                    if marker.exists() and marker.stat().st_size:
                        break
                    time.sleep(0.1)
                pid = marker.read_text().strip()
                self.assertTrue(pid.isdigit())
                self.assertTrue(call("/jobs/" + job)["hold_lease"])
                call(f"/workers/{key['id']}/dispatch", {"paused": True})
                print("drain", file=runner.stdin, flush=True)
                start = time.monotonic()
                self.stop(proc)
                with sqlite3.connect(self.config["database"]) as db:
                    db.execute("UPDATE jobs SET expires=0 WHERE id=?", (job,))
                db.close()
                time.sleep(3)
                proc, msg = self.start()
                self.assertEqual(msg["kind"], "ready", msg)
                print(
                    f"Coordinator interruption {time.monotonic() - start:.1f}s",
                    flush=True,
                )
                self.assertEqual(call("/jobs/" + job)["state"], "running")
                node = next(k for k in call("/fleet")["keys"] if k["id"] == key["id"])
                self.assertTrue(node["dispatch_paused"])
                next_id = call("/jobs", {"command": "true", "cpu": 1, "ram": 1})["id"]
                release.touch()
                result = call(f"/jobs/{job}/wait?timeout=15")
                self.assertEqual(result["state"], "succeeded")
                self.assertEqual(result["log"].strip(), pid)
                self.assertEqual(marker.read_text().splitlines(), [pid])
                self.assertEqual(runner.wait(timeout=12), 0)
                self.assertEqual(call("/jobs/" + next_id)["state"], "queued")
            finally:
                release.touch()
                runner.stdin.close()
                runner.wait(10)
        self.stop(proc)

    def test_tls(self):
        cert = str(self.path / "cert.pem")
        key = str(self.path / "key.pem")
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                key,
                "-out",
                cert,
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=DNS:localhost",
            ],
            check=True,
            stderr=subprocess.DEVNULL,
        )
        proc, msg = self.start(access="https", certificate=cert, privateKey=key)
        self.assertEqual(msg["kind"], "ready", msg)
        context = ssl.create_default_context(cafile=cert)
        with urllib.request.urlopen(
            f"https://localhost:{self.config['port']}/", context=context, timeout=3
        ) as response:
            self.assertIn(b"Orchard", response.read())
        self.stop(proc)

    def test_storage(self):
        import logging

        import boto3
        from moto.server import ThreadedMotoServer

        logging.getLogger("werkzeug").setLevel(logging.ERROR)
        srv = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
        srv.start()
        self.addCleanup(srv.stop)
        host, p = srv.get_host_and_port()
        cfg = {
            "ENDPOINT": f"http://{host}:{p}",
            "REGION": "us-east-1",
            "BUCKET": "coordinator-smoke",
            "ACCESS_KEY_ID": "test",
            "SECRET_ACCESS_KEY": "local-only",
        }
        client = boto3.client(
            "s3",
            endpoint_url=cfg["ENDPOINT"],
            region_name="us-east-1",
            aws_access_key_id="test",
            aws_secret_access_key="local-only",
        )
        client.create_bucket(Bucket=cfg["BUCKET"])
        proc, msg = self.start(action="test", r2=cfg)
        self.assertEqual(msg["kind"], "verified", msg)
        self.stop(proc)
        self.assertFalse(Path(self.config["database"]).exists())
        proc, msg = self.start(r2=cfg)
        self.assertEqual(msg["kind"], "ready", msg)
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.config['port']}/storage",
            headers={"Authorization": "Bearer " + self.config["admin"]},
        )
        with urllib.request.urlopen(req, timeout=3) as res:
            self.assertEqual(json.load(res)["backend"], "r2")
        self.stop(proc)


if __name__ == "__main__":
    unittest.main()
