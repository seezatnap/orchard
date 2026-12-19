"""Trusted-code runner. Only the polling loop admits new jobs."""

import base64
import hashlib
import http.client
import io
import json
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import projects
import restricted
import telemetry
import transfers
from journal import Journal
from orchard import Client, files, pack

LIBRARY = Path("/opt/orchard" if sys.platform == "linux" else "/Library/Orchard")


def protected(path):
    """Only accept operator-owned directories and regular files, without links."""
    info = path.lstat()
    if (
        info.st_uid != 0
        or info.st_mode & 0o022
        or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
        or os.access(path, os.W_OK)
        or not os.access(path, os.R_OK | (os.X_OK if stat.S_ISDIR(info.st_mode) else 0))
    ):
        raise ValueError(
            "Expected a readable, root-owned, non-writable file or directory"
        )
    return info.st_dev, info.st_ino, info.st_ctime_ns


def resource_stamp(path, kind):
    for parent in reversed(path.parents):
        protected(parent)
    stamp = protected(path)
    if not path.is_dir():
        raise ValueError("Expected a directory")
    if kind == "environments":
        protected(path / "bin")
        for file in ("pyvenv.cfg", "bin/python", "bin/python3"):
            entry = path / file
            protected(entry)
            if not entry.is_file() or (
                file.startswith("bin/") and not os.access(entry, os.X_OK)
            ):
                raise ValueError("Expected a venv with copied Python executables")
    return stamp


def discover_resources():
    """Validate once before connecting. A job can only select a catalog entry."""
    inventory = {"environments": {}, "datasets": {}}
    for kind, catalog in inventory.items():
        folder = LIBRARY / kind
        try:
            for parent in reversed(folder.parents):
                protected(parent)
            protected(folder)
            with os.scandir(folder) as entries:
                for i, entry in enumerate(entries):
                    if i >= 256 or len(catalog) >= projects.RESOURCE_LIMIT:
                        break
                    if not re.fullmatch(projects.RESOURCE_NAME, entry.name):
                        continue
                    path = Path(entry.path)
                    try:
                        stamp = resource_stamp(path, kind)
                        stack = [path]
                        remaining = 100_000
                        while stack:
                            with os.scandir(stack.pop()) as children:
                                for child in children:
                                    remaining -= 1
                                    if remaining < 0:
                                        raise ValueError("Over 100,000 entries")
                                    protected(Path(child.path))
                                    if child.is_dir(follow_symlinks=False):
                                        stack.append(child.path)
                        catalog[entry.name] = (path, stamp)
                    except (OSError, ValueError) as exc:
                        print(f"Skipping {kind}/{entry.name} ({exc})", file=sys.stderr)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            print(f"Skipping {kind} ({exc})", file=sys.stderr)
    return inventory


def use_resources(job, inventory, env):
    projects.check_resources(
        job.get("environment"), job.get("dataset"), job.get("requirements")
    )
    for field in ("environment", "dataset"):
        name = job.get(field)
        if not name:
            continue
        kind = field + "s"
        try:
            path, stamp = inventory[kind][name]
            if resource_stamp(path, kind) != stamp:
                raise ValueError("Resource changed")
        except (OSError, KeyError, ValueError) as exc:
            raise ValueError(
                f"Unavailable worker resource {field} {name}. Check the worker inventory and restart the worker after provisioning."
            ) from exc
        if field == "dataset":
            env["ORCHARD_DATASET"] = str(path)
        else:
            env.update(
                PATH=str(path / "bin") + os.pathsep + env["PATH"],
                VIRTUAL_ENV=str(path),
                PYTHONNOUSERSITE="1",
                PYTHONDONTWRITEBYTECODE="1",
            )


def unpack(blob, folder, limit=128 * 1024**2, check=lambda: None):
    src = (
        blob
        if isinstance(blob, Path)
        else io.BytesIO(base64.b64decode(blob, validate=True))
    )
    projects.inspect_project(src, limit, folder, check)


class Run:
    """One job owns its process, workspace and result delivery until acknowledged."""

    def __init__(self, job, limits):
        self.j = job
        self.limits = limits
        self.stage = "infrastructure"
        self.start = time.monotonic()
        self.log = b""
        self.reason = ""
        self.proc = None
        self.killed_proc = None
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.confirmed = threading.Event()
        self.disowned = threading.Event()
        self.upload_error = ""
        self.cancelled = threading.Event()
        self.execution_timeout = False
        self.phase = ""
        self.log_path = None
        self.metrics = None
        self.journal = None
        self.terminating = False

    def reconcile(self, keep, grace=None):
        if not keep:
            self.disowned.set()
            self.kill("\nLease no longer active")
        elif grace is not None:
            self.terminate(grace)
        self.confirmed.set()

    def wait_for_lease(self, stop):
        """Wait for the polling thread to verify this attempt, outside the command timeout."""
        if not self.j.get("hold_lease"):
            return True
        self.confirmed.clear()
        while not stop.is_set() and not self.disowned.is_set():
            if self.confirmed.wait(0.25):
                return not self.disowned.is_set() and not stop.is_set()
        return False

    def progress(self):
        return {
            "lease": self.j["lease"],
            **({"metrics": self.metrics} if self.metrics else {}),
            "log": (self.log.decode(errors="replace") + self.reason + self.phase)[
                -32768:
            ],
        }

    def read(self, pipe):
        with pipe:
            while True:
                chunk = pipe.read1(16384)
                if self.journal:
                    self.journal.append(chunk)
                if not chunk:
                    return
                self.log = (self.log + chunk)[-32768:]

    def terminate(self, grace):
        if grace <= 0:
            self.kill("\nForce stopped")
            return
        with self.lock:
            if self.terminating or self.cancelled.is_set():
                return
            self.terminating = True
            self.reason = "\nGraceful stop requested"
            self.cancelled.set()
            if self.proc:
                try:
                    os.killpg(self.proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    return
                timer = threading.Timer(
                    grace, self.kill, args=("\nGrace period expired",)
                )
                timer.daemon = True
                timer.start()

    def _kill_group(self):
        if self.proc and self.proc is not self.killed_proc:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.killed_proc = self.proc
            except ProcessLookupError:
                pass

    def kill(self, reason):
        self.cancelled.set()
        # Serialize cancellation with launch, including while unpacking a project.
        with self.lock:
            if not self.reason:
                self.reason = reason
            self._kill_group()

    def check(self):
        if self.cancelled.is_set():
            raise ValueError("Transfer cancelled")

    def reconnect_input(self):
        """Wait for a fresh lease handshake without extending the job timeout."""
        if not self.j.get("hold_lease"):
            return
        deadline = self.start + self.j["timeout"]
        self.confirmed.clear()
        while True:
            self.check()
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("Timed out reconnecting during input download")
            if self.confirmed.wait(min(0.25, left)):
                self.check()
                return

    def stage_artifact(self, scratch, client):
        j = self.j
        info = j["artifact_info"]
        dest = scratch / "input-artifact"
        self.stage = "infrastructure"
        self.phase = "\nDownloading and verifying R2 input artifact"
        if info["size"] > j["storage"]["file_limit"]:
            raise ValueError(
                "Input artifact exceeds the current R2 file limit. Choose a smaller file."
            )
        if info["size"] + 1024**3 > shutil.disk_usage(scratch).free:
            raise ValueError(
                "Input artifact exceeds available scratch space. Choose a smaller file or free disk space on the worker."
            )

        def sign():
            link = client.call(
                "/jobs/" + j["id"] + "/input-artifact", {"lease": j["lease"]}
            )
            if not info["sha256"] or any(
                link[key] != info[key] for key in ("sha256", "size")
            ):
                raise ValueError("R2 input metadata changed")
            return link

        try:
            with dest.open("xb") as sink:
                transfers.download(
                    client, sign, sink, self.check, reconnect=self.reconnect_input
                )
        except (OSError, ValueError, http.client.HTTPException) as exc:
            # Network errors may include a private signed URL.
            reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            raise ValueError(
                f"Input artifact download or verification failed ({reason}). Check the retained R2 file before retrying."
            ) from exc
        dest.chmod(0o400)
        self.phase = ""
        return str(dest)

    def download_bundle(self, client, archive):
        """Stream on the job thread, using the launcher's coordinator transport."""
        self.phase = "\nDownloading inline project"
        deadline = self.start + self.j["timeout"]

        def check():
            self.check()
            if time.monotonic() >= deadline:
                raise ValueError("Timed out downloading inline project")

        request = urllib.request.Request(
            client.url + "/jobs/" + self.j["id"] + "/bundle",
            json.dumps({"lease": self.j["lease"]}).encode(),
            {
                "Authorization": "Bearer " + client.key,
                "Content-Type": "application/json",
            },
        )

        def fetch():
            with client.http.open(
                request, timeout=min(15, max(1, deadline - time.monotonic()))
            ) as response:
                size = int(response.headers.get("Content-Length", "0"))
                if not 0 < size <= projects.INLINE_ARCHIVE:
                    raise ValueError("Invalid inline project length")
                digest = hashlib.sha256()
                with archive.open("wb") as sink:
                    while sink.tell() < size:
                        check()
                        chunk = response.read1(min(projects.CHUNK, size - sink.tell()))
                        if not chunk:
                            raise OSError("Incomplete inline project")
                        sink.write(chunk)
                        digest.update(chunk)
                        self.phase = (
                            f"\nDownloading inline project · {sink.tell()}/{size} bytes"
                        )
                if digest.hexdigest() != response.headers.get("X-Orchard-SHA256"):
                    raise ValueError("Inline project checksum mismatch")
                check()

        try:
            transfers.retry(fetch, check, self.reconnect_input)
        except (OSError, http.client.HTTPException) as exc:
            raise ValueError(
                f"Inline project download failed ({type(exc).__name__}). Check the worker connection and lease."
            ) from exc

    def execute(self, work, out, client):
        j, policy = self.j, self.limits
        if not (
            1 <= j["cpu"] <= policy["cpu"]
            and 1 <= j["ram"] <= policy["ram"]
            and (not j["gpu"] or policy["gpu"])
        ):
            raise ValueError("Outside local policy")
        if bool(j.get("restricted")) != bool(policy.get("restricted")):
            raise ValueError(
                "Worker mode mismatch. Check the target and Restricted setting."
            )
        if policy.get("restricted") and (j["gpu"] or j.get("environment")):
            raise ValueError(
                "Restricted workers only accept CPU jobs without prebuilt environments."
            )
        bundle = j.pop("bundle")
        if j.get("deferred_bundle"):
            archive = work.parent / "inline.archive"
            self.download_bundle(client, archive)
            self.stage = "preparation"
            unpack(archive, work, check=self.check)
            archive.unlink()
            self.phase = ""
        elif j.get("source"):
            self.phase = "\nDownloading project"
            archive = work.parent / "project.zip"

            def sign():
                link = client.call(
                    "/jobs/" + j["id"] + "/source", {"lease": j["lease"]}
                )
                if (
                    link["size"] > j["storage"]["file_limit"]
                    or link["size"] + 1024**3 > shutil.disk_usage(work).free
                ):
                    raise ValueError(
                        "Project exceeds file limit or available scratch space"
                    )
                return link

            with archive.open("wb") as sink:
                transfers.download(
                    client, sign, sink, self.check, reconnect=self.reconnect_input
                )
            self.stage = "preparation"
            unpack(archive, work, j["storage"]["file_limit"], self.check)
            archive.unlink()
            self.phase = ""
        elif bundle:
            self.stage = "preparation"
            unpack(bundle, work, check=self.check)
        env = {
            "HOME": str(Path.home()),
            "PATH": policy["path"],
            "LANG": "en_US.UTF-8",
            "ORCHARD_OUTPUT": str(out),
            "ORCHARD_JOB_ID": j["id"],
            "ORCHARD_ATTEMPT": str(j.get("attempt", 1)),
            "ORCHARD_CPU": str(j["cpu"]),
            "ORCHARD_RAM": str(j["ram"]),
            "ORCHARD_RAM_GIB": str(j["ram"]),
            "ORCHARD_GPU": str(int(j["gpu"])),
            "PYTHONUNBUFFERED": "1",
        }
        if j.get("input_artifact"):
            env["ORCHARD_INPUT_ARTIFACT"] = self.stage_artifact(work.parent, client)
        if policy.get("private_home"):
            for variable, name in (("HOME", "home"), ("TMPDIR", "tmp")):
                path = work.parent / name
                path.mkdir(mode=0o700)
                env[variable] = str(path)
            env["LANG"] = "C.UTF-8"
        for name in (
            "OMP_NUM_THREADS",
            "OPENBLAS_NUM_THREADS",
            "MKL_NUM_THREADS",
            "VECLIB_MAXIMUM_THREADS",
        ):
            env[name] = str(j["cpu"])
        self.stage = "preparation"
        if policy.get("restricted"):
            restricted.configure(work.parent, env)
        use_resources(j, policy.get("inventory", {}), env)
        for tool in j.get("tools", []) + (["python3"] if j.get("requirements") else []):
            if not shutil.which(tool, path=env["PATH"]):
                raise ValueError(f"{tool}: command not found on worker PATH")
        if j.get("requirements"):
            self.phase = "\nCreating Python environment"
            venv = work.parent / "venv"
            code = self.launch(["python3", "-I", "-m", "venv", str(venv)], work, env)
            if code:
                self.reason += "\nCould not create a Python virtual environment. Check python3 and venv on the worker."
                return code
            env.update(
                PATH=str(venv / "bin") + os.pathsep + env["PATH"],
                VIRTUAL_ENV=str(venv),
                PYTHONNOUSERSITE="1",
            )
            self.phase = "\nInstalling Python requirements"
            code = self.launch(
                [
                    str(venv / "bin/python"),
                    "-I",
                    "-m",
                    "pip",
                    "install",
                    "--no-input",
                    *(["--no-index"] if policy.get("restricted") else []),
                    "--disable-pip-version-check",
                    "-r",
                    j["requirements"],
                ],
                work,
                env,
            )
            self.phase = ""
            if code:
                self.reason += (
                    "\nFailed to install "
                    + j["requirements"]
                    + (
                        ". Restricted mode needs local wheels for all dependencies."
                        if policy.get("restricted")
                        else ". Check dependency versions and package index access."
                    )
                )
                return code
        self.stage = "execution"
        return self.launch(["/bin/bash", "-c", j["command"]], work, env)

    def launch(self, argv, work, env):
        with self.lock:
            if self.reason:
                return 1
            remaining = self.j["timeout"] - (time.monotonic() - self.start)
            if remaining <= 0:
                raise TimeoutError("Timed out during preparation")
            if self.limits.get("restricted"):
                argv = restricted.wrap(argv, work.parent, env.get("ORCHARD_DATASET"))
            self.proc = subprocess.Popen(
                argv,
                cwd=work,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        reader = threading.Thread(
            target=self.read, args=(self.proc.stdout,), daemon=True
        )
        try:
            reader.start()
            try:
                self.proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                # The finally block kills and reaps the group. Only an external
                # stop or a setup timeout should suppress output collection.
                if self.stage == "execution":
                    self.execution_timeout = True
                    self.phase = "\nTimed out. Collecting partial output."
                else:
                    self.kill("\nTimed out")
        finally:
            with self.lock:
                self._kill_group()
                code = self.proc.wait()
                self.proc = None
            if reader.ident:
                reader.join(0.5)
        return code or int(self.execution_timeout or bool(self.reason))

    def publish(self, client, out, uploads, stop):
        # Save checkpoints first. A broken log archive or a single bad file
        # must not prevent independent files from reaching durable storage.
        errors = []
        limits = self.j["storage"]
        pending = []
        if not self.cancelled.is_set():
            try:
                pending = [
                    (f, f.relative_to(out).as_posix(), "artifact")
                    for f in files(out, False, limits["job_limit"])
                ]
            except (OSError, ValueError) as exc:
                errors.append(f"Output inventory failed: {exc}")
        if self.log_path.exists() and self.log_path.stat().st_size:
            pending.append((self.log_path, "console.jsonl", "log"))

        for path, name, kind in pending:
            if stop.is_set():
                break
            if self.cancelled.is_set() and kind != "log":
                continue

            def progress(done, total, label=name):
                self.phase = f"\nUploading {label} · {done}/{total} bytes"

            def check(kind=kind):
                if stop.is_set():
                    raise ValueError("Worker stopped")
                if kind != "log":
                    self.check()

            def reconnect():
                if not self.wait_for_lease(stop):
                    raise ValueError("Worker stopped or lease no longer active")

            try:
                size = path.stat().st_size
                if size > limits["file_limit"]:
                    raise ValueError(
                        f"{size} bytes exceeds the {limits['file_limit']} byte per-file limit"
                    )
                progress(0, size)
                with uploads:
                    transfers.upload(
                        client,
                        path,
                        name,
                        kind,
                        self.j,
                        check,
                        progress,
                        reconnect=reconnect,
                    )
            except (
                OSError,
                http.client.HTTPException,
                ValueError,
                RuntimeError,
            ) as exc:
                stage = getattr(exc, "upload_stage", "transfer")
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()
                    detail = f"HTTP {exc.code} · {getattr(exc, 'detail', exc.reason)}"
                elif isinstance(exc, ValueError):
                    detail = str(exc)
                else:
                    detail = type(exc).__name__
                errors.append(
                    f"R2 upload failed for {name} during {stage} ({detail[:256]})"
                )
                if isinstance(exc, urllib.error.HTTPError) and (
                    exc.code == 401
                    or (
                        exc.code == 409
                        and getattr(exc, "detail", "") == "Inactive job lease"
                    )
                ):
                    break
        self.phase = ""
        if errors:
            summary = "\n".join(errors[:5])
            if len(errors) > 5:
                summary += f"\n{len(errors) - 5} more upload failures"
            raise ValueError(summary)

    def run(self, client, stop, uploads, reports):
        code, result = 1, None
        failed = False
        try:
            with tempfile.TemporaryDirectory(prefix="orchard-") as tmp:
                parent = Path(tmp).resolve()
                scratch = parent / "scratch"
                scratch.mkdir()
                work, out = scratch / "work", scratch / "output"
                work.mkdir()
                out.mkdir()
                remote = self.j.get("storage", {}).get("backend") == "r2"
                self.log_path = parent / "console.jsonl"
                if self.j.get("observations"):
                    self.journal = Journal(
                        self.log_path,
                        client,
                        self.j,
                        reconnect=(lambda: self.wait_for_lease(stop))
                        if self.j.get("hold_lease")
                        else None,
                    )
                try:
                    code = self.execute(work, out, client)
                    failed = bool(
                        code
                        and not self.reason
                        and not self.execution_timeout
                        and self.stage == "execution"
                    )
                finally:
                    if self.journal and not self.journal.close():
                        self.reason += "\nConsole index incomplete or truncated"
                try:
                    if remote:
                        self.publish(client, out, uploads, stop)
                    if self.cancelled.is_set() or stop.is_set():
                        code = code or 1
                    elif not remote:
                        result = pack(out) or None
                except (OSError, ValueError, RuntimeError, zipfile.LargeZipFile) as e:
                    if not code:
                        self.stage = "infrastructure"
                    self.reason += "\nOutput error: " + str(e)
                    code = code or 1
        except Exception as e:  # noqa: BLE001 - a bad project must finish as a failed job
            if isinstance(e, OSError) and not isinstance(e, TimeoutError):
                self.stage = "infrastructure"
            self.reason += "\n" + str(e)
            code = code or 1
        if self.execution_timeout:
            # Older coordinators look for this marker at the end of the log.
            # Keep it after any upload error and never retry a timed-out job.
            self.reason += "\nTimed out. Saved output may be incomplete."
        self.phase = ""
        try:
            self.deliver(
                client,
                stop,
                reports,
                dict(
                    self.progress(),
                    code=code,
                    result=result,
                    command_failed=failed,
                    **({"phase": self.stage} if self.j.get("diagnostics") else {}),
                ),
            )
        finally:
            self.done.set()

    def deliver(self, client, stop, reports, payload):
        delay = 1
        while not stop.is_set():
            try:
                with reports:
                    if stop.is_set():
                        return
                    client.call("/finish/" + self.j["id"], payload)
                return
            except urllib.error.HTTPError as e:
                e.close()
                if e.code == 409:  # Already accepted, or the lease expired.
                    return
                if e.code in (401, 403):
                    stop.set()
                    return
                if e.code in (413, 422) and payload["result"]:
                    self.reason += "\nCoordinator rejected output ZIP"
                    if self.execution_timeout:
                        self.reason += "\nTimed out. Partial output could not be saved."
                        payload = dict(payload, **self.progress(), result=None)
                    else:
                        payload = dict(self.progress(), code=1, result=None)
                    continue
                if 400 <= e.code < 500 and e.code not in (408, 429):
                    # Stop renewing this lease after a permanent rejection.
                    print(
                        f"Result rejected for {self.j['id']} (HTTP {e.code})",
                        flush=True,
                    )
                    return
                self.upload_error = str(e)
            except (OSError, ValueError, http.client.HTTPException) as e:
                self.upload_error = str(e)
            if not self.wait_for_lease(stop):
                return
            stop.wait(delay)
            delay = min(30, delay * 2)


WORKER_VERSION = "0.6.29"


def load_engine(request, directory):
    """Import a verified worker archive while idle. Keep the host transport and control pipe."""
    import importlib

    import upgrade

    release = request["version"]
    if upgrade.version(release) <= upgrade.version(WORKER_VERSION):
        raise ValueError("Expected a newer worker")
    pin = request["digest"]
    if not re.fullmatch("[a-f0-9]{64}", pin):
        raise ValueError("Missing release checksum")
    archive = upgrade.download("linux", release, directory, pin)
    modules = (
        "worker",
        "projects",
        "orchard",
        "journal",
        "telemetry",
        "transfers",
        "restricted",
        "memory_watch",
        "upgrade",
    )
    with zipfile.ZipFile(archive) as z:
        if not all(name + ".py" in z.namelist() for name in modules) or z.testzip():
            raise ValueError("Invalid engine bundle")
    # Only the worker process imports this bundle. Never write into the signed
    # app, root-owned Linux installation, or an executable shared with jobs.
    previous = {name: sys.modules.pop(name, None) for name in modules}
    sys.path.insert(0, str(archive))
    try:
        engine = importlib.import_module("worker")
        if engine.WORKER_VERSION != release or not callable(engine.session):
            raise ValueError("Incompatible worker engine")
        return engine
    finally:
        sys.path.remove(str(archive))
        for name, old in previous.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old


def serve(policy, client, stop, paused, interval=2, draining=None):
    run_session = session
    failed = ""
    active_archive = None
    try:
        while not stop.is_set():
            request = run_session(
                policy, client, stop, paused, interval, draining, failed
            )
            if not request or stop.is_set():
                break
            print("Updating worker engine", flush=True)
            candidate = None
            try:
                candidate = tempfile.TemporaryDirectory()
                engine = load_engine(request, Path(candidate.name))
            except Exception as exc:  # noqa: BLE001 - reject a broken engine and keep serving
                if candidate:
                    candidate.cleanup()
                failed = request.get("version", "")
                print(
                    f"Update failed ({type(exc).__name__}). Check release and GitHub connectivity.",
                    flush=True,
                )
            else:
                run_session = engine.session
                if active_archive:
                    active_archive.cleanup()
                active_archive = candidate
                failed = ""
    finally:
        stop.set()
        if active_archive:
            active_archive.cleanup()


LEASE_WATCHDOG_SECONDS = 60
RENEW_AFTER_SECONDS = 8


def session(policy, client, stop, paused, interval, draining, failed):
    # Keep the same engine (including a queued upgrade) and operator controls.
    # Only a lease watchdog timeout may automatically reconnect.
    while not stop.is_set():
        expired = threading.Event()
        result = _connected(
            policy, client, stop, paused, interval, draining, failed, expired
        )
        if not expired.is_set() or stop.is_set() or (draining and draining.is_set()):
            return result
        print(
            "Connection error: Lease watchdog expired. Reconnecting without replaying jobs.",
            flush=True,
        )
        stop.wait(interval)


def _connected(policy, client, shutdown, paused, interval, draining, failed, expired):
    stop = threading.Event()
    finished = threading.Event()
    managed = (
        not policy.get("restricted")
        and os.geteuid() != 0
        and os.environ.get("ORCHARD_WORKER_UPDATES", "1") != "0"
    )
    running = {}
    offline = policy.get("restricted", False)
    if offline:
        try:
            restricted.preflight()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"Connection error: Restricted mode unavailable. {exc}", flush=True)
            return
        policy = dict(policy, gpu=False)
    inventory = discover_resources()
    if offline:
        inventory["environments"] = {}
    capabilities = {}
    # Negotiate before accepting *any* work, even on the first poll after
    # startup or an engine switch. Older servers reject unknown body fields.
    negotiating = True
    drain_status = False
    uploads = threading.BoundedSemaphore(2)
    reports = threading.BoundedSemaphore(2)
    last = time.monotonic()
    compact = False
    acknowledged = {}

    def renew_if_stalled():
        nonlocal last
        while not finished.wait(0.5):
            now = time.monotonic()
            if not compact or not running or now - last < RENEW_AFTER_SECONDS:
                continue
            active = {k: r for k, r in list(running.items()) if not r.done.is_set()}
            if not active or shutdown.is_set() or stop.is_set():
                continue
            try:
                reply = client.call(
                    "/renew", {"active": {k: r.j["lease"] for k, r in active.items()}}
                )
                if finished.is_set() or stop.is_set():
                    return
                for uid, run in active.items():
                    run.reconcile(uid in reply["keep"], reply["terminate"].get(uid))
                if all(uid in reply["keep"] for uid in active):
                    last = max(last, now)
            except (OSError, ValueError, http.client.HTTPException, KeyError) as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()
                finished.wait(2)

    def guard():
        waiting = False
        while not finished.wait(0.25):
            if shutdown.is_set() or stop.is_set():
                break
            if running and time.monotonic() - last > LEASE_WATCHDOG_SECONDS:
                attempts = list(running.values())
                if any(r.j.get("hold_lease") for r in attempts):
                    if not waiting:
                        print(
                            "Connection error: Waiting for coordinator. Holding active jobs and results.",
                            flush=True,
                        )
                    waiting = True
                    for run in attempts:
                        if not run.j.get("hold_lease"):
                            run.kill("\nDisconnected")
                    continue
                expired.set()
                break
            waiting = False
        else:
            return
        stop.set()
        for run in list(running.values()):
            run.kill("\nDisconnected")

    threading.Thread(
        target=telemetry.observe, args=(running, finished), daemon=True
    ).start()
    threading.Thread(target=guard, daemon=True).start()
    threading.Thread(target=renew_if_stalled, daemon=True).start()
    try:
        while not shutdown.is_set() and not stop.is_set():
            final_poll = False
            try:
                for uid, run in list(running.items()):
                    if run.done.is_set():
                        del running[uid]
                draining_now = draining is not None and draining.is_set()
                final_poll = draining_now and not running
                if final_poll and not drain_status:
                    break
                payload = {k: policy[k] for k in ("cpu", "ram", "gpu", "host")}
                if draining_now and drain_status:
                    payload["drain"] = "disconnected" if final_poll else "draining"
                # Always send the mode on the first poll. Older coordinators
                # reject this field and must never assign native work here.
                if offline:
                    payload["restricted"] = True
                active = {k: r.progress() for k, r in running.items()}
                tails = {k: p["log"] for k, p in active.items()}
                if compact:
                    for k, p in active.items():
                        if acknowledged.get(k) == tails[k]:
                            del p["log"]
                reply = client.call(
                    "/poll",
                    dict(
                        payload,
                        active=active,
                        paused=negotiating or paused.is_set() or draining_now,
                        r2=True,
                        observations=True,
                        **capabilities,
                    ),
                )
                if final_poll or stop.is_set() or shutdown.is_set():
                    break
                drain_status = reply.get("drain_status", False)
                compact = reply.get("compact_heartbeats", False)
                acknowledged = (
                    {k: tails[k] for k in reply["keep"] if k in tails}
                    if compact
                    else {}
                )
                negotiating = False
                capabilities = {"projects": True} if reply.get("projects") else {}
                if reply.get("hold_lease"):
                    capabilities["hold_lease"] = True
                    if reply.get("recover_inputs"):
                        capabilities["recover_inputs"] = True
                if reply.get("deferred_bundles"):
                    capabilities["deferred_bundles"] = True
                if reply.get("artifact_inputs"):
                    capabilities["artifact_inputs"] = True
                if reply.get("worker_versions"):
                    capabilities.update(
                        worker_version=WORKER_VERSION,
                        managed_updates=managed,
                        update_failed=failed,
                    )
                if reply.get("worker_platform"):
                    capabilities.update(
                        platform="macos" if sys.platform == "darwin" else sys.platform,
                        arch=platform.machine().lower(),
                    )
                if reply.get("resources"):
                    capabilities.update(
                        {kind: sorted(entries) for kind, entries in inventory.items()}
                    )
                last = time.monotonic()
                for uid, run in running.items():
                    run.reconcile(
                        uid in reply["keep"], reply.get("terminate", {}).get(uid)
                    )
                j = reply["job"]
                update = reply.get("update")
                if (
                    managed
                    and update
                    and not running
                    and not j
                    and not draining_now
                    and reply.get("worker_versions")
                ):
                    return update
                if j:
                    limits = dict(policy, inventory=inventory)
                    for r in running.values():
                        if r.done.is_set() or r.j["id"] not in reply["keep"]:
                            continue
                        limits["cpu"] -= r.j["cpu"]
                        limits["ram"] -= r.j["ram"]
                        if r.j["gpu"]:
                            limits["gpu"] = False
                    run = running[j["id"]] = Run(j, limits)
                    threading.Thread(
                        target=run.run,
                        args=(client, stop, uploads, reports),
                        daemon=True,
                    ).start()
                count = sum(not r.done.is_set() for r in running.values())
                retrying = sum(
                    bool(r.upload_error) and not r.done.is_set()
                    for r in running.values()
                )
                status = "Paused" if paused.is_set() else "Connected"
                if offline:
                    status += " · Restricted"
                if draining is not None and draining.is_set():
                    status = "Draining"
                print(
                    f"{status} · {count} active"
                    + (f" · {retrying} retrying upload" if retrying else ""),
                    flush=True,
                )
            except (OSError, ValueError, http.client.HTTPException, KeyError) as e:
                acknowledged.clear()
                if isinstance(e, urllib.error.HTTPError) and e.code == 422:
                    compact = False
                print("Connection error: " + str(e), flush=True)
                if final_poll:
                    if isinstance(e, urllib.error.HTTPError):
                        e.close()
                    break
                if isinstance(e, urllib.error.HTTPError):
                    if e.code == 422 and offline:
                        e.close()
                        print(
                            "Connection error: Restricted mode requires a 0.6.5+ coordinator. Check the worker configuration.",
                            flush=True,
                        )
                        break
                    if e.code == 422:
                        capabilities = {}
                        negotiating = True
                    e.close()
                    if e.code in (401, 403):
                        break
            stop.wait(interval)
    finally:
        stop.set()
        finished.set()
        for run in running.values():
            run.kill("\nStopped")
        deadline = time.monotonic() + 2
        for run in running.values():
            run.done.wait(max(0, deadline - time.monotonic()))


def main():
    policy = json.loads(sys.stdin.readline())
    client = Client(policy.pop("url"), policy.pop("key"))
    policy.setdefault(
        "path", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    )
    stop = threading.Event()
    paused = threading.Event()
    draining = threading.Event()

    def control():
        for line in sys.stdin:
            if line.strip() == "pause":
                paused.set()
            elif line.strip() == "drain":
                paused.set()
                draining.set()
            elif line.strip() == "resume":
                draining.clear()
                paused.clear()
            else:
                break
        stop.set()

    threading.Thread(target=control, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    serve(policy, client, stop, paused, draining=draining)


if __name__ == "__main__":
    main()
