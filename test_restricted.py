"""Runner mode, scheduling and real macOS child-process checks."""

import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import restricted
import worker
from test_orchard import Coordinator


class Mode(unittest.TestCase):
    def test_failed_probe_never_polls(self):
        client = Mock()
        with patch.object(
            restricted, "preflight", side_effect=ValueError("failed probe")
        ):
            worker.serve(
                {"restricted": True}, client, threading.Event(), threading.Event()
            )
        client.call.assert_not_called()

    def test_no_fallback(self):
        for mode in (True, False):
            policy = {"restricted": mode, "cpu": 1, "ram": 1, "gpu": False}
            job = dict(policy, restricted=not mode, command="true")
            with (
                patch.object(subprocess, "Popen") as proc,
                self.assertRaisesRegex(ValueError, "mode mismatch"),
            ):
                worker.Run(job, policy).execute(None, None, None)
            proc.assert_not_called()

    def test_first_poll_and_inventory(self):
        stop = threading.Event()
        replies = []

        def poll(path, payload):
            replies.append(payload)
            if len(replies) > 1:
                stop.set()
            return {"resources": True, "job": None}

        policy = {"host": "mini", "cpu": 2, "ram": 2, "gpu": True, "restricted": True}
        inventory = {"environments": {"ml": 1}, "datasets": {"public": 1}}
        with (
            patch.object(restricted, "preflight"),
            patch.object(worker, "discover_resources", return_value=inventory),
        ):
            worker.serve(policy, Mock(call=poll), stop, threading.Event(), interval=0)
        self.assertTrue(all(p["restricted"] and not p["gpu"] for p in replies))
        self.assertEqual(replies[1]["environments"], [])
        self.assertEqual(replies[1]["datasets"], ["public"])


class Scheduling(Coordinator):
    def test_no_mixed_dispatch(self):
        agent = self.issue("agent")
        uid = agent.run("true", restricted=True)
        payload = {"cpu": 2, "ram": 4, "host": "mini", "active": {}}
        self.assertIsNone(self.worker.call("/poll", payload)["job"])
        self.assertIn("Restricted", agent.status(uid)["waiting"])
        normal = agent.run("true")
        self.assertEqual(self.worker.call("/poll", payload)["job"]["id"], normal)
        other = self.issue("worker")
        offline = dict(payload, restricted=True)
        job = other.call("/poll", offline)["job"]
        self.assertEqual(job["id"], uid)
        self.assertTrue(job["restricted"])
        other.call(
            "/finish/" + uid,
            {
                "lease": job["lease"],
                "code": 1,
                "phase": "execution",
                "log": "Operation not permitted",
            },
        )
        failure = agent.status(uid)["failure"]
        self.assertEqual(failure["code"], "restricted_access")
        self.assertIn("$ORCHARD_OUTPUT", failure["hint"])
        copy = agent.retry(uid)
        self.assertTrue(agent.status(copy)["restricted"])
        agent.cancel(copy)
        agent.run("true")
        self.assertIsNone(other.call("/poll", offline)["job"])
        for invalid in ({"gpu": True}, {"environment": "ml-v1"}):
            self.rejected(422, agent.call, "/jobs", dict(payload_for_job, **invalid))
            with self.assertRaises(ValueError):
                agent.run("true", restricted=True, **invalid)


payload_for_job = {"cpu": 1, "ram": 1, "command": "true", "restricted": True}


@unittest.skipUnless(
    sys.platform == "darwin" and Path(restricted.LAUNCHER).exists(),
    "requires macOS sandbox-exec",
)
class Offline(unittest.TestCase):
    def test_files_network_and_children(self):
        restricted.preflight()
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            scratch = base / "job"
            scratch.mkdir()
            data = base / "my data"
            data.mkdir()
            (data / "input").write_text("readable")
            outside = base / "outside"
            outside.write_text("hidden")
            (scratch / "link").symlink_to(outside)
            env = {}
            restricted.configure(scratch, env)
            script = """
import pathlib, sys, socket, errno
p = pathlib.Path(sys.argv[1])
assert (p / "input").read_text() == "readable"
for item,mode in (("link","r"),("../outside","r"),("../outside","w"),(p / "input","w")):
    try:
        open(item,mode).close()
    except PermissionError:
        continue
    raise AssertionError(str(item))
try:
    socket.create_connection(("127.0.0.1", 1),timeout=1)
except OSError as exc:
    assert exc.errno in (errno.EPERM, errno.EACCES), exc
else:
    raise AssertionError("unexpected network access")
print("ok")
"""
            (scratch / "check.py").write_text(script)
            result = subprocess.run(
                restricted.wrap(
                    ["/bin/bash", "-c", 'python3 check.py "$1"', "check", str(data)],
                    scratch,
                    str(data),
                ),
                cwd=scratch,
                env=env,
                check=False,
                capture_output=True,
                text=True,
                timeout=12,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "ok")
            self.assertEqual(outside.read_text(), "hidden")
            self.assertEqual((data / "input").read_text(), "readable")

    def test_setup_and_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            out, work = root / "output", root / "work"
            out.mkdir()
            work.mkdir()
            (work / "requirements.txt").write_text("# offline")
            command = """test "$ORCHARD_RESTRICTED" = 1 && python -c 'import sys; assert sys.prefix != sys.base_prefix' && echo done > "$ORCHARD_OUTPUT/result" """
            job = dict(
                payload_for_job,
                bundle="",
                id="123",
                lease="test",
                gpu=False,
                command=command,
                timeout=60,
                requirements="requirements.txt",
            )
            policy = {
                "restricted": True,
                "cpu": 1,
                "ram": 2,
                "gpu": False,
                "path": "/unused",
            }
            run = worker.Run(job, policy)
            with patch.object(restricted, "wrap", wraps=restricted.wrap) as wrapped:
                self.assertEqual(run.execute(work, out, None), 0, run.progress())
            self.assertEqual(wrapped.call_count, 3)
            self.assertEqual((out / "result").read_text(), "done\n")
            self.assertTrue((root / "home").is_dir())
            self.assertTrue((root / "tmp").is_dir())
