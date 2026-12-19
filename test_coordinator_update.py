"""Exercise the update handoff with a disposable Mac app and an isolated API."""

import importlib.util
import json
import logging
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import releases
import upgrade
from coordinator import updater
from orchard import Client
from test_orchard import Coordinator, test_env
from test_upgrade import Response


class Manual(Coordinator):
    def test_unsupported_and_authorization(self):
        path = "/coordinator/update"
        target = {"version": "8.0.0"}
        self.assertIsNone(self.admin.fleet()["coordinator_update"])
        for client in [self.user, self.worker]:
            self.rejected(403, client.call, path, target)
            self.rejected(403, client.call, path, method="DELETE")
        self.rejected(
            422, self.admin.call, path, dict(target, url="https://example.com")
        )
        self.rejected(409, self.admin.call, path, target)
        self.rejected(409, self.admin.call, path, method="DELETE")


def simulated_engine():
    """Only the release provider, bundle verification and macOS launch are simulated."""
    from coordinator import engine

    app = Path(os.environ["TEST_APP"])
    updater.installed_app = lambda db: app
    release = {"version": "8.0.0", "coordinator_digest": "a" * 64, "digest": "b" * 64}
    releases.latest = release
    releases.check = lambda: release

    def download(component, target, directory, pin, quiet):
        if (component, target, pin, quiet) != ("coordinator", "8.0.0", "a" * 64, True):
            raise ValueError("Wrong download")
        return directory / "download.zip"

    def stage(component, target, archive, current):
        new = archive.parent / app.name
        new.mkdir()
        (new / "version").write_text(target)
        return new

    def launch(args, **options):
        if args != ["/usr/bin/open", "-n", app, "--args", "--after-update"]:
            raise ValueError("Wrong launch")
        if set(options["env"]) != {"HOME", "PATH"}:
            raise ValueError("Unexpected environment")
        (app / "launched").touch()

    upgrade.download = download
    upgrade.stage_mac = stage
    upgrade.verify_mac = lambda *args: None
    with patch("subprocess.run", side_effect=launch):
        engine.main()


class Managed(Coordinator):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.current = self.dir / "Orchard Coordinator.app"
        self.current.mkdir()
        self.db = self.dir / "orchard.db"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        self.admin = Client(self.url, secrets.token_hex(32))
        self.launch()
        self.worker = self.issue("worker")
        self.user = self.issue("submit")

    def launch(self, r2=None):
        port = int(self.url.rsplit(":", 1)[1])
        self.process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import test_coordinator_update as t; t.simulated_engine()",
            ],
            env=test_env(TEST_APP=str(self.current)),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(self.process.stdout.close)
        self.addCleanup(self.process.wait, 15)
        self.addCleanup(self.process.stdin.close)
        config = {
            "action": "start",
            "port": port,
            "admin": self.admin.key,
            "database": str(self.db),
            "access": "local",
            "r2": r2 or {},
            "managedUpdates": True,
        }
        print(json.dumps(config), file=self.process.stdin, flush=True)
        self.assertEqual(json.loads(self.process.stdout.readline())["kind"], "ready")

    def wait_for(self, state):
        for _ in range(100):
            fleet = self.admin.fleet()
            if fleet["coordinator_update"]["state"] == state:
                return fleet
            time.sleep(0.02)
        self.fail(fleet["coordinator_update"])

    def test_expired_stop_releases_update(self):
        uid = self.user.run("true")
        self.worker.call(
            "/poll",
            {"cpu": 2, "ram": 4, "host": "test", "active": {}, "hold_lease": True},
        )
        self.user.cancel(uid)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE jobs SET deadline=0 WHERE id=?", (uid,))
            db.execute(
                "INSERT INTO objects(id,owner,job,kind,name,size,created,state) VALUES('old','worker',?,'log','test',1,0,'pending')",
                (uid,),
            )
        self.admin.call("/coordinator/update", {"version": "8.0.0"})
        self.assertEqual(self.process.wait(12), 0)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(
                db.execute("SELECT state FROM jobs WHERE id=?", (uid,)).fetchone()[0],
                "cancelled",
            )
            self.assertEqual(
                db.execute("SELECT state FROM objects WHERE id='old'").fetchone()[0],
                "deleting",
            )

    def test_manual_check_never_installs(self):
        for client in (
            self.worker,
            self.user,
            self.issue("viewer"),
            self.issue("agent"),
        ):
            self.rejected(403, client.call, "/releases/check", {})
        result = self.admin.call("/releases/check", {})
        self.assertEqual(result["version"], "8.0.0")
        fleet = self.admin.fleet(compact=True)
        self.assertEqual(fleet["release"], result)
        self.assertFalse(fleet["draining"])
        self.assertEqual(fleet["coordinator_update"]["state"], "idle")

    def test_live_cutover(self):
        import threading
        import zipfile

        import worker

        # The command cannot finish until the original coordinator is gone.
        marker = self.dir / "started"
        release = self.dir / "finish"
        uid = self.user.run(
            f'echo $$ >> "{marker}"; while [ ! -f "{release}" ]; do sleep 0.1; done; '
            'echo $$ > "$ORCHARD_OUTPUT/pid"'
        )
        stop = threading.Event()
        offline_delivery = threading.Event()
        call = self.worker.call

        def deliver(path, *args, **kwargs):
            if path == "/finish/" + uid and self.process.poll() is not None:
                offline_delivery.set()
            return call(path, *args, **kwargs)

        self.worker.call = deliver
        thread = threading.Thread(
            target=worker.serve,
            args=(
                {
                    "cpu": 1,
                    "ram": 4,
                    "gpu": False,
                    "host": "test",
                    "path": "/usr/bin:/bin",
                },
                self.worker,
                stop,
                threading.Event(),
                0.1,
            ),
        )
        thread.start()
        try:
            for _ in range(100):
                if marker.exists() and marker.stat().st_size:
                    break
                time.sleep(0.05)
            pid = marker.read_text()
            self.assertTrue(self.user.status(uid)["hold_lease"])
            queued = self.user.run("true")
            waiting = self.user.wait_updates(queued)
            self.assertEqual(next(waiting)["state"], "queued")
            updates = self.user.wait_updates(uid)
            self.assertEqual(next(updates)["state"], "running")
            self.admin.call("/coordinator/update", {"version": "8.0.0"})
            self.assertEqual(self.process.wait(10), 0)
            (backup,) = self.dir.glob("orchard.db.before-*")
            with closing(sqlite3.connect(backup)) as db:
                self.assertEqual(
                    db.execute(
                        "SELECT state,attempt,hold_lease,result_backend FROM jobs WHERE id=?",
                        (uid,),
                    ).fetchone(),
                    ("running", 1, 1, "local"),
                )
            release.touch()
            self.assertTrue(offline_delivery.wait(5))
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("UPDATE jobs SET expires=0 WHERE id=?", (uid,))
            self.launch()
            final = self.user.call(f"/jobs/{uid}/wait?timeout=12")
            self.assertEqual((final["state"], final["attempt"]), ("succeeded", 1))
            self.assertEqual(list(updates)[-1]["state"], "succeeded")
            after_cutover = list(waiting)
            self.assertTrue(
                any("Reconnecting" in (j.get("waiting") or "") for j in after_cutover)
            )
            self.assertEqual(after_cutover[-1]["state"], "succeeded")
            destination = self.dir / "output.zip"
            self.user.download(uid, destination)
            with zipfile.ZipFile(destination) as archive:
                self.assertEqual(archive.read("pid").decode(), pid)
            self.assertEqual(marker.read_text(), pid)
            self.assertEqual(
                self.user.call(f"/jobs/{queued}/wait?timeout=6")["state"], "succeeded"
            )
        finally:
            stop.set()
            release.touch(exist_ok=True)
            thread.join(6)
            self.assertFalse(thread.is_alive())

    def test_bootstrap_from_026(self):
        import plistlib

        uid = self.user.run("true")
        poll = {"host": "test", "cpu": 2, "ram": 4, "active": {}, "hold_lease": True}
        job = self.worker.call("/poll", poll)["job"]
        self.admin.call("/maintenance", {"drain": True})
        self.assertEqual(upgrade.preflight(self.db)["protected"], 1)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE jobs SET result_backend=NULL WHERE id=?", (uid,))
        with self.assertRaisesRegex(ValueError, "1 incompatible"):
            upgrade.preflight(self.db)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE jobs SET result_backend='local' WHERE id=?", (uid,))

        def quit_app(*args, **kwargs):
            self.process.stdin.close()
            self.assertEqual(self.process.wait(12), 0)
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("ALTER TABLE jobs DROP COLUMN input_pending")

        (self.current / "Contents").mkdir()
        (self.current / "Contents/Info.plist").write_bytes(
            plistlib.dumps({"CFBundleShortVersionString": "0.6.26"})
        )
        new = self.dir / "staged"
        new.mkdir()
        backup = self.dir / "old"
        with (
            patch("upgrade.verify_mac"),
            patch("upgrade.wait_for_mac", side_effect=quit_app),
            patch("upgrade.launch_coordinator") as launch,
        ):
            upgrade.bootstrap_mac(self.current, new, backup, "0.6.27", self.db)
            launch.assert_called_once_with(self.current)
        self.assertTrue(backup.is_dir())
        (snapshot,) = self.dir.glob("orchard.db.before-0.6.27-*")
        self.assertEqual(upgrade.preflight(snapshot)["protected"], 1)
        self.launch()
        self.assertEqual(self.user.status(uid)["state"], "running")
        self.worker.call(
            "/finish/" + uid, {"lease": job["lease"], "code": 0, "log": "ok"}
        )
        self.assertEqual(self.user.status(uid)["state"], "succeeded")

    def test_downgrade_to_unsafe_between_bootstrap_checks(self):
        import plistlib

        uid = self.user.run("true")
        (self.current / "Contents").mkdir()
        (self.current / "Contents/Info.plist").write_bytes(
            plistlib.dumps({"CFBundleShortVersionString": "0.6.26"})
        )

        def last_assignment(*args, **kwargs):
            job = self.worker.call(
                "/poll", {"host": "test", "cpu": 2, "ram": 4, "active": {}}
            )["job"]
            self.assertEqual(job["id"], uid)
            self.process.stdin.close()
            self.assertEqual(self.process.wait(12), 0)

        with (
            patch("upgrade.wait_for_mac", side_effect=last_assignment),
            patch("upgrade.launch_coordinator") as launch,
            patch("upgrade.swap_coordinator") as swap,
            self.assertRaisesRegex(ValueError, "1 incompatible"),
        ):
            upgrade.bootstrap_mac(
                self.current, self.dir / "new", self.dir / "old", "0.6.27", self.db
            )
        swap.assert_not_called()
        launch.assert_called_once_with(self.current)

    def test_older_input_needs_observation(self):
        import zipfile

        project = self.dir / "input.zip"
        with zipfile.ZipFile(project, "w") as z:
            z.writestr("input", b"data")
        uid = self.user.run("true", project=project)
        poll = {
            "host": "test",
            "cpu": 2,
            "ram": 4,
            "active": {},
            "hold_lease": True,
            "deferred_bundles": True,
            "observations": True,
        }
        job = self.worker.call("/poll", poll)["job"]
        self.assertTrue(job["deferred_bundle"])
        with self.assertRaisesRegex(ValueError, "1 input"):
            upgrade.preflight(self.db)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(upgrade.handoff(db)["preparing"], 1)
        poll["active"][uid] = {
            "lease": job["lease"],
            "log": "ready",
            "metrics": {"elapsed": 1, "rss": 1, "cpu": 1, "processes": []},
        }
        self.worker.call("/poll", poll)
        self.assertEqual(upgrade.preflight(self.db)["protected"], 1)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(upgrade.handoff(db)["protected"], 1)

    def test_live_blockers(self):
        poll = {"host": "test", "cpu": 8, "ram": 12, "active": {}, "observations": True}
        ids = []
        for i in range(4):
            uid = self.user.run("true", cpu=1, ram=1)
            job = self.worker.call("/poll", dict(poll, hold_lease=i != 0))["job"]
            poll["active"][uid] = {"lease": job["lease"], "log": ""}
            ids.append(uid)
        self.user.cancel(ids[1], grace=10)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE jobs SET result_backend=NULL WHERE id=?", (ids[2],))
            db.execute("UPDATE jobs SET input_pending=1 WHERE id=?", (ids[3],))
            db.execute(
                "INSERT INTO objects(id,owner,kind,name,size,created,state) VALUES('source','admin','source','test',1,?,'pending')",
                (time.time(),),
            )
        path = "/coordinator/update"
        self.admin.call(path, {"version": "8.0.0"})
        update = self.wait_for("draining")["coordinator_update"]
        self.assertEqual(update["mode"], "live")
        self.assertEqual(
            update["handoff"],
            {
                "legacy": 2,
                "stopping": 1,
                "preparing": 1,
                "protected": 0,
                "uploads": 1,
                "resumable_uploads": 0,
                "transfers": 0,
            },
        )
        time.sleep(3.2)
        self.assertIsNone(self.process.poll())
        self.assertIn(ids[1], self.worker.call("/poll", poll)["terminate"])
        self.admin.call(path, method="DELETE")
        self.assertFalse(self.admin.fleet()["draining"])

    @unittest.skipUnless(importlib.util.find_spec("moto"), "Requires Moto")
    def test_live_multipart(self):
        from moto.server import ThreadedMotoServer

        import transfers
        from storage import PART, Store

        self.process.stdin.close()
        self.assertEqual(self.process.wait(10), 0)
        logging.getLogger("werkzeug").setLevel(logging.ERROR)
        srv = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
        srv.start()
        self.addCleanup(srv.stop)
        host, port = srv.get_host_and_port()
        config = {
            "ENDPOINT": f"http://{host}:{port}",
            "ACCESS_KEY_ID": "test",
            "SECRET_ACCESS_KEY": "test-secret",
            "BUCKET": "orchard-test",
            "REGION": "us-east-1",
        }
        Store(config).client.create_bucket(Bucket=config["BUCKET"])
        self.launch(config)
        uid = self.user.run("true")
        poll = {
            "host": "test",
            "cpu": 2,
            "ram": 4,
            "active": {},
            "r2": True,
            "hold_lease": True,
        }
        job = self.worker.call("/poll", poll)["job"]
        path = self.dir / "weights"
        path.write_bytes(b"x" * PART + b"end")
        ids = []

        def progress(sent, total):
            if sent == total:
                return
            self.admin.call("/coordinator/update", {"version": "8.0.0"})
            self.assertEqual(self.process.wait(10), 0)
            with closing(sqlite3.connect(self.db)) as db, db:
                ids.append(
                    db.execute(
                        "SELECT id FROM objects WHERE job=? AND upload IS NOT NULL",
                        (uid,),
                    ).fetchone()[0]
                )
                db.execute("UPDATE jobs SET expires=0 WHERE id=?", (uid,))
            self.launch(config)
            renewed = self.worker.call("/renew", {"active": {uid: job["lease"]}})
            self.assertEqual(renewed["keep"], [uid])

        oid = transfers.upload(
            self.worker, path, "weights", "artifact", job, progress=progress
        )
        self.assertEqual(ids, [oid])
        self.worker.call(
            "/finish/" + uid, {"lease": job["lease"], "code": 0, "log": ""}
        )
        dest = self.dir / "download"
        self.user.download_file(uid, oid, dest)
        self.assertEqual(dest.read_bytes(), path.read_bytes())
        self.assertEqual(self.user.status(uid)["attempt"], 1)

    def test_idle_cutover(self):
        path = "/coordinator/update"
        target = {"version": "8.0.0", "mode": "idle"}
        poll = {"host": "mini", "cpu": 4, "ram": 8, "active": {}, "hold_lease": True}
        uid = self.user.run("true")
        lease = self.worker.call("/poll", poll)["job"]["lease"]
        self.rejected(409, self.admin.call, path, {"version": "7.0.0"})
        self.admin.call("/maintenance", {"drain": True})
        self.admin.call(path, target)
        self.wait_for("draining")
        self.admin.call(path, method="DELETE")
        self.assertTrue(self.admin.fleet()["draining"])
        self.admin.call("/maintenance", {"drain": False})
        self.admin.call(path, target)
        self.assertTrue(self.wait_for("draining")["draining"])
        self.rejected(409, self.admin.call, path, target)
        self.rejected(409, self.admin.call, "/maintenance", {"drain": False})
        queued = self.user.run("true")
        time.sleep(3.2)
        response = self.worker.call(
            "/poll", dict(poll, active={uid: {"lease": lease, "log": "busy"}})
        )
        self.assertIn(uid, response["keep"])
        self.assertIsNone(response["job"])
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(
                "INSERT INTO objects(id,owner,kind,name,size,created,state) VALUES('transfer','admin','source','test',1,0,'pending')"
            )
        self.worker.call("/finish/" + uid, {"lease": lease, "code": 0, "log": "done"})
        time.sleep(3.2)
        self.assertEqual(self.admin.fleet()["pending_uploads"], 1)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DELETE FROM objects WHERE id='transfer'")
        self.assertEqual(self.process.wait(12), 0)
        self.assertEqual(
            json.loads(self.process.stdout.readlines()[-1])["kind"], "updated"
        )
        self.assertTrue((self.current / "launched").exists())
        self.assertTrue((self.dir / (self.current.name + ".before-8.0.0")).is_dir())
        (backup,) = self.dir.glob("orchard.db.before-8.0.0-*")
        for db_path in [backup, self.db]:
            with closing(sqlite3.connect(db_path)) as db:
                self.assertEqual(
                    dict(db.execute("SELECT id,state FROM jobs")),
                    {uid: "succeeded", queued: "queued"},
                )


class Safety(unittest.TestCase):
    def test_transfer_serializes_with_install(self):
        from contextlib import contextmanager

        from fastapi import HTTPException

        update = updater.CoordinatorUpdate(Path("app"))
        update.status = {"state": "draining", "mode": "live", "version": "8.0.0"}

        @contextmanager
        def transaction():
            yield None, 0

        counts = {
            "legacy": 0,
            "stopping": 0,
            "uploads": 0,
            "preparing": 0,
            "protected": 1,
            "resumable_uploads": 1,
        }
        with patch.object(upgrade, "handoff", return_value=counts):
            with update.transfer():
                self.assertFalse(update.begin_install(transaction))
            self.assertTrue(update.begin_install(transaction))
            with self.assertRaises(HTTPException) as error, update.transfer():
                self.fail("Registration after the snapshot gate")
            self.assertEqual(error.exception.status_code, 503)

    def test_asset_digests_are_independent(self):
        assets = [{"name": "worker.pyz", "size": 10, "digest": "sha256:" + "b" * 64}]
        release = {
            "tag_name": "v8.0.0",
            "draft": False,
            "prerelease": False,
            "assets": assets,
        }

        def check():
            with patch(
                "urllib.request.urlopen",
                return_value=Response(json.dumps(release).encode()),
            ):
                return releases.check()

        self.assertNotIn("coordinator_digest", check())
        assets.append(
            {
                "name": "Orchard-Coordinator-Mac.zip",
                "size": 12,
                "digest": "sha256:" + "c" * 64,
            }
        )
        self.assertEqual(check()["coordinator_digest"], "c" * 64)
        self.assertEqual(check()["digest"], "b" * 64)

    def test_cancelled_download_cannot_take_over_or_drain(self):
        with tempfile.TemporaryDirectory() as directory:
            update = updater.CoordinatorUpdate(Path(directory) / "app")
            request = {"state": "downloading", "version": "8.0.0"}
            update.status = request
            update.cancel()
            with (
                patch(
                    "releases.check",
                    return_value={"version": "8.0.0", "coordinator_digest": "a" * 64},
                ),
                patch("upgrade.download"),
                patch("upgrade.stage_mac"),
            ):
                update._prepare(request, "a" * 64)
            self.assertEqual(update.status, {"state": "idle"})
            self.assertIsNone(update.stage)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_changed_checksum_fails_before_draining(self):
        with tempfile.TemporaryDirectory() as directory:
            update = updater.CoordinatorUpdate(Path(directory) / "app")
            update.status = {"state": "downloading", "version": "8.0.0"}
            with (
                patch(
                    "releases.check",
                    return_value={"version": "8.0.0", "coordinator_digest": "b" * 64},
                ),
                patch("upgrade.download") as fetch,
            ):
                update._prepare(update.status, "a" * 64)
                fetch.assert_not_called()
            self.assertEqual(update.status["state"], "failed")
            self.assertFalse(update.draining)
            update.cancel()

    def test_launch_failure_rolls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            current = root / "app"
            current.mkdir()
            (current / "old").touch()
            tmp = tempfile.TemporaryDirectory(dir=root)
            new = Path(tmp.name) / "new"
            new.mkdir()
            update = updater.CoordinatorUpdate(current)
            update.stage = tmp, new, root / "backup"
            update.status = {"state": "installing", "version": "8.0.0"}
            with (
                patch("upgrade.verify_mac"),
                patch("subprocess.run", side_effect=OSError()),
                self.assertRaises(OSError),
            ):
                update.install(root / "db", lambda: None)
            self.assertTrue((current / "old").exists())
            self.assertFalse((root / "backup").exists())
