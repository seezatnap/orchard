import plistlib
import sqlite3
import ssl
import threading
import unittest
import urllib.error
import zipfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import releases
import worker
from linux import build
from test_orchard import Coordinator


class Fleet(Coordinator):
    def test_maintenance_preserves_running_work(self):
        p = {"host": "test", "cpu": 4, "ram": 4, "active": {}}
        first = self.user.run("true")
        job = self.worker.call("/poll", p)["job"]
        self.rejected(403, self.user.call, "/maintenance", {"drain": True})
        self.admin.call("/maintenance", {"drain": True})
        second = self.user.run("true")
        reply = self.worker.call(
            "/poll", dict(p, active={first: {"lease": job["lease"], "log": "busy"}})
        )
        self.assertIn(first, reply["keep"])
        self.assertIsNone(reply["job"])
        self.assertIn("maintenance", self.user.status(second)["waiting"])
        self.worker.call(
            "/finish/" + first, {"code": 0, "lease": job["lease"], "log": "done"}
        )
        self.assertEqual(self.user.fleet()["pending_uploads"], 0)
        self.assertIsNone(self.worker.call("/poll", p)["job"])
        self.admin.call("/maintenance", {"drain": False})
        self.assertEqual(self.worker.call("/poll", p)["job"]["id"], second)

    def test_admin_and_lease_gate(self):
        fleet = self.user.fleet()
        self.assertEqual(fleet["coordinator_version"], worker.WORKER_VERSION)
        node = fleet["keys"][0]["id"]
        url = "/workers/" + node + "/update"
        body = {"version": "0.6.21"}
        self.rejected(403, self.user.call, url, body)
        self.rejected(403, self.worker.call, url, body)
        self.rejected(409, self.admin.call, url, body)
        self.rejected(422, self.admin.call, url, dict(body, url="https://example.com"))
        p = {
            "host": "mini",
            "cpu": 4,
            "ram": 8,
            "active": {},
            "worker_version": "0.6.20",
            "managed_updates": True,
        }
        first = self.user.submit("true")
        second = self.user.submit("true")
        reply = self.worker.call("/poll", p)
        self.assertTrue(reply["worker_versions"])
        j = reply["job"]
        self.assertEqual(first.id, j["id"])
        self.rejected(409, self.admin.call, url, body)
        # Simulate another coordinator process having persisted a verified request.
        with (
            closing(sqlite3.connect(self.dir / "test.db")) as c,
            c,
            patch.object(releases, "latest", dict(body, digest="a" * 64)),
        ):
            c.row_factory = sqlite3.Row
            releases.queue(c, node, body["version"])
        r = self.worker.call(
            "/poll", dict(p, active={first.id: {"log": "", "lease": j["lease"]}})
        )
        self.assertIn(first.id, r["keep"])
        self.assertIsNone(r["job"])
        self.assertIsNone(r["update"])
        self.assertEqual(self.user.fleet()["keys"][0]["update"]["state"], "draining")
        self.worker.call(
            "/finish/" + first.id, {"code": 0, "lease": j["lease"], "log": "done"}
        )
        r = self.worker.call("/poll", p)
        self.assertEqual(r["update"], dict(body, digest="a" * 64))
        self.rejected(409, self.admin.call, url, method="DELETE")
        self.assertIsNone(
            self.worker.call("/poll", dict(p, update_failed="0.6.21"))["job"]
        )
        self.assertEqual(self.user.fleet()["keys"][0]["update"]["state"], "failed")
        self.assertIsNone(self.worker.call("/poll", p)["job"])
        self.admin.call(url, method="DELETE")
        self.assertEqual(self.worker.call("/poll", p)["job"]["id"], second.id)


class ReleaseChecks(unittest.TestCase):
    def test_consistent_versions(self):
        self.assertEqual(releases.VERSION, worker.WORKER_VERSION)
        self.assertEqual(
            plistlib.loads(Path("coordinator/Info.plist").read_bytes())[
                "CFBundleShortVersionString"
            ],
            worker.WORKER_VERSION,
        )
        self.assertIn(
            f"<string>{worker.WORKER_VERSION}</string>",
            Path("Install.command").read_text(),
        )

    def test_hourly_check_recovers(self):
        stop = unittest.mock.Mock()
        stop.is_set.side_effect = [False, False, True]
        with (
            patch.object(releases, "latest", {}),
            patch.object(
                releases, "check", side_effect=[OSError(), {"version": "1.2.3"}]
            ),
        ):
            releases.monitor(stop)
            self.assertEqual(releases.latest, {"version": "1.2.3"})
            self.assertEqual(
                stop.wait.call_args_list,
                [unittest.mock.call(300), unittest.mock.call(3600)],
            )

    def test_concurrent_and_failed_checks(self):
        good = {"version": "1.2.3", "digest": "a" * 64, "checked": 10}
        with (
            patch.object(releases, "latest", good),
            patch.object(releases, "check") as provider,
        ):

            def busy():
                self.assertTrue(releases.refresh()["checking"])
                self.assertTrue(releases.latest["checking"])
                self.assertEqual(releases.latest["version"], good["version"])
                raise urllib.error.URLError(
                    ssl.SSLCertVerificationError("private detail")
                )

            provider.side_effect = busy
            result = releases.refresh()
            provider.assert_called_once()
            self.assertTrue(result["unavailable"])
            self.assertEqual(result["checked"], 10)
            self.assertIn("certificate", result["problem"])
            self.assertNotIn("private detail", str(result))
            self.assertNotIn("checking", result)
            provider.side_effect = None
            provider.return_value = dict(good, version="1.2.4")
            self.assertEqual(releases.refresh(), provider.return_value)
            self.assertNotIn("problem", releases.latest)
            self.assertFalse(releases.latest.get("unavailable"))
        with urllib.error.HTTPError("", 403, "", {}, None) as error:
            self.assertIn("rate-limited", releases.check_problem(error))

    def test_switch_and_report(self):
        stop = threading.Event()
        seen = []
        next_version = "9.9.9"

        def call(path, payload):
            seen.append(payload.get("worker_version"))
            if len(seen) > 3:
                stop.set()
            return {
                "job": None,
                "worker_versions": True,
                "update": {"version": next_version, "digest": "a" * 64}
                if len(seen) == 2
                else None,
            }

        def fetch(kind, release, directory, pin):
            self.assertEqual(pin, "a" * 64)
            path = directory / "worker.pyz"
            with zipfile.ZipFile(path, "w") as z:
                for module in build.MODULES:
                    src = Path(module + ".py").read_text()
                    if module == "worker":
                        src = src.replace(worker.WORKER_VERSION, release)
                    z.writestr(module + ".py", src)
            return path

        with (
            patch("upgrade.download", side_effect=fetch),
            patch("worker.os.geteuid", return_value=501),
        ):
            worker.serve(
                {"host": "test", "cpu": 1, "ram": 2, "gpu": False},
                SimpleNamespace(call=call),
                stop,
                threading.Event(),
                interval=0,
            )
        self.assertEqual(seen, [None, worker.WORKER_VERSION, None, next_version])
