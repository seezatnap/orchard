"""Exercise the update handoff with a disposable Mac app and an isolated API."""

import json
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
            "r2": {},
            "managedUpdates": True,
        }
        print(json.dumps(config), file=self.process.stdin, flush=True)
        self.assertEqual(json.loads(self.process.stdout.readline())["kind"], "ready")
        self.worker = self.issue("worker")
        self.user = self.issue("submit")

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

    def test_idle_cutover(self):
        path = "/coordinator/update"
        target = {"version": "8.0.0"}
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
