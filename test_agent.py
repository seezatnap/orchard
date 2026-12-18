import base64
import hashlib
import http.client
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import zipfile
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import orchard_agent
import projects
import worker
from orchard import Client, OrchardError
from test_orchard import Coordinator
from worker import Run


def tar(entries, link=False):
    stream = io.BytesIO()
    with tarfile.open(mode="w:gz", fileobj=stream) as archive:
        for name, data in entries.items():
            obj = tarfile.TarInfo(name)
            obj.mode = 0o755
            if link:
                obj.type = tarfile.SYMTYPE
                obj.linkname = "../outside"
            obj.size = len(data)
            archive.addfile(obj, io.BytesIO(data))
    return stream.getvalue()


def zipped(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return buf.getvalue()


class FleetRecovery(unittest.TestCase):
    def setUp(self):
        self.client = Client("http://localhost", "example")

    def failure(self, status, body=b"", headers=None):
        return urllib.error.HTTPError(
            self.client.url + "/fleet",
            status,
            "Bad Gateway",
            headers or {},
            io.BytesIO(body),
        )

    @patch("orchard.time.sleep")
    def test_two_gateway_errors_then_success(self, sleep):
        failures = [self.failure(502), self.failure(502)]
        result = {"keys": [{"id": "replacement", "online": True}]}
        with patch.object(
            self.client.http,
            "open",
            side_effect=failures + [io.BytesIO(json.dumps(result).encode())],
        ) as request:
            self.assertEqual(self.client.fleet(), result)
        self.assertEqual(request.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.5, 1.5])
        self.assertTrue(all(e.fp.closed for e in failures))

    @patch("orchard.time.sleep")
    def test_gateway_errors_are_bounded_and_actionable(self, sleep):
        with (
            patch.object(
                self.client.http,
                "open",
                side_effect=[
                    self.failure(503),
                    self.failure(502),
                    self.failure(504, b'{"error":"timeout"}'),
                ],
            ),
            self.assertRaises(OrchardError) as caught,
        ):
            self.client.call("/fleet")
        with caught.exception as error:
            self.assertEqual(error.problem["status"], 504)
            self.assertEqual(error.problem["phase"], "infrastructure")
            self.assertEqual(error.kind, "fleet_unavailable")
            self.assertIn("GET /fleet", str(error))
            self.assertIn("proxy", error.hint)
        self.assertEqual(sleep.call_count, 2)

    @patch("orchard.time.sleep")
    def test_compact_fleet_recovers_from_500_and_incomplete_body(self, sleep):
        class Broken(io.BytesIO):
            def read(self, *args):
                raise http.client.IncompleteRead(b"{")

        broken = Broken()
        with patch.object(
            self.client.http,
            "open",
            side_effect=[
                self.failure(500, b"Internal Server Error"),
                broken,
                io.BytesIO(b'{"keys":[]}'),
            ],
        ) as request:
            self.assertEqual(self.client.fleet(compact=True), {"keys": []})
        self.assertTrue(broken.closed)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.5, 1.5])
        self.assertEqual(
            [c.args[0].selector for c in request.call_args_list],
            ["/fleet?compact=true"] * 3,
        )

    @patch("orchard.time.sleep")
    def test_persistent_fleet_500_and_retry_after(self, sleep):
        for headers, attempts in [({}, 3), ({"Retry-After": "15"}, 1)]:
            with (
                patch.object(
                    self.client.http,
                    "open",
                    side_effect=[
                        self.failure(500, b"Internal Server Error", headers)
                        for _ in range(attempts)
                    ],
                ) as request,
                self.assertRaises(OrchardError) as caught,
            ):
                self.client.fleet()
            with caught.exception as error:
                self.assertEqual(error.kind, "fleet_unavailable")
                self.assertEqual(error.problem["status"], 500)
                self.assertEqual(error.problem["phase"], "infrastructure")
                self.assertIn("proxy", error.hint)
            self.assertEqual(request.call_count, attempts)
        self.assertEqual(sleep.call_count, 2)

    @patch("orchard.time.sleep")
    def test_non_retryable_errors(self, sleep):
        for path, data, status in [
            ("/fleet", None, 401),
            ("/fleet", None, 403),
            ("/fleet?compact=true", None, 401),
            ("/fleet", {}, 500),
            ("/poll", {}, 500),
            ("/jobs", {}, 500),
            ("/poll", {}, 502),
            ("/jobs", {}, 503),
            ("/fleet", {}, 504),
        ]:
            with patch.object(
                self.client.http, "open", side_effect=self.failure(status)
            ) as request:
                with self.assertRaises(OrchardError) as caught:
                    self.client.call(path, data)
                caught.exception.close()
                request.assert_called_once()
        problem = {"code": "unavailable", "message": "Maintenance", "hint": "Wait 60s"}
        exc = self.failure(
            503, json.dumps({"error": problem}).encode(), {"Retry-After": "60"}
        )
        with (
            patch.object(self.client.http, "open", side_effect=exc),
            self.assertRaises(OrchardError) as caught,
        ):
            self.client.fleet()
        with caught.exception as error:
            self.assertEqual(error.problem, problem)
        sleep.assert_not_called()


class DownloadRecovery(unittest.TestCase):
    def setUp(self):
        self.client = Client("http://localhost", "example")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "results.zip"
        self.job = {"id": "job", "inline": False, "attempt": 2}
        self.files = [
            {
                "id": str(i),
                "kind": "artifact",
                "name": f"report-{i}.txt",
                "size": 9000,
                "sha256": hashlib.sha256(bytes([i]) * 9000).hexdigest(),
                "url": f"https://storage.example/{i}?private",
            }
            for i in range(1, 9)
        ]

    @patch("orchard.time.sleep")
    def test_fourth_file_timeout_then_resume(self, sleep):
        # Exercise both coordinator metadata and direct object GETs. Only a
        # failed file should require a new signature or a second object read.
        calls = []
        objects = []

        class Interrupted(io.BytesIO):
            def read(self, size=-1):
                if self.tell():
                    raise TimeoutError("read timed out")
                return super().read(3072)

        def serve(req, timeout):
            self.assertEqual(req.get_method(), "GET")
            if req.full_url.startswith(self.client.url + "/"):
                calls.append(req.selector)
                if len(calls) == 1:
                    raise urllib.error.URLError(TimeoutError())
                if len(calls) == 3:
                    raise http.client.IncompleteRead(b"[")
                info = {
                    2: self.job,
                    4: self.files,
                    5: dict(self.files[3], url="https://storage.example/4?fresh"),
                }
                return io.BytesIO(json.dumps(info[len(calls)]).encode())
            self.assertFalse(req.has_header("Authorization"))
            self.assertEqual(timeout, 60)
            i = int(req.selector.split("?")[0][1:])
            objects.append(i)
            data = bytes([i]) * 9000
            if req.selector == "/4?private":
                return Interrupted(data)
            if i == 4:
                self.assertEqual(req.selector, "/4?fresh")
                self.assertEqual(req.get_header("Range"), "bytes=3072-")
                response = io.BytesIO(data[3072:])
                response.status = 206
                response.headers = {"Content-Range": "bytes 3072-8999/9000"}
                return response
            return io.BytesIO(data)

        with patch.object(self.client.http, "open", side_effect=serve):
            self.client.download("job", self.path)
        self.assertEqual(
            calls,
            ["/jobs/job"] * 2
            + ["/jobs/job/files?attempt=2&signed=true"] * 2
            + ["/jobs/job/files/4"],
        )
        self.assertEqual(objects, [1, 2, 3, 4, 4, 5, 6, 7, 8])
        self.assertEqual(sleep.call_count, 3)
        with zipfile.ZipFile(self.path) as result:
            for i in range(1, 9):
                self.assertEqual(result.read(f"report-{i}.txt"), bytes([i]) * 9000)

    @patch("orchard.time.sleep")
    def test_exhausted_download_reports_file_and_preserves_destination(self, sleep):
        out = io.StringIO()
        with (
            patch.object(orchard_agent, "connect", return_value=self.client),
            patch.object(
                sys,
                "argv",
                ["orchard-agent", "output", "job", str(self.path), "--json"],
            ),
            patch.object(
                self.client,
                "call",
                side_effect=[self.job, [self.files[0]]] + [self.files[0]] * 4,
            ),
            patch.object(
                self.client.http,
                "open",
                side_effect=TimeoutError("private signed link"),
            ) as request,
            redirect_stdout(out),
        ):
            self.assertEqual(orchard_agent.main(), 2)
        self.assertEqual(request.call_count, 5)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2, 4, 8])
        self.assertFalse(self.path.exists())
        self.assertNotIn("private", out.getvalue())
        detail = json.loads(out.getvalue())
        self.assertEqual((detail["id"], detail["file_id"]), ("job", "1"))
        self.assertEqual(detail["error"]["code"], "artifact_download_failed")
        self.assertIn("same job ID", detail["error"]["hint"])

    @patch("orchard.time.sleep")
    def test_reissued_signature_cannot_change_expected_file(self, sleep):
        item = self.files[0]
        self.path.write_bytes(b"existing")
        for changed in [dict(item, size=0), dict(item, sha256=None)]:
            with (
                patch.object(self.client, "call", side_effect=[item, changed]),
                patch.object(
                    self.client.http, "open", side_effect=TimeoutError()
                ) as request,
                self.assertRaisesRegex(ValueError, "changed"),
            ):
                self.client.download_file("job", "1", self.path)
            request.assert_called_once()
            self.assertEqual(self.path.read_bytes(), b"existing")

    @patch("orchard.time.sleep")
    def test_read_budget_and_no_write_replay(self, sleep):
        with patch.object(
            self.client.http, "open", side_effect=TimeoutError()
        ) as request:
            with self.assertRaises(TimeoutError):
                self.client.status("job")
            self.assertEqual(request.call_count, 4)
            for action in (
                lambda: self.client.run("true"),
                lambda: self.client.cancel("job"),
                lambda: self.client.retry("job"),
            ):
                request.reset_mock()
                with self.assertRaises(TimeoutError):
                    action()
                request.assert_called_once()
        self.assertEqual(sleep.call_count, 3)
        for status, headers in [
            (401, {}),
            (403, {}),
            (404, {}),
            (503, {"Retry-After": "60"}),
        ]:
            error = urllib.error.HTTPError(
                "http://localhost/jobs/job", status, "error", headers, io.BytesIO()
            )
            with patch.object(self.client.http, "open", side_effect=error) as request:
                with self.assertRaises(OrchardError) as exc:
                    self.client.artifacts("job")
                exc.exception.close()
                request.assert_called_once()


class Archives(unittest.TestCase):
    def test_worker_rejected_result_fallback(self):
        from unittest.mock import Mock

        for code in (413, 422, 409):
            job = Run({"id": "job", "lease": "x"}, {})
            api = Mock()
            api.call.side_effect = [
                urllib.error.HTTPError(
                    "http://localhost", code, "refused", {}, io.BytesIO()
                ),
                {},
            ]
            job.deliver(
                api,
                threading.Event(),
                threading.Lock(),
                {"result": "payload", "code": 0},
            )
            self.assertEqual(api.call.call_count, 1 if code == 409 else 2)
            if code != 409:
                retry = api.call.call_args.args[1]
                self.assertIsNone(retry["result"])
                self.assertIn("rejected output ZIP", retry["log"])

    def test_configured_aliases_and_unsafe_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            alias = Path(tmp) / "key-alias"
            target = Path(tmp) / "credential"
            target.write_text("inert")
            alias.symlink_to(target)
            with (
                patch.dict(os.environ, {"ORCHARD_KEY_FILE": str(alias)}),
                self.assertRaisesRegex(projects.InvalidProject, "credential"),
            ):
                projects.inspect_project(io.BytesIO(zipped({"credential": b"inert"})))
            with io.BytesIO() as stream:
                with zipfile.ZipFile(stream, "w") as archive:
                    info = zipfile.ZipInfo(str(target))
                    info.external_attr = 0o120777 << 16
                    archive.writestr(info, b"other")
                stream.seek(0)
                with self.assertRaises(projects.InvalidProject) as err:
                    projects.inspect_project(stream)
                self.assertNotIn(tmp, str(err.exception))

    def test_sensitive_projects_never_uploaded(self):
        client = Client("http://localhost", "fake")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            (root / "src").mkdir(parents=True)
            archive = Path(tmp) / "misleading.bin"
            with patch.dict(
                os.environ,
                {
                    "ORCHARD_DB": str(root / "state.sqlite"),
                    "ORCHARD_KEY_FILE": str(root / "bearer"),
                },
            ):
                for name in (
                    "orchard.db",
                    "ORCHARD.DB-wal",
                    "orchard.db-shm",
                    "orchard.db-journal",
                    "orchard.db.before-0.6.26-test",
                    "id_ED25519",
                    "id_ecdsa",
                    "k.PEM",
                    "k.key",
                    "k.pfx",
                    "state.sqlite-wal",
                    "bearer",
                ):
                    path = root / "src" / name
                    path.write_text("inert")
                    limits = {
                        "backend": "r2",
                        "file_limit": 100000,
                        "source_reuse": True,
                        "source_digest_lookup": True,
                    }
                    with (
                        patch.object(client, "call", return_value=limits) as api,
                        patch("transfers.upload") as upload,
                    ):
                        with self.assertRaisesRegex(
                            projects.InvalidProject, "src/"
                        ) as err:
                            client.run("true", project=root)
                        self.assertNotIn(tmp, str(err.exception))
                        for make in (tar, zipped):
                            archive.write_bytes(make({"src/" + name: b"inert"}))
                            with self.assertRaises(projects.InvalidProject):
                                client.upload_source(archive)
                            with self.assertRaises(projects.InvalidProject):
                                client.run("true", project=archive)
                        upload.assert_not_called()
                        self.assertTrue(
                            all(c.args[0] == "/storage" for c in api.call_args_list)
                        )
                    path.unlink()

    def test_inline_size_before_read(self):
        storage = {"backend": "local"}
        projects.check_archive_size(projects.INLINE_ARCHIVE, storage)
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "huge.zip"
            with archive.open("wb") as f:
                f.truncate(535 * 1024**2)
            client = Client("http://localhost", "example")
            with (
                patch.object(client, "call", return_value=storage) as api,
                patch.object(projects, "inspect_project") as inspect,
                patch.object(base64, "b64encode") as encode,
                patch.object(orchard_agent, "connect", return_value=client),
                patch.object(
                    sys,
                    "argv",
                    [
                        "agent",
                        "submit",
                        "--bundle-file",
                        str(archive),
                        "true",
                        "--json",
                    ],
                ),
                redirect_stdout(io.StringIO()) as out,
            ):
                with self.assertRaisesRegex(projects.InvalidProject, "12 MiB"):
                    client.run("true", project=archive)
                self.assertEqual(orchard_agent.main(), 2)
                error = json.loads(out.getvalue())["error"]
                self.assertEqual(error["code"], "archive_too_large")
                self.assertIn("upload-source", error["hint"])
                self.assertIn("--source", error["hint"])
                self.assertEqual(
                    [c.args[0] for c in api.call_args_list], ["/storage"] * 2
                )
                inspect.assert_not_called()
                encode.assert_not_called()

    @unittest.skipUnless(shutil.which("c++"), "needs C++")
    def test_sensitivity_arguments(self):
        for flag, expected in [
            ([], None),
            (["--sensitive"], True),
            (["--no-sensitive"], False),
        ]:
            args = orchard_agent.parser().parse_args(["submit", *flag, "true"])
            self.assertIs(args.sensitive, expected)

    def test_clean_archive_cpp_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "missing.inc").write_text("int value;")
            archive = root / "input.archive"
            args = [
                "agent",
                "check",
                "--json",
                "--bundle-file",
                str(archive),
                "--cpp",
                "main.cpp",
                "--syntax-check",
                "-DCOUNT=2",
            ]

            def check(status):
                with (
                    patch.dict(os.environ, {"CPATH": tmp}),
                    patch.object(sys, "argv", args),
                    redirect_stdout(io.StringIO()) as out,
                ):
                    self.assertEqual(orchard_agent.main(), status, out.getvalue())
                    return json.loads(out.getvalue())

            src = b'#include "missing.inc"\nint main(){return value + COUNT;}\n'
            archive.write_bytes(zipped({"main.cpp": src}))
            error = check(2)["error"]
            self.assertEqual(error["code"], "dependency_scan")
            self.assertIn("missing.inc", error["message"])
            archive.write_bytes(
                zipped({"main.cpp": src, "missing.inc": b"int absent;"})
            )
            self.assertEqual(check(2)["error"]["code"], "syntax_check")
            for pack in (tar, zipped):
                archive.write_bytes(
                    pack({"main.cpp": src, "missing.inc": b"int value;"})
                )
                meta = check(0)["project"]
                self.assertTrue(meta["syntax_checked"])
                self.assertEqual(meta["cpp_checked"], ["main.cpp"])

    def test_interrupted_json_wait_keeps_submitted_id(self):
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(orchard_agent, "connect") as connect,
            patch.object(sys, "argv", ["orchard-agent", "run", "--json", "true"]),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            connect.return_value.run.return_value = "exampleid"
            connect.return_value.wait_updates.side_effect = http.client.IncompleteRead(
                b""
            )
            self.assertEqual(orchard_agent.main(), 2)
        result = json.loads(out.getvalue())
        self.assertEqual(result["id"], "exampleid")
        self.assertIn("reattach", result["error"]["hint"])
        self.assertEqual(json.loads(err.getvalue())["event"], "job.submitted")

    def test_final_drain_poll_is_negotiated_and_best_effort(self):
        policy = {"host": "mini", "cpu": 1, "ram": 2, "gpu": False}

        def check(supports_drain):
            stop, draining = threading.Event(), threading.Event()
            polls = []

            class CoordinatorStub:
                def call(self, path, body):
                    polls.append(body)
                    if len(polls) == 1:
                        draining.set()
                        return {"drain_status": supports_drain, "job": None}
                    if len(polls) > 2:
                        raise AssertionError("Repeated final poll")
                    raise TimeoutError("coordinator unavailable")

            with redirect_stdout(io.StringIO()):
                worker.serve(
                    policy, CoordinatorStub(), stop, threading.Event(), 0, draining
                )
            self.assertNotIn("drain", polls[0])
            self.assertEqual(len(polls), 2 if supports_drain else 1)
            if supports_drain:
                self.assertTrue(polls[1]["paused"])
                self.assertEqual(polls[1]["drain"], "disconnected")

        check(False)
        check(True)

    def test_linux_worker_settings(self):
        from linux import runner

        config = {"url": "https://mini.example:6767", "cpu": 2, "ram": 4}
        key = "orch_" + "a" * 43
        with (
            patch.object(os, "sched_getaffinity", return_value={0, 1}, create=True),
            patch.object(
                os,
                "sysconf",
                side_effect=lambda k: {"SC_PHYS_PAGES": 2**21, "SC_PAGE_SIZE": 4096}[k],
            ),
        ):
            _, policy = runner.load(config, key)
            self.assertNotIn(key, str(policy))
            self.assertFalse(policy["gpu"])
            self.assertTrue(policy["private_home"])
            for invalid in [
                {"cpu": 3},
                {"ram": 9},
                {"url": "http://mini.example"},
                {"url": "https://name@mini.example"},
            ]:
                with self.assertRaises(ValueError):
                    runner.load(dict(config, **invalid), key)
            with self.assertRaises(ValueError):
                runner.load(config, "")

    def test_resource_handshake(self):
        stop = threading.Event()
        polls = []

        class CoordinatorStub:
            def call(self, path, body):
                polls.append(body)
                if len(polls) == 3:
                    stop.set()
                return {
                    "projects": True,
                    "resources": len(polls) == 2,
                    "worker_platform": len(polls) == 2,
                    "worker_versions": len(polls) == 2,
                    "artifact_inputs": len(polls) == 2,
                    "job": None,
                }

        policy = {"host": "mini", "cpu": 1, "ram": 2, "gpu": False}
        inventory = {"environments": {"ml": object()}, "datasets": {"data": object()}}
        with patch.object(worker, "discover_resources", return_value=inventory):
            worker.serve(policy, CoordinatorStub(), stop, threading.Event(), interval=0)
        for body in polls[:2]:
            self.assertNotIn("worker_version", body)
            self.assertNotIn("platform", body)
            self.assertNotIn("arch", body)
            self.assertNotIn("artifact_inputs", body)
            self.assertNotIn("datasets", body)
            self.assertNotIn("environments", body)
        self.assertEqual(
            polls[2]["platform"], "macos" if sys.platform == "darwin" else sys.platform
        )
        self.assertEqual(polls[2]["arch"], worker.platform.machine().lower())
        self.assertTrue(polls[2]["artifact_inputs"])
        self.assertEqual(polls[2]["worker_version"], worker.WORKER_VERSION)
        self.assertEqual(polls[2]["datasets"], ["data"])
        self.assertEqual(polls[2]["environments"], ["ml"])

    def test_resource_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            with self.assertRaises(ValueError):
                worker.protected(path)
            with (
                patch.object(Path, "lstat") as info,
                patch("worker.os.access", return_value=False),
            ):
                info.return_value.st_uid = 0
                for mode in (0o100666, 0o40775, 0o120555, 0o010444):
                    info.return_value.st_mode = mode
                    with self.assertRaises(ValueError):
                        worker.protected(path)
                info.return_value.st_mode = 0o100644
                with patch(
                    "worker.os.access", side_effect=lambda _, flags: flags != os.W_OK
                ):
                    worker.protected(path)

    def test_bad_projects(self):
        for archive in (
            tar({"link": b""}, True),
            tar({"../outside": b"hi"}),
            tar({"file": b"x"})[:-6],
            zipped({"Hi": "a", "hi": "b"}),
            zipped({"folder/a": "1", "folder": "file"}),
            zipped({"../outside": "x"}),
            zipped({}),
            zipped({"a": "abcd"}).replace(b"abcd", b"efgh"),
        ):
            with self.assertRaises(projects.InvalidProject):
                projects.inspect_project(io.BytesIO(archive))
        for fn in (tar, zipped):
            with self.assertRaises(projects.InvalidProject):
                projects.inspect_project(io.BytesIO(fn({"file": b"1234"})), limit=3)

    @unittest.skipUnless(shutil.which("c++"), "needs C++")
    def test_cpp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src/lib.h").write_text('#include "inner.h"\n')
            (root / "main.cpp").write_text('#include "lib.h"\n')
            cmd = [
                sys.executable,
                "orchard_agent.py",
                "check",
                "--json",
                "--project",
                tmp,
                "--cpp",
                "main.cpp",
                "-Isrc",
            ]
            p = subprocess.run(cmd, capture_output=True, text=True, check=False)
            self.assertEqual(p.returncode, 2)
            self.assertIn("inner.h", json.loads(p.stdout)["error"]["message"])
            (root / "src/inner.h").touch()
            (root / "irrelevant").touch()
            p = subprocess.run(cmd, capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(p.stdout)["project"]["files"], 3)


class Agent(Coordinator):
    def test_project_timeout_warning_and_change_before_dispatch(self):
        path = self.dir / "input.zip"
        path.write_bytes(zipped({"main.cpp": "int main() {}"}))
        agent = self.issue("agent")
        cli = self.dir / "agent.pyz"
        cli.write_bytes(agent.call("/orchard-agent.pyz", raw=True))

        def invoke(*args):
            p = subprocess.run(
                [sys.executable, str(cli), "--json", *args],
                env={
                    "ORCHARD_URL": self.url,
                    "ORCHARD_KEY": agent.key,
                    "PATH": os.environ["PATH"],
                },
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )
            return json.loads(p.stdout), p.stderr

        submitted, stderr = invoke("submit", "--project", str(path), "true")
        event = json.loads(stderr)
        self.assertEqual(event["event"], "job.timeout_warning")
        self.assertEqual(event["timeout"], 3600)
        self.assertIn("--timeout", event["message"])
        self.assertEqual(submitted["timeout_warning"], event["message"])
        job = agent.job(submitted["id"])
        original = job.status()
        self.assertEqual(original["timeout_warning"], event["message"])
        self.assertEqual(job.resize(cpu=2)["timeout_warning"], event["message"])
        self.rejected(403, self.issue("agent").resize, job.id, timeout=9000)
        for limit in (0, 604801):
            self.rejected(422, job.resize, timeout=limit)
        result, _ = invoke("resize", job.id, "--timeout", "16000")
        self.assertEqual(result["timeout"], 16000)
        self.assertIsNone(result["timeout_warning"])
        status = job.status()
        self.assertNotIn("timeout_warning", status)
        for field in ("created", "project", "id", "ram"):
            self.assertEqual(original[field], status[field])
        launched = self.worker.call(
            "/poll", {"host": "mini", "cpu": 2, "ram": 4, "active": {}}
        )["job"]
        self.assertEqual(
            (launched["id"], launched["timeout"], launched["cpu"]), (job.id, 16000, 2)
        )
        self.rejected(409, job.resize, timeout=7200)
        explicit, stderr = invoke(
            "submit", "--project", str(path), "--timeout", "3600", "true"
        )
        self.assertEqual(stderr, "")
        self.assertNotIn("timeout_warning", explicit)
        self.assertNotIn("timeout_warning", agent.status(explicit["id"]))

    def test_oversize_job_guidance_before_body(self):
        with closing(
            http.client.HTTPConnection(self.url.split("//")[1], timeout=5)
        ) as conn:
            conn.putrequest("POST", "/jobs")
            conn.putheader("Content-Length", str(700 * 1024**2))
            conn.endheaders()
            with conn.getresponse() as response:
                self.assertEqual(response.status, 413)
                error = json.load(response)["error"]
                self.assertEqual(error["code"], "too_large")
                self.assertIn("upload-source", error["hint"])
                self.assertIn("12 MiB", error["hint"])

    def test_bundled_input_policy(self):
        root = self.dir / "fixture"
        root.mkdir()
        (root / "training.db").write_text("ok")
        (root / "orchard.db").write_text("inert")
        (root / "main.cpp").write_text('#include "orchard.db"')
        cli = self.dir / "agent.pyz"
        cli.write_bytes(self.user.call("/orchard-agent.pyz", raw=True))

        def invoke(*args):
            proc = subprocess.run(
                [
                    sys.executable,
                    str(cli),
                    "check",
                    "--json",
                    "--project",
                    str(root),
                    *args,
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertNotIn(str(root), proc.stdout)
            return json.loads(proc.stdout)

        cases = [
            [],
            ["--include", "orchard.db"],
            ["--include", "training.db", "--requirements", "orchard.db"],
        ]
        if shutil.which("c++"):
            cases.append(["--cpp", "main.cpp"])
        for args in cases:
            self.assertEqual(invoke(*args)["error"]["code"], "sensitive_project_path")
        self.assertEqual(
            invoke("--include", "training.db")["project"]["paths"], ["training.db"]
        )

    def test_run_json_pipeline(self):
        bundle = self.dir / "cli.pyz"
        bundle.write_bytes(self.user.call("/orchard-agent.pyz", raw=True))
        env = {
            "PATH": os.environ["PATH"],
            "ORCHARD_URL": self.url,
            "ORCHARD_KEY": self.user.key,
        }

        def invoke(*args):
            proc = subprocess.run(
                [sys.executable, str(bundle), "run", "--json", *args],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            return proc, json.loads(proc.stdout)

        for bad in (
            ["--ram", "0", "true"],
            ["--unknown", "true"],
            ["--source", "abc", "--project", "x", "true"],
        ):
            proc, result = invoke(*bad)
            self.assertEqual(proc.returncode, 2)
            self.assertTrue(result["error"]["message"])
            self.assertTrue(result["error"]["hint"])
        self.assertEqual(self.user.jobs()["total"], 0)
        stop = threading.Event()
        thread = threading.Thread(
            target=worker.serve,
            args=(
                {
                    "cpu": 1,
                    "ram": 2,
                    "gpu": False,
                    "host": "test",
                    "path": os.environ["PATH"],
                },
                self.worker,
                stop,
                threading.Event(),
                0.1,
            ),
        )
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(stop.set)
        for command, code in (("echo ok", 0), ("exit 3", 1)):
            proc, result = invoke(command)
            self.assertEqual(proc.returncode, code, proc.stderr)
            self.assertEqual(result["command"], command)
            self.assertEqual(
                json.loads(proc.stderr.splitlines()[0])["job_id"], result["id"]
            )

    def test_resource_routing(self):
        payload = {"host": "test", "active": {}, "cpu": 1, "ram": 3, "projects": True}
        job = self.user.run("true", environment="ml-v2", dataset="corpus-1")
        for capabilities, missing in [
            ({}, "ml-v2"),
            ({"environments": ["ml-v2"]}, "corpus-1"),
            ({"datasets": ["corpus-1"]}, "ml-v2"),
        ]:
            reply = self.worker.call("/poll", dict(payload, **capabilities))
            self.assertIsNone(reply["job"])
            self.assertTrue(reply["resources"])
            self.assertIn(missing, self.user.status(job)["waiting"])
        self.rejected(
            422, self.worker.call, "/poll", dict(payload, datasets=["a"] * 33)
        )
        self.rejected(
            422, self.worker.call, "/poll", dict(payload, datasets=["../data"])
        )
        j = self.worker.call(
            "/poll", dict(payload, environments=["ml-v2"], datasets=["corpus-1"])
        )["job"]
        self.assertEqual(j["id"], job)
        run = Run(j, dict(payload, gpu=False, path=os.environ["PATH"]))
        run.run(
            self.worker, threading.Event(), threading.Semaphore(), threading.Semaphore()
        )
        failure = self.user.status(job)["failure"]
        self.assertEqual(failure["phase"], "preparation")
        self.assertEqual(failure["code"], "resource_unavailable")
        for spec in (
            {"dataset": "/etc"},
            {"environment": "../bad"},
            {"environment": "ml", "requirements": "req.txt"},
        ):
            self.rejected(
                422, self.user.call, "/jobs", dict(command="true", cpu=1, ram=1, **spec)
            )
            with self.assertRaises(ValueError):
                self.user.run("true", **spec)

    def test_prebuilt_resources(self):
        root = self.dir.resolve()
        data = root / "datasets" / "corpus-1"
        data.mkdir(parents=True)
        (data / "input").write_text("present")
        env = root / "environments" / "ml-v2"
        subprocess.run(
            [sys.executable, "-m", "venv", "--copies", "--without-pip", str(env)],
            check=True,
        )
        (root / "datasets" / ".hidden").mkdir()
        (root / "datasets" / "unsafe").mkdir()
        (root / "datasets" / "unsafe" / "link").symlink_to(data)

        # Simulate operator ownership in the temporary fixture only.
        def fixture_stamp(path):
            s = path.lstat()
            if path.is_symlink():
                raise ValueError("link")
            return s.st_dev, s.st_ino, s.st_ctime_ns

        with (
            patch.object(worker, "LIBRARY", root),
            patch.object(worker, "protected", fixture_stamp),
        ):
            inventory = worker.discover_resources()
            self.assertEqual(list(inventory["datasets"]), ["corpus-1"])
            self.assertEqual(list(inventory["environments"]), ["ml-v2"])
            selected = {"environment": "ml-v2", "dataset": "corpus-1"}
            cmd = """python -c 'import os,sys; assert sys.prefix==os.environ["VIRTUAL_ENV"]; assert sys.dont_write_bytecode; assert sys.flags.no_user_site' && cat "$ORCHARD_DATASET/input" """
            for _ in range(2):
                uid = self.user.run(cmd, tools=["python"], **selected)
                status = self.run_one(uid, inventory)
                self.assertEqual(status["state"], "succeeded", status["log"])
                self.assertIn("present", status["log"])
            data.rename(root / "retired")
            data.mkdir()
            with self.assertRaisesRegex(ValueError, "Unavailable worker resource"):
                worker.use_resources(selected, inventory, {"PATH": os.environ["PATH"]})
            clean = {}
            worker.use_resources({}, inventory, clean)
            self.assertEqual(clean, {})

    def test_openapi_contract(self):
        limits = self.user.call("/storage")
        self.assertEqual(limits["inline_archive_limit"], 12 * 1024**2)
        self.assertEqual(limits["inline_expanded_limit"], 128 * 1024**2)
        spec = self.user.call("/openapi.json")
        fields = spec["components"]["schemas"]["Job"]["properties"]
        self.assertIn("$ORCHARD_OUTPUT", fields["command"]["description"])
        self.assertIn("working directory", fields["command"]["description"])
        self.assertIn("GiB", fields["ram"]["description"])
        self.assertIn("ORCHARD_RAM ", fields["ram"]["description"])
        self.assertIn("timeout_warning", fields["timeout"]["description"])
        for key in ("source", "bundle"):
            self.assertIn("tar.gz", fields[key]["description"])
        self.assertEqual(
            fields["bundle"]["maxLength"], limits["inline_archive_limit"] * 4 // 3
        )
        self.assertIn(
            "400", spec["paths"]["/uploads/{oid}/complete"]["post"]["responses"]
        )

    def test_artifact_requires_r2(self):
        self.rejected(
            422,
            self.user.call,
            "/jobs",
            {"command": "true", "cpu": 1, "ram": 2, "input_artifact": "a" * 32},
        )
        with self.assertRaisesRegex(ValueError, "R2 coordinator"):
            self.user.run("true", input_artifact="a" * 32)
        with self.assertRaisesRegex(ValueError, "file ID"):
            self.user.run("true", input_artifact="invalid")

    def test_bad_request(self):
        for field, value, code in [
            ("bundle", "!!", "invalid_archive"),
            ("bundle", "YQ==", "invalid_archive"),
            ("ram", 0, "invalid_request"),
            ("agent", {"id": "fake"}, "invalid_request"),
            ("required", ["missing.h"], "missing_files"),
        ]:
            body = {
                "command": "pwd",
                "cpu": 1,
                "ram": 1,
                "bundle": base64.b64encode(zipped({"one": "x"})).decode(),
            }
            body[field] = value
            with self.assertRaises(OrchardError) as ctx:
                self.user.call("/jobs", body)
            with ctx.exception as exc:
                self.assertEqual(exc.code, 422)
                self.assertEqual(exc.kind, code)
                self.assertTrue(exc.hint)
                self.assertEqual(exc.problem["phase"], "preparation")
                if field == "ram":
                    self.assertIn("ram", exc.message)
        self.assertEqual(self.user.jobs()["total"], 0)

    def test_identity_and_cli(self):
        path = self.dir / "agent.pyz"
        path.write_bytes(self.admin.call("/orchard-agent.pyz", raw=True))
        key = self.dir / "key"

        def cli(*argv):
            result = subprocess.run(
                [sys.executable, str(path), "--json", *argv],
                capture_output=True,
                text=True,
                env={
                    "PATH": os.environ["PATH"],
                    "ORCHARD_URL": self.url,
                    "ORCHARD_KEY": self.admin.key,
                },
                check=True,
            )
            self.assertNotIn(self.admin.key, result.stdout + result.stderr)
            if key.exists():
                self.assertNotIn(key.read_text().strip(), result.stdout + result.stderr)
            return json.loads(result.stdout)

        issued = cli("issue", "Agent 1", "--out", str(key))
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        self.worker.call(
            "/poll",
            {
                "host": "mini",
                "active": {},
                "cpu": 2,
                "ram": 4,
                "environments": ["ml-v1"],
                "datasets": ["test-v1"],
            },
        )
        self.assertEqual(
            cli("--key-file", str(key), "resources")["workers"][0]["datasets"],
            ["test-v1"],
        )
        uid = cli(
            "--key-file",
            str(key),
            "submit",
            "--environment",
            "ml-v1",
            "--dataset",
            "test-v1",
            "true",
        )["id"]
        self.assertEqual(self.user.status(uid)["environment"], "ml-v1")
        self.assertEqual(self.user.status(uid)["dataset"], "test-v1")
        other = self.issue("agent")
        for fn in (other.cancel, lambda j: other.priority(j, 5)):
            self.rejected(403, fn, uid)
        agent = Client(self.url, key.read_text().strip())
        agent.cancel(uid)
        self.rejected(403, other.retry, uid)
        child = self.user.retry(uid)
        self.assertEqual(self.user.status(child)["agent"]["role"], "submit")
        cli("revoke", issued["id"])
        self.rejected(401, agent.status, uid)
        self.assertEqual(
            self.user.jobs(agent="Agent 1")["jobs"][0]["agent"]["id"], issued["id"]
        )

    def run_one(self, uid, inventory=None):
        payload = {"host": "mini", "active": {}, "cpu": 2, "ram": 4}
        self.assertIsNone(self.worker.call("/poll", payload)["job"])
        payload.update(
            {key: list(entries) for key, entries in (inventory or {}).items()}
        )
        j = self.worker.call("/poll", dict(payload, projects=True, observations=True))[
            "job"
        ]
        self.assertEqual(j["id"], uid)
        run = Run(
            j,
            dict(
                payload, gpu=False, path=os.environ["PATH"], inventory=inventory or {}
            ),
        )
        run.run(
            self.worker, threading.Event(), threading.Semaphore(), threading.Semaphore()
        )
        return self.user.status(uid)

    def test_tar_retention_and_diagnostics(self):
        path = self.dir / "wrong.zip"
        path.write_bytes(
            tar(
                {
                    "./run": b"#!/bin/bash\necho \"fatal error: 'coder/z3_math.h' file not found\"\nexit 1\n"
                }
            )
        )
        uid = self.user.run("./run", project=path)
        j = self.run_one(uid)
        self.assertEqual(j["project"]["format"], "tar.gz")
        self.assertEqual(j["failure"]["phase"], "execution")
        self.assertEqual(j["failure"]["code"], "missing_header", j)
        self.assertEqual(j["attempts"][0]["failure"], j["failure"])
        self.assertAlmostEqual(j["inputs_until"] - time.time(), 7 * 86400, delta=5)
        endpoint = "/jobs/" + uid + "/inputs"
        self.rejected(403, self.issue("submit").call, endpoint)
        self.assertEqual(
            base64.b64decode(self.user.call(endpoint)["bundle"]), path.read_bytes()
        )
        copy = self.user.retry(uid)
        with closing(sqlite3.connect(self.dir / "test.db")) as c, c:
            c.execute("UPDATE jobs SET inputs_until=1 WHERE id=?", (uid,))
        self.assertFalse(self.user.status(uid)["replayable"])
        self.rejected(409, self.user.retry, uid)
        self.rejected(409, self.user.call, endpoint)
        self.assertEqual(self.run_one(copy)["failure"]["code"], "missing_header")

    def test_setup(self):
        path = self.dir / "project.tgz"
        path.write_bytes(tar({"requirements.txt": b"# offline\n"}))
        job = self.user.run(
            "echo should-never-run", project=path, tools=["orchard-absent"], retries=1
        )
        status = self.run_one(job)
        self.assertEqual(status["failure"]["phase"], "preparation")
        self.assertEqual(status["failure"]["code"], "missing_tool")
        self.assertNotIn("should-never-run", status["log"])
        job = self.user.run(
            'python -c "import sys;assert sys.prefix!=sys.base_prefix"',
            project=path,
            requirements="requirements.txt",
        )
        status = self.run_one(job)
        self.assertEqual(status["state"], "succeeded", status["log"])
