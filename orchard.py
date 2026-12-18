"""Python client and command line tool. Standard library only."""

import argparse
import asyncio
import base64
import http.client
import io
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from contextlib import contextmanager
from pathlib import Path

import memory_watch
import projects
import transfers

RAM_HELP = "Scheduling reservation in GiB. Orchard warns on excess usage and leaves the job running."
FLEET_RETRY_DELAYS = (0.5, 1.5)
TRANSIENT_HTTP = (500, 502, 503, 504)
JOB_READ_DELAYS = (0.5, 1.5, 3.0)
TRANSIENT_READ_ERRORS = (
    ConnectionError,
    TimeoutError,
    urllib.error.URLError,
    http.client.IncompleteRead,
)


def retry_read(exc, delays, *, fallback=None):
    delay = next(delays, fallback)
    if delay is None:
        return False
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code not in TRANSIENT_HTTP or (exc.headers or {}).get("Retry-After"):
            return False
        exc.close()
    time.sleep(delay)
    return True


def queue_message(job):
    reason = job.get("waiting")
    if job.get("queue_position"):
        return f"Queue {job['queue_position']} of {job['queue_size']} · {reason}"
    return reason


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class ArtifactDownloadError(ConnectionError):
    """An interrupted result transfer can be retried without running the job again."""

    code = "artifact_download_failed"

    def __init__(self, uid, oid, reason):
        self.job_id = uid
        self.file_id = oid
        self.hint = (
            f"Check connectivity and retention with orchard-agent files {uid}. "
            "Retry the download using the same job ID. No new job is needed."
        )
        super().__init__(f"Could not download R2 file {oid} from job {uid} ({reason}).")


class OrchardError(urllib.error.HTTPError):
    """HTTP-compatible exception with a stable kind and structured detail."""

    def __init__(self, error, *, fleet_unavailable=False):
        with error:
            raw = error.read()
        try:
            body = json.loads(raw)
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        self.detail = body.get("detail", error.reason)
        self.problem = body.get("error")
        if not isinstance(self.problem, dict):
            self.problem = {}
        if fleet_unavailable and not (
            self.problem.get("code") and self.problem.get("message")
        ):
            self.problem = {
                "code": "fleet_unavailable",
                "phase": "infrastructure",
                "status": error.code,
                "message": f"GET /fleet returned HTTP {error.code}.",
                "hint": "Check the coordinator and its proxy, then retry the fleet request.",
            }
        self.kind = self.problem.get("code", "request_failed")
        self.hint = self.problem.get("hint", "")
        self.message = self.problem.get("message") or str(self.detail)
        super().__init__(
            error.url, error.code, error.reason, error.headers, io.BytesIO(raw)
        )

    def __str__(self):
        return f"Orchard {self.code} ({self.kind}) · {self.message} {self.hint}".strip()


class Client:
    def __init__(self, url=None, key=None):
        self.url = (url or os.environ["ORCHARD_URL"]).rstrip("/")
        parsed = urllib.parse.urlsplit(self.url)
        if (
            not parsed.hostname
            or parsed.query
            or parsed.fragment
            or parsed.username
            or not (
                parsed.scheme == "https"
                or (
                    parsed.scheme == "http"
                    and parsed.hostname in ("localhost", "127.0.0.1", "::1")
                )
            )
        ):
            raise ValueError("Use HTTPS or HTTP on localhost")
        self.key = key or os.environ["ORCHARD_KEY"]
        self.http = urllib.request.build_opener(NoRedirect)

    def call(self, path, data=None, raw=False, method=None):
        req = urllib.request.Request(
            self.url + path,
            None if data is None else json.dumps(data).encode(),
            {"Authorization": "Bearer " + self.key, "Content-Type": "application/json"},
            method=method,
        )
        route = path.partition("?")[0]
        timeout = (
            None
            if route.endswith("/wait")
            else 1800
            if path == "/jobs" or path.endswith(("/retry", "/complete"))
            else 90
            if path.endswith(("/uploads", "/sources"))
            else 15
        )
        # A poll can assign work even if the reply never arrives. Only fleet
        # snapshots get automatic retries here, including interrupted bodies.
        fleet = route == "/fleet" and req.get_method() == "GET" and data is None
        delays = iter(FLEET_RETRY_DELAYS)
        while True:
            try:
                with self.http.open(req, timeout=timeout) as r:
                    return r.read() if raw else json.load(r)
            except TRANSIENT_READ_ERRORS as exc:
                if fleet and retry_read(exc, delays):
                    continue
                if isinstance(exc, urllib.error.HTTPError):
                    raise OrchardError(
                        exc, fleet_unavailable=fleet and exc.code in TRANSIENT_HTTP
                    ) from exc
                raise

    def run(
        self,
        command,
        cpu=1,
        ram=2,
        gpu=False,
        project=None,
        name="Experiment",
        target="",
        timeout=None,
        keep_project=False,
        priority=0,
        retries=0,
        backoff=5,
        tags=None,
        requirements="",
        tools=None,
        required=None,
        environment="",
        dataset="",
        restricted=False,
        source="",
        input_artifact="",
        sensitive=None,
    ):
        if timeout is not None and not 1 <= timeout <= 604800:
            raise ValueError(
                "Set timeout to 1–604800 seconds per attempt, including setup."
            )
        if source and project:
            raise ValueError("Choose source or project, not both.")
        if restricted and (gpu or environment):
            raise ValueError(
                "Restricted jobs require CPU and no prebuilt environment. Remove gpu and environment."
            )
        projects.check_resources(environment, dataset, requirements)
        project_args = {}
        if sensitive is not None:
            if not isinstance(sensitive, bool):
                raise ValueError("sensitive must be True or False.")
            project_args["sensitive"] = sensitive
        limits = None
        if input_artifact:
            if not re.fullmatch("[0-9a-f]{32}", input_artifact):
                raise ValueError(
                    "Use the 32-character file ID from orchard-agent files JOB_ID, excluding logs."
                )
            limits = self.call("/storage")
            if not limits.get("artifact_inputs"):
                raise ValueError(
                    "Input artifacts require an R2 coordinator and worker running Orchard 0.6.12 or newer."
                )
            project_args["input_artifact"] = input_artifact
        if source:
            project_args["source"] = source
        if restricted:
            project_args["restricted"] = True
        if environment:
            project_args["environment"] = environment
        if dataset:
            project_args["dataset"] = dataset
        if requirements:
            project_args["requirements"] = requirements
        if tools:
            project_args["tools"] = tools
        if required:
            project_args["required"] = required
        if project:
            limits = limits or self.call("/storage")
            with tempfile.TemporaryDirectory(prefix="orchard-project-") as tmp:
                archive = Path(project)
                limit = limits.get("file_limit", projects.INLINE)
                if archive.is_symlink():
                    raise ValueError(
                        "Choose a regular project archive or directory, not a symlink."
                    )
                if archive.is_dir():
                    archive = Path(tmp) / "project.zip"
                    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
                        for f in files(Path(project), True, limit):
                            z.write(f, f.relative_to(project))
                else:
                    projects.check_input(archive.name)
                projects.check_archive_size(archive.stat().st_size, limits)
                metadata = projects.inspect_project(
                    archive,
                    limit,
                    required=list(required or [])
                    + ([requirements] if requirements else []),
                )
                if limits["backend"] == "r2":
                    project_args["source"] = transfers.upload(
                        self,
                        archive,
                        "project." + metadata["format"],
                        "source",
                        match_source=limits.get("source_digest_lookup", False),
                    )
                else:
                    with archive.open("rb") as src:
                        data = src.read(projects.INLINE_ARCHIVE + 1)
                    projects.check_archive_size(len(data), limits)
                    project_args["bundle"] = base64.b64encode(data).decode()
        return self.call(
            "/jobs",
            dict(
                command=command,
                cpu=cpu,
                ram=ram,
                gpu=gpu,
                name=name,
                target=target,
                **({"timeout": timeout} if timeout is not None else {}),
                **({"keep_project": True} if keep_project else {}),
                **({"priority": priority} if priority else {}),
                **({"retries": retries, "backoff": backoff} if retries else {}),
                **({"tags": tags} if tags else {}),
                **project_args,
            ),
        )["id"]

    def upload_source(self, archive, *, reuse_hours=24):
        """Upload a ZIP or tar.gz once. Use the returned ID as source= on new jobs."""
        limits = self.call("/storage")
        if not limits.get("source_reuse"):
            raise ValueError(
                "Reusable sources require an R2 coordinator running Orchard 0.6.6 or newer."
            )
        archive = Path(archive)
        if archive.is_symlink() or not archive.is_file():
            raise ValueError("Choose a regular project archive.")
        projects.check_input(archive.name)
        projects.check_archive_size(archive.stat().st_size, limits)
        projects.inspect_project(archive, limits["file_limit"])
        return transfers.upload(
            self,
            archive,
            archive.name,
            "source",
            reuse_hours=reuse_hours,
            match_source=limits.get("source_digest_lookup", False),
        )

    def sources(self, offset=0):
        return self.call("/sources?offset=" + str(offset))

    def resize(self, uid, *, cpu=None, ram=None, timeout=None):
        return self.call(
            "/jobs/" + uid + "/resources",
            {
                key: value
                for key, value in (("cpu", cpu), ("ram", ram), ("timeout", timeout))
                if value is not None
            },
        )

    def fleet(self, *, compact=False):
        return self.call("/fleet?compact=true" if compact else "/fleet")

    def _job_read(self, path):
        # Retry the complete GET, including socket errors reading the body.
        # Individual signed links and
        # streaming waits already have their own retry budgets.
        delays = iter(JOB_READ_DELAYS)
        while True:
            try:
                return self.call(path)
            except TRANSIENT_READ_ERRORS as exc:
                if not retry_read(exc, delays):
                    raise

    def status(self, uid):
        return self._job_read("/jobs/" + uid)

    def cancel(self, uid, grace=0):
        return self.call("/jobs/" + uid + "/cancel", {"grace": grace} if grace else {})

    def priority(self, uid, value):
        return self.call("/jobs/" + uid + "/priority", {"priority": value})

    def jobs(self, **filters):
        return self.call("/jobs?" + urllib.parse.urlencode(filters))

    def job(self, uid):
        return Job(uid, self)

    def submit(self, *args, **kwargs):
        return self.job(self.run(*args, **kwargs))

    def artifacts(self, uid, attempt=0, *, signed=False):
        return self._job_read(
            f"/jobs/{uid}/files?attempt={attempt}" + ("&signed=true" if signed else "")
        )

    def metrics(self, uid, **options):
        return self._job_read(f"/jobs/{uid}/metrics?" + urllib.parse.urlencode(options))

    def log_page(self, uid, **options):
        return self._job_read(f"/jobs/{uid}/logs?" + urllib.parse.urlencode(options))

    def logs(self, uid, after=0, follow=False, **filters):
        filters.setdefault("records_only", True)
        while True:
            page = self.log_page(uid, after=after, **filters)
            yield from page["records"]
            after = page["next"]
            if not page["more"]:
                if page["done"] or not follow:
                    return
                time.sleep(1)

    def webhook(self):
        return self.call("/webhook")

    def configure_webhook(self, url, secret):
        return self.call("/webhook", {"url": url, "secret": secret})

    def disable_webhook(self):
        return self.call("/webhook", method="DELETE")

    def retry(self, uid, target=None):
        return self.call("/jobs/" + uid + "/retry", {"target": target})["id"]

    def _legacy_updates(self, uid):
        # Only coordinators without /wait use client-side polling.
        previous = None
        while True:
            # _follow_wait owns retries during legacy polling.
            job = self.call("/jobs/" + uid)
            if "memory_warning" not in job and job["state"] == "running":
                sample = self.metrics(uid, attempt=job["attempt"], points=2)
                previous = memory_watch.legacy(job, sample, previous)
                job = dict(job, memory_warning=previous)
            yield job
            if job["ended"] is not None:
                return
            time.sleep(2)

    def _wait_stream(self, uid):
        """Yield state snapshots, None for keep-alives, and the full terminal job."""
        url = (
            self.url + "/jobs/" + urllib.parse.quote(uid, safe="") + "/wait?stream=true"
        )
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": "Bearer " + self.key,
                "Accept": "text/event-stream",
            },
        )
        try:
            response = self.http.open(req, timeout=35)
        except urllib.error.HTTPError as exc:
            error = OrchardError(exc)
            if error.code != 404 or error.detail != "Not Found":
                raise error from exc
            error.close()
            yield from self._legacy_updates(uid)
            return
        with response:
            if response.headers.get_content_type() != "text/event-stream":
                raise ValueError(
                    "Expected an Orchard event stream. Check the coordinator URL."
                )
            try:
                for line in response:
                    if line.startswith(b":"):
                        yield None
                    elif line.startswith(b"data:"):
                        data = json.loads(line[5:])
                        if "error" in data:
                            problem = data["error"]
                            raise OrchardError(
                                urllib.error.HTTPError(
                                    url,
                                    problem["status"],
                                    problem["message"],
                                    response.headers,
                                    io.BytesIO(line[5:]),
                                )
                            )
                        yield data
                        if data["ended"] is not None:
                            return
            except (http.client.HTTPException, TimeoutError) as exc:
                raise ConnectionError(
                    f"Wait interrupted. Reattach to job {uid} with orchard-agent wait."
                ) from exc
        raise ConnectionError(
            f"Wait disconnected. Reattach with orchard-agent wait {uid}."
        )

    def _follow_wait(self, uid):
        # Only extend the retry budget once the coordinator confirms this
        # attempt can survive an outage. Never replay a submission.
        delays = iter(JOB_READ_DELAYS)
        held = last = None
        while True:
            try:
                for update in self._wait_stream(uid):
                    if update is not None:
                        last = update
                        held = update if update.get("hold_lease") else None
                    yield update
                return
            except TRANSIENT_READ_ERRORS as exc:
                # A planned restart also preserves queued jobs, even though
                # those jobs have no lease yet. Reattach by ID, never submit.
                if getattr(exc, "kind", None) == "coordinator_restarting":
                    held = last
                if retry_read(exc, delays, fallback=10 if held else None):
                    if held:
                        # Also yield between connection attempts so a cancelled
                        # AsyncClient wait cannot leave a retry thread behind.
                        yield dict(
                            held,
                            waiting="Reconnecting to the coordinator. Keeping the same job ID.",
                        )
                    continue
                if isinstance(exc, urllib.error.HTTPError):
                    raise
                raise ConnectionError(
                    f"Wait interrupted. Check the connection and reattach with orchard-agent wait {uid}."
                ) from exc

    def wait_updates(self, uid):
        """Follow a job across transient disconnects. Only the final item is a full job."""
        for update in self._follow_wait(uid):
            if update is not None:
                yield update

    def wait(self, uid, on_warning=memory_watch.print_warning, *, show_log=True):
        listener = memory_watch.Listener(on_warning)
        previous = ""
        for j in self.wait_updates(uid):
            listener.update(j)
            log = j["log"]
            if show_log and log != previous:
                print(log.removeprefix(previous), end="", flush=True)
                previous = log
            if j["ended"] is not None:
                return j

    def _download_artifact(self, uid, oid, sink, entry=None):
        def sign():
            nonlocal entry
            if entry and entry.get("url"):
                first, entry = entry, None
                return first
            return self.call(f"/jobs/{uid}/files/{oid}")

        try:
            transfers.download(self, sign, sink)
        except OrchardError:
            raise
        except (
            urllib.error.URLError,
            ConnectionError,
            TimeoutError,
            http.client.HTTPException,
        ) as exc:
            # Never put a signed URL or a raw network exception in agent output.
            reason = (
                f"HTTP {exc.code}"
                if isinstance(exc, urllib.error.HTTPError)
                else type(exc).__name__
            )
            raise ArtifactDownloadError(uid, oid, reason) from None

    def download_file(self, uid, oid, path):
        with destination(path) as output:
            self._download_artifact(uid, oid, output)

    def download(self, uid, path, *, overwrite=True):
        job = self.status(uid)
        if job.get("inline", True):
            with destination(path, overwrite=overwrite) as output:
                output.write(self.call("/jobs/" + uid + "/output", raw=True))
            return
        artifacts = [
            f
            for f in self.artifacts(uid, job["attempt"], signed=True)
            if f["kind"] == "artifact"
        ]
        if not artifacts:
            raise ValueError(
                "No retained artifacts available. Check job status and logs. Write results under $ORCHARD_OUTPUT."
            )
        with (
            destination(path, overwrite=overwrite) as output,
            zipfile.ZipFile(output, "w") as z,
        ):
            for item in artifacts:
                with z.open(item["name"], "w", force_zip64=True) as sink:
                    self._download_artifact(uid, item["id"], sink, item)


class Job:
    """A lightweight handle. Save id and reconstruct it in any client process."""

    def __init__(self, uid, client):
        self.id = uid
        self.client = client

    @classmethod
    def from_id(cls, uid, client=None):
        return cls(uid, client or Client())

    def status(self):
        return self.client.status(self.id)

    def wait(self, on_warning=memory_watch.print_warning):
        return self.client.wait(self.id, on_warning=on_warning)

    def cancel(self, grace=0):
        return self.client.cancel(self.id, grace)

    def kill(self):
        return self.cancel(0)

    def terminate(self, grace=10):
        return self.cancel(grace)

    def resize(self, **resources):
        return self.client.resize(self.id, **resources)

    def priority(self, value):
        return self.client.priority(self.id, value)

    def metrics(self, **options):
        return self.client.metrics(self.id, **options)

    def processes(self):
        return self.metrics(points=2)["processes"]

    def artifacts(self, attempt=0, *, signed=False):
        return self.client.artifacts(self.id, attempt, signed=signed)

    def download(self, path):
        return self.client.download(self.id, path)

    def download_file(self, oid, path):
        return self.client.download_file(self.id, oid, path)

    def logs(self, **options):
        return self.client.logs(self.id, **options)

    def retry(self, target=None):
        return self.client.job(self.client.retry(self.id, target))


class AsyncClient:
    """Async facade over the standard-library transport."""

    def __init__(self, url=None, key=None):
        self.sync = Client(url, key)

    def job(self, uid):
        return AsyncJob(uid, self)

    async def submit(self, *args, **kwargs):
        return self.job(await self.run(*args, **kwargs))

    async def wait(self, uid, on_warning=memory_watch.print_warning):
        listener = memory_watch.Listener(on_warning)
        # Keep callbacks on the caller's event loop. Each offloaded read ends
        # at the next update or heartbeat, even if the caller cancels the await.
        stream = self.sync._follow_wait(uid)
        while True:
            job = await asyncio.to_thread(next, stream, None)
            if job is None:
                continue
            listener.update(job)
            if job["ended"] is not None:
                return job

    async def logs(self, uid, after=0, follow=False, **filters):
        filters.setdefault("records_only", True)
        while True:
            page = await self.log_page(uid, after=after, **filters)
            for record in page["records"]:
                yield record
            after = page["next"]
            if not page["more"]:
                if page["done"] or not follow:
                    return
                await asyncio.sleep(1)


def _async_method(name):
    async def method(self, *args, **kwargs):
        return await asyncio.to_thread(getattr(self.sync, name), *args, **kwargs)

    method.__name__ = name
    return method


for _name in (
    "call",
    "run",
    "resize",
    "sources",
    "upload_source",
    "fleet",
    "jobs",
    "status",
    "metrics",
    "log_page",
    "artifacts",
    "priority",
    "cancel",
    "retry",
    "download",
    "download_file",
    "webhook",
    "configure_webhook",
    "disable_webhook",
):
    setattr(AsyncClient, _name, _async_method(_name))


class AsyncJob(Job):
    @classmethod
    def from_id(cls, uid, client=None):
        return cls(uid, client or AsyncClient())

    async def processes(self):
        return (await self.metrics(points=2))["processes"]

    async def retry(self, target=None):
        return self.client.job(await self.client.retry(self.id, target))


@contextmanager
def destination(path, *, overwrite=True):
    path = Path(path)
    if not overwrite and os.path.lexists(path):
        raise FileExistsError(f"Choose a new output path. {path} already exists.")
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        partial = Path(tmp) / "partial"
        with partial.open("wb") as output:
            yield output
        if overwrite:
            partial.replace(path)
        else:
            os.link(partial, path)


def files(folder, project, limit):
    if not folder.is_dir() or folder.is_symlink():
        raise ValueError("Expected a directory")
    total = count = 0
    policy = projects.input_names() if project else None
    for root, dirs, names in os.walk(folder):
        if project:
            dirs[:] = [
                d
                for d in dirs
                if not d.startswith(".")
                and d not in ("node_modules", "__pycache__", "venv")
            ]
        for name in names:
            f = Path(root) / name
            if f.is_symlink() or not f.is_file() or (project and name.startswith(".")):
                continue
            if project:
                projects.check_input(f.relative_to(folder).as_posix(), policy=policy)
            count += 1
            total += f.stat().st_size
            if total > limit or count > 5000:
                raise ValueError(f"Directory exceeds {limit} bytes or 5000 files")
            yield f


def pack(folder, project=False):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in files(folder, project, 128 * 1024**2):
            z.write(f, f.relative_to(folder))
            if buf.tell() > 12 * 1024**2:
                raise ValueError("ZIP exceeds 12 MiB")
        if not z.filelist:
            return ""
    if len(buf.getvalue()) > 12 * 1024**2:
        raise ValueError("ZIP exceeds 12 MiB")
    return base64.b64encode(buf.getvalue()).decode()


def main():
    p = argparse.ArgumentParser(
        description="Submit a shell command or manage your Orchard fleet."
    )
    action = p.add_mutually_exclusive_group(required=True)
    action.add_argument("command", nargs="?", help="Bash command to run")
    action.add_argument(
        "--jobs", action="store_true", help="List unfinished and recent jobs"
    )
    action.add_argument(
        "--machines",
        action="store_true",
        help="Show worker reservations and availability",
    )
    action.add_argument(
        "--wait", metavar="ID", help="Wait for a job and return final detail"
    )
    action.add_argument("--status", metavar="ID", help="Inspect a job")
    action.add_argument(
        "--metrics", metavar="ID", help="Show measurements and processes"
    )
    action.add_argument("--history", action="store_true", help="Search all jobs")
    action.add_argument("--cancel", metavar="ID", help="Request cancellation")
    action.add_argument(
        "--retry", metavar="ID", help="Submit a new copy of a finished job"
    )
    action.add_argument("--logs", metavar="ID", help="Follow a job until it finishes")
    action.add_argument("--files", metavar="ID", help="List R2 files for a job")
    action.add_argument(
        "--file", nargs=3, metavar=("JOB", "FILE", "DEST"), help="Download one R2 file"
    )
    action.add_argument("--download", metavar="ID", help="Save output to ID.zip")
    p.add_argument(
        "--json", action="store_true", help="Print machine-readable query results"
    )
    p.add_argument("--project")
    p.add_argument(
        "--input-artifact",
        default="",
        metavar="FILE_ID",
        help="Read an R2 result from your own completed job at $ORCHARD_INPUT_ARTIFACT",
    )
    p.add_argument(
        "--keep-project",
        action="store_true",
        help="Retain the project ZIP for reruns",
    )
    p.add_argument("--cpu", type=int, default=1)
    p.add_argument("--ram", type=int, default=2, help=RAM_HELP)
    p.add_argument("--gpu", action="store_true")
    p.add_argument(
        "--sensitive",
        action=argparse.BooleanOptionalAction,
        help="Trusted workers only (default). Untrusted execution requires --no-sensitive, --target ID and key permission.",
    )
    p.add_argument(
        "--restricted",
        action="store_true",
        help="Require a Restricted offline CPU worker",
    )
    p.add_argument("--target", help="Worker ID or 'any' to clear a rerun’s target")
    p.add_argument(
        "--timeout", type=int, help="Seconds per attempt including setup (default 3600)"
    )
    p.add_argument("--name", default="Experiment")
    p.add_argument("--grace", type=int, default=0, help="Seconds before a forced stop")
    p.add_argument("--priority", type=int, default=0)
    p.add_argument("--retries", type=int, default=0)
    p.add_argument("--backoff", type=int, default=5)
    p.add_argument("--tag", action="append", default=[])
    p.add_argument("--search", default="")
    p.add_argument("--state", default="")
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--after", type=int, default=0, help="Resume after a log record ID")
    p.add_argument("--detach", action="store_true")
    args = p.parse_args()
    if args.input_artifact and not args.command:
        p.error("--input-artifact requires a new job command.")
    if args.wait:
        job = Client().wait(args.wait, show_log=not args.json)
        if args.json:
            print(json.dumps(job))
        else:
            print(
                job["state"],
                job.get("reason") or "",
                (job.get("failure") or {}).get("hint", ""),
            )
        return int(job["state"] != "succeeded")
    if args.metrics:
        print(json.dumps(Client().metrics(args.metrics)))
        return 0
    if args.history:
        page = Client().jobs(
            q=args.search,
            state=args.state,
            tag=args.tag[0] if args.tag else "",
            offset=args.offset,
        )
        print(json.dumps(page, indent=None if args.json else 2))
        return 0
    if args.logs:
        client = Client()
        seen = False
        for row in client.logs(args.logs, after=args.after, q=args.search, follow=True):
            seen = True
            if args.json:
                print(json.dumps(row), flush=True)
            else:
                print(row["text"], end="", flush=True)
        job = client.status(args.logs)
        if not seen and not (args.json or args.search or args.after):
            print(job["log"])
        return int(job["state"] != "succeeded")
    if args.json and not (args.jobs or args.machines or args.status or args.files):
        p.error("--json requires --jobs, --machines, --files or --status")
    if args.retry and (
        args.project
        or args.keep_project
        or args.gpu
        or args.restricted
        or args.sensitive is not None
        or args.cpu != 1
        or args.ram != 2
        or args.timeout is not None
        or args.name != "Experiment"
    ):
        p.error(
            "A rerun reuses the original inputs. Only --target and --detach may change."
        )
    if args.keep_project and not args.project:
        p.error("--keep-project requires --project")
    client = Client()
    if args.jobs or args.machines:
        fleet = client.fleet(compact=not args.jobs)
        rows = (
            fleet["jobs"]
            if args.jobs
            else [k for k in fleet["keys"] if k["role"] == "worker"]
        )
        if args.json:
            print(json.dumps(rows))
        elif args.jobs:
            for j in rows:
                print(
                    j["id"],
                    j["state"].ljust(10),
                    j["name"],
                    queue_message(j)
                    or " ".join(
                        filter(
                            None,
                            [j.get("reason"), (j.get("failure") or {}).get("hint")],
                        )
                    ),
                )
        else:
            for k in rows:
                state = k.get("availability")
                if not state or state == "pending":
                    state = (
                        "offline"
                        if not k["online"]
                        else "paused"
                        if k["paused"]
                        else "online"
                    )
                used = k["used"]
                print(
                    k["id"],
                    state.ljust(8),
                    "Restricted offline" if k.get("restricted") else "Native",
                    k["name"],
                    f"{used['cpu']}/{k['cpu']} CPU  {used['ram']}/{k['ram']} GiB  {used['gpu']}/{int(k['gpu'])} GPU"
                    if k["seen"]
                    else "Pending",
                    k.get("availability_reason", ""),
                )
        return 0
    if args.files:
        entries = client.status(args.files)["files"]
        if args.json:
            print(json.dumps(entries))
        else:
            for f in entries:
                print(f["id"], f["kind"], f["size"], f["name"])
        return 0
    if args.file:
        job, oid, dest = args.file
        if Path(dest).exists():
            p.error("Destination already exists")
        client.download_file(job, oid, dest)
        print(dest)
        return 0
    if args.status:
        j = client.status(args.status)
        if args.json:
            print(json.dumps(j))
        else:
            print(
                j["name"],
                j["state"],
                queue_message(j)
                or " ".join(
                    filter(
                        None, [j.get("reason"), (j.get("failure") or {}).get("hint")]
                    )
                ),
            )
            if j.get("memory_warning"):
                memory_watch.print_warning(j["memory_warning"])
            print(j["command"])
            print(j["log"])
            if j["code"] is not None:
                print("Exit code", j["code"])
        return 0
    if args.cancel:
        client.cancel(args.cancel, args.grace)
        print(client.status(args.cancel)["state"])
        return 0
    if args.download:
        path = Path(args.download + ".zip")
        if path.name != args.download + ".zip" or path.exists():
            p.error("Expected a job ID with no existing output ZIP in this directory")
        client.download(args.download, path)
        print(path)
        return 0
    target = "" if args.target == "any" else args.target
    if (args.project or args.input_artifact) and args.timeout is None:
        print(projects.timeout_warning(None, None), file=sys.stderr, flush=True)
    uid = (
        client.retry(args.retry, target)
        if args.retry
        else client.run(
            args.command,
            cpu=args.cpu,
            ram=args.ram,
            gpu=args.gpu,
            restricted=args.restricted,
            sensitive=args.sensitive,
            project=args.project,
            input_artifact=args.input_artifact,
            name=args.name,
            target=target or "",
            timeout=args.timeout,
            keep_project=args.keep_project,
            priority=args.priority,
            retries=args.retries,
            backoff=args.backoff,
            tags=args.tag,
        )
    )
    print(uid, flush=True)
    if args.detach:
        return 0
    j = client.wait(uid)
    print(j["state"], j.get("reason") or "", (j.get("failure") or {}).get("hint", ""))
    if j.get("files") and not args.logs:
        print(f"R2 files available. Run python3 orchard.py --files {uid}")
    elif j["output"] and not args.logs:
        client.download(uid, uid + ".zip")
        print(uid + ".zip")
    return int(j["state"] != "succeeded")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except OrchardError as e:
        e.close()
        sys.exit(str(e))
    except urllib.error.HTTPError as e:
        with e:
            try:
                reason = json.load(e)["detail"]
            except (ValueError, KeyError, TypeError):
                reason = e.reason
            sys.exit(f"Orchard HTTP {e.code} · {reason}")
    except KeyError as e:
        sys.exit(f"Missing setting or response field {e}")
    except (ValueError, OSError) as e:
        sys.exit(str(e))
