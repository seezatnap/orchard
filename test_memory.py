import asyncio
import io
import json
import os
import select
import sqlite3
import subprocess
import sys
import time
import unittest
import urllib.error
from contextlib import closing, redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

import control
from memory_watch import GIB, observe
from orchard import AsyncClient, Client
from orchard_agent import watch
from test_orchard import Coordinator


class MemoryIntegration(Coordinator):
    def setUp(self):
        super().setUp()
        self.origin = int(time.time()) + 1
        self.job = self.user.submit("true", cpu=4, ram=3, retries=1, backoff=1)
        self.payload = {
            "host": "mini",
            "cpu": 4,
            "ram": 8,
            "observations": True,
            "active": {},
        }
        self.lease = self.worker.call("/poll", self.payload)["job"]["lease"]

    def poll(self, t, rss, lease=None):
        if self.origin:
            self.set_clock(self.origin + t)
        sample = {"elapsed": t, "rss": rss, "cpu": 100, "processes": []}
        active = {
            self.job.id: {
                "lease": lease or self.lease,
                "metrics": sample,
                "log": "console",
            }
        }
        self.worker.call("/poll", dict(self.payload, active=active))
        return self.job.status()["memory_warning"]

    def finish(self, code):
        self.worker.call(
            "/finish/" + self.job.id,
            {
                "lease": self.lease,
                "code": code,
                "command_failed": bool(code),
                "log": "console",
            },
        )

    def test_server_clock_limits(self):
        self.origin = None
        self.set_clock(int(time.time()) + 2)
        for i in range(20):
            self.poll(1 + i * 100000, 4 * GIB)
        self.assertLessEqual(len(self.job.metrics()["samples"]), 2)
        self.assertEqual(len(list(self.job.logs(warnings_only=True))), 1)
        self.assertTrue(self.job.metrics()["truncated"])

    def test_small_repeated_overruns_keep_typed_events_and_quiet_text(self):
        rss = 3 * GIB + 50000000
        events = [self.poll(t, rss) for t in (1, 61, 121)]
        self.assertIsNone(self.poll(122, GIB))
        events.extend(self.poll(t, rss) for t in (125, 185, 245, 305))
        events.append(self.poll(365, 4 * GIB))
        self.assertEqual(
            [row["warning"] for row in self.job.logs(warnings_only=True)], events
        )
        page = self.user.log_page(self.job.id)
        self.assertEqual(len(page["chunks"]), 3)
        self.assertEqual(
            [row["warning"]["elapsed"] for row in page["records"] if row["text"]],
            [1, 305, 365],
        )
        self.assertEqual(self.job.status()["log"], "console")

    def test_memory_events(self):
        self.assertIsNone(self.poll(1, 4 * GIB, "other-lease"))
        self.assertIsNone(self.poll(1, 3 * GIB))
        first = self.poll(2, 6890000000)
        sample = self.job.metrics()["samples"][-1]
        self.assertEqual(sample["cpu"], 100)
        self.assertEqual(sample["cpu_cores"], 1)
        self.assertEqual(sample["cpu_reserved_percent"], 25)
        self.assertAlmostEqual(
            sample["rss_reserved_percent"], 100 * 6890000000 / (3 * GIB)
        )
        self.assertEqual(first["code"], "memory_overrun")
        self.assertEqual(first["reserved_bytes"], 3 * GIB)
        self.assertIn("6.42 GiB", first["message"])
        self.assertEqual(self.user.fleet()["jobs"][0]["memory_warning"], first)
        self.assertEqual(self.user.jobs()["jobs"][0]["memory_warning"], first)
        # A warning must not invalidate the journal's expected byte / record offset.
        upload = {
            "lease": self.lease,
            "offset": 0,
            "records": [{"time": time.time(), "text": "console"}],
        }
        for _ in range(2):
            self.assertEqual(
                self.worker.call("/jobs/" + self.job.id + "/logs", upload),
                {"offset": 1},
            )
        for elapsed in [2, 15, 61.99]:
            self.assertEqual(self.poll(elapsed, 4 * GIB), first)
        second = self.poll(62, 5 * GIB)
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(second["rss_bytes"], 5 * GIB)
        self.assertEqual(self.poll(60, GIB), second)
        self.assertEqual(self.job.status()["log"], "console")
        self.assertEqual(self.job.status()["state"], "running")
        self.assertIsNone(self.poll(63, 3 * GIB))
        self.assertIsNone(self.poll(140, GIB))
        self.assertEqual(
            [row["warning"] for row in self.job.logs(warnings_only=True, limit=1)],
            [first, second],
        )
        self.assertEqual(len(list(self.job.logs())), 3)
        self.assertEqual(len(list(self.job.logs(q="memory_overrun"))), 2)
        self.assertIsNotNone(self.poll(142, 4 * GIB))
        self.finish(1)
        self.assertIsNone(self.job.status()["memory_warning"])
        self.origin += 150
        self.set_clock(self.origin)
        self.lease = self.worker.call("/poll", self.payload)["job"]["lease"]
        self.assertEqual(self.poll(1, 4 * GIB)["attempt"], 2)
        self.job.cancel()
        self.assertIsNone(self.poll(5, 4 * GIB))
        self.finish(0)
        self.assertEqual(self.job.status()["state"], "cancelled")
        self.assertIsNone(self.job.status()["memory_warning"])
        self.assertEqual(len(list(self.job.logs(attempt=2, warnings_only=True))), 1)

    def test_packaged_cli_watch(self):
        path = self.dir / "cli.pyz"
        path.write_bytes(self.user.call("/orchard-agent.pyz", raw=True))
        first = self.poll(1, 4 * GIB)
        env = {
            "ORCHARD_URL": self.url,
            "ORCHARD_KEY": self.user.key,
            "PATH": os.environ["PATH"],
        }
        with subprocess.Popen(
            [sys.executable, str(path), "watch", self.job.id, "--json"],
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as cli:
            try:
                self.assertTrue(select.select([cli.stderr], [], [], 6)[0])
                self.assertEqual(json.loads(cli.stderr.readline()), first)
                self.assertEqual(self.job.status()["state"], "running")
                self.finish(0)
                out, err = cli.communicate(timeout=6)
                self.assertEqual(cli.returncode, 0)
                self.assertEqual(err, "")
                self.assertEqual(json.loads(out)["state"], "succeeded")
            finally:
                if cli.poll() is None:
                    cli.kill()


class TelemetryLimits(unittest.TestCase):
    def test_storage_limits_and_live_warning(self):
        with closing(sqlite3.connect(":memory:")) as c:
            c.execute(
                "CREATE TABLE jobs(id,created,attempt,node,memory_warning,ended,code,state,reason,spec,failure,started)"
            )
            control.setup(c)
            control.telemetry_setup(c)
            c.executemany(
                "INSERT INTO jobs(id,attempt,node) VALUES(?,1,?)",
                [("a", "w"), ("b", "w"), ("c", "other")],
            )
            m = control.Sample(elapsed=1, cpu=0, rss=2 * GIB, processes=[])
            control.sample(c, "a", 1, m, 1, 1)
            used = c.execute("SELECT used FROM telemetry").fetchone()[0]
            self.assertGreater(
                used,
                len(m.model_dump_json())
                + len(c.execute("SELECT warning FROM logs").fetchone()[0]),
            )
            with (
                patch.object(control, "ATTEMPT_BYTES", used),
                patch.object(control, "WORKER_BYTES", used),
            ):
                for n in range(2, 15):
                    m.elapsed = float(n * 60)
                    control.sample(c, "a", 1, m, n * 60, 1)
                    control.sample(c, "b", 1, m, n * 60, 1)
            with patch.object(control, "disk_available", return_value=False):
                control.sample(c, "c", 1, m, 999, 1)
            self.assertEqual(c.execute("SELECT count(*) FROM logs").fetchone()[0], 1)
            self.assertEqual(c.execute("SELECT count(*) FROM samples").fetchone()[0], 1)
            self.assertEqual(
                c.execute("SELECT sum(truncated) FROM telemetry").fetchone()[0], 3
            )
            self.assertEqual(
                c.execute("SELECT count(memory_warning) FROM jobs").fetchone()[0], 3
            )


class Monitoring(unittest.TestCase):
    def test_cli_text_cooldown_preserves_json_and_new_attempts(self):
        rss = 22 * GIB + 50000000
        events = [observe("id", 1, 22, rss, t, t) for t in (1, 31, 61, 300, 301)]
        events += [
            observe("id", 1, 22, 24 * GIB, 361, 361),
            observe("id", 2, 22, rss, 1, 400),
        ]
        updates = [{"memory_warning": e, "ended": None} for e in events]
        updates.insert(1, {"memory_warning": None, "ended": None})
        updates.append({"ended": 411})
        client = Mock()
        client.wait_updates.return_value = updates
        for machine in (True, False):
            errors = io.StringIO()
            with redirect_stderr(errors):
                watch(client, "id", machine)
            lines = errors.getvalue().splitlines()
            if machine:
                self.assertEqual([json.loads(line) for line in lines], events)
            else:
                self.assertEqual(len(lines), 4)

    def test_reconnect_deduplicates_warning_and_tail(self):
        event = observe("id", 1, 1, 2 * GIB, 1, 1)
        running = {"log": "hello", "ended": None, "memory_warning": event}
        final = {"log": "hello world", "ended": 2, "memory_warning": None}

        def partial():
            yield running
            raise ConnectionResetError()

        for client in (
            Client("http://localhost", "test"),
            AsyncClient("http://localhost", "test"),
        ):
            sync = getattr(client, "sync", client)
            seen = []
            out = io.StringIO()
            with (
                patch.object(
                    sync,
                    "_wait_stream",
                    side_effect=[
                        partial(),
                        urllib.error.URLError(TimeoutError()),
                        iter([running, final]),
                    ],
                ) as stream,
                patch("orchard.time.sleep"),
                redirect_stdout(out),
            ):
                result = client.wait("id", on_warning=seen.append)
                if isinstance(client, AsyncClient):
                    result = asyncio.run(result)
                else:
                    self.assertEqual(out.getvalue(), "hello world")
            self.assertEqual(result, final)
            self.assertEqual(seen, [event])
            self.assertEqual(
                [call.args for call in stream.call_args_list], [("id",)] * 3
            )

    def test_agent_reattaches_to_held_job_beyond_the_normal_budget(self):
        client = Client("http://localhost", "test")
        running = {
            "id": "id",
            "state": "running",
            "attempt": 1,
            "hold_lease": True,
            "ended": None,
            "log": "",
        }
        final = dict(running, ended=10, state="succeeded", hold_lease=False)

        def disconnected():
            yield running
            raise ConnectionResetError()

        errors = io.StringIO()
        with (
            patch.object(
                client,
                "_wait_stream",
                side_effect=[
                    disconnected(),
                    TimeoutError(),
                    TimeoutError(),
                    TimeoutError(),
                    iter([final]),
                ],
            ) as stream,
            patch("orchard.time.sleep") as sleep,
            redirect_stderr(errors),
        ):
            self.assertEqual(watch(client, "id", True), final)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.5, 1.5, 3, 10])
        self.assertEqual([c.args for c in stream.call_args_list], [("id",)] * 5)
        self.assertEqual(json.loads(errors.getvalue())["event"], "job.waiting")

    def test_wait_reconnect_limit_and_authorization(self):
        client = Client("http://localhost", "test")
        with (
            patch.object(client.http, "open", side_effect=TimeoutError()) as request,
            patch("orchard.time.sleep") as sleep,
            self.assertRaisesRegex(ConnectionError, "orchard-agent wait id"),
        ):
            client.wait("id")
        self.assertEqual(request.call_count, 4)
        self.assertEqual(sleep.call_count, 3)
        self.assertTrue(
            all(c.args[0].get_method() == "GET" for c in request.call_args_list)
        )
        for code, headers in [(403, {}), (503, {"Retry-After": "60"})]:
            error = urllib.error.HTTPError(
                "http://localhost", code, "denied", headers, io.BytesIO()
            )
            with (
                patch.object(client.http, "open", side_effect=error) as request,
                self.assertRaises(urllib.error.HTTPError) as exc,
            ):
                client.wait("id")
            exc.exception.close()
            request.assert_called_once()

    def test_legacy(self):
        job = {"id": "abc", "ram": 3, "attempt": 1, "ended": None, "state": "running"}
        client = Client("http://localhost", "test")
        client.call = Mock()
        client.metrics = Mock()
        client.cancel = Mock()
        client._wait_stream = client._legacy_updates
        client.call.side_effect = [job] * 5 + [dict(job, state="succeeded", ended=100)]
        client.metrics.side_effect = [
            {"attempt": 1, "samples": [{"elapsed": t, "time": t, "rss": r * GIB}]}
            for t, r in [(3, 4), (3, 4), (62, 5), (63, 6), (65, 2)]
        ]
        errors = io.StringIO()
        with patch("orchard.time.sleep"), redirect_stderr(errors):
            self.assertEqual(watch(client, "abc", True)["state"], "succeeded")
        events = [json.loads(line) for line in errors.getvalue().splitlines()]
        self.assertEqual([e["elapsed"] for e in events], [3, 63])
        self.assertTrue(
            all(c.args == ("/jobs/abc",) for c in client.call.call_args_list)
        )
        client.cancel.assert_not_called()

    def test_sdk(self):
        event = observe("abc", 1, 3, 5 * GIB, 1, 1)
        running = {"ended": None, "log": "", "memory_warning": event}
        done = {"ended": 3, "log": "", "memory_warning": None}
        for client in [
            Client("http://localhost", "test"),
            AsyncClient("http://localhost", "test"),
        ]:
            seen = []
            with (
                patch.object(
                    client.sync if isinstance(client, AsyncClient) else client,
                    "_wait_stream",
                    return_value=iter([running, None, running, done]),
                ),
                patch("orchard.time.sleep"),
                patch("orchard.asyncio.sleep"),
                redirect_stdout(io.StringIO()),
            ):
                result = client.job("abc").wait(on_warning=seen.append)
                if isinstance(client, AsyncClient):
                    result = asyncio.run(result)
            self.assertEqual(result, done)
            self.assertEqual(seen, [event])
