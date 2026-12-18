"""Orchard agent CLI. Requires Python 3.9+ and no third-party packages."""

import argparse
import base64
import http.client
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import memory_watch
import projects
import transfers
from orchard import (
    RAM_HELP,
    ArtifactDownloadError,
    Client,
    OrchardError,
    files,
    queue_message,
)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(f"{message}. Run {self.prog} --help for usage.")


def parser():
    p = Parser(
        prog="orchard-agent",
        description="Check projects locally, run jobs and diagnose failures. Use ORCHARD_URL and ORCHARD_KEY_FILE.",
    )
    p.add_argument(
        "--json", action="store_true", help="Emit one JSON object, including on errors"
    )
    p.add_argument(
        "--key-file",
        type=Path,
        help="Private bearer key file, overrides ORCHARD_KEY_FILE",
    )
    sub = p.add_subparsers(dest="action", required=True)
    for action, description in [
        ("check", "Validate locally without uploading"),
        ("upload-source", "Stage a reusable project in R2 without submitting a job"),
        ("submit", "Queue a job"),
        ("run", "Queue a job and wait for completion"),
    ]:
        q = sub.add_parser(action, help=description)
        inputs = q.add_mutually_exclusive_group(
            required=action in ("check", "upload-source")
        )
        inputs.add_argument("--project", type=Path, help="Directory, ZIP or tar.gz")
        inputs.add_argument(
            "--bundle-file",
            type=Path,
            help="Existing ZIP or tar.gz. Uploads automatically via multipart when using R2.",
        )
        q.add_argument(
            "--include",
            action="append",
            default=[],
            help="Select a file or directory, repeat to build a subset",
        )
        q.add_argument(
            "--require",
            action="append",
            default=[],
            help="Fail if this relative file is absent",
        )
        q.add_argument(
            "--requirements",
            default="",
            help="Install this project-relative requirements file in a worker venv",
        )
        q.add_argument(
            "--cpp",
            action="append",
            default=[],
            help="Collect transitive local headers via c++ -MM or check them in an existing archive",
        )
        q.add_argument(
            "--syntax-check",
            action="store_true",
            help="Run local c++ -fsyntax-only on each --cpp unit in a fresh extract before uploading",
        )
        q.add_argument(
            "-I",
            action="append",
            default=[],
            help="Project-relative C++ include directory",
        )
        q.add_argument(
            "-D", action="append", default=[], help="C++ macro for dependency discovery"
        )
        q.add_argument("--std", default="c++17")
        if action == "upload-source":
            q.add_argument(
                "--reuse-hours",
                type=int,
                default=24,
                help="Keep available for 1 to 168 hours from upload start (default 24)",
            )
            continue
        if action == "check":
            q.add_argument(
                "--out",
                type=Path,
                help="Save the validated archive without overwriting",
            )
            continue
        q.add_argument(
            "--input-artifact",
            default="",
            metavar="FILE_ID",
            help="Use one retained R2 output from your own job at $ORCHARD_INPUT_ARTIFACT",
        )
        q.add_argument(
            "--source",
            default="",
            help="Reuse an R2 source ID from sources instead of --project",
        )
        q.add_argument(
            "--environment",
            default="",
            help="Prebuilt Python environment name from resources, instead of --requirements",
        )
        q.add_argument(
            "--dataset",
            default="",
            help="Read-only dataset name from resources, available at $ORCHARD_DATASET",
        )
        q.add_argument(
            "--tool",
            action="append",
            default=[],
            help="Require a program on the worker PATH",
        )
        for flag, default in [
            ("cpu", 1),
            ("priority", 0),
            ("retries", 0),
        ]:
            q.add_argument("--" + flag, type=int, default=default)
        q.add_argument("--ram", type=int, default=2, help=RAM_HELP)
        q.add_argument(
            "--timeout",
            type=int,
            help="Seconds per attempt including download and setup (default 3600)",
        )
        q.add_argument("--gpu", action="store_true")
        q.add_argument(
            "--sensitive",
            action=argparse.BooleanOptionalAction,
            help="Trusted workers only (default). Untrusted execution requires --no-sensitive, --target ID and key permission. The host can read inputs and alter results.",
        )
        q.add_argument(
            "--restricted",
            action="store_true",
            help="Require a Restricted offline Mac worker (CPU only)",
        )
        q.add_argument("--keep-project", action="store_true")
        q.add_argument("--tag", action="append", default=[])
        q.add_argument("--target", default="")
        q.add_argument("--name", default="Agent job")
        q.add_argument("command", help="One quoted Bash command")
    q = sub.add_parser(
        "wait",
        aliases=["watch"],
        help="Wait for a job and stream memory warnings to stderr",
    )
    q.add_argument("id", help="Job ID")
    q = sub.add_parser(
        "output",
        help="Download retained artifacts as a ZIP, including from failed jobs",
    )
    q.add_argument("id", help="Job ID")
    q.add_argument("out", type=Path, help="New ZIP path, existing files are preserved")
    for action in ("status", "logs", "cancel", "retry", "inputs", "revoke"):
        q = sub.add_parser(action)
        q.add_argument("id", help="Key ID" if action == "revoke" else "Job ID")
        if action == "revoke":
            q.add_argument(
                "--cancel-active",
                action="store_true",
                help="Revoking a submitting key cancels queued jobs and prevents retries. By default active attempts may finish. This option requests an immediate stop too.",
            )
        if action == "inputs":
            q.add_argument("out", type=Path)
    q = sub.add_parser(
        "files", help="List R2 file IDs for an attempt without signed URLs"
    )
    q.add_argument("id", help="Job ID")
    q.add_argument(
        "--attempt", type=int, default=0, help="Attempt number, default latest"
    )
    q = sub.add_parser("issue", help="Create an agent key as admin")
    q.add_argument(
        "--allow-untrusted",
        action="store_true",
        help="Permit explicitly targeting untrusted workers for non-sensitive jobs.",
    )
    q.add_argument("name")
    q.add_argument(
        "--out",
        required=True,
        type=Path,
        help="New private key file outside the project",
    )
    sub.add_parser(
        "resources", help="List prebuilt environments and read-only datasets by worker"
    )
    q = sub.add_parser("sources", help="List available R2 source IDs for this key")
    q.add_argument("--offset", type=int, default=0)
    q = sub.add_parser(
        "resize",
        help="Change CPU, GiB or timeout for a queued job before its first attempt",
    )
    q.add_argument("id")
    q.add_argument("--cpu", type=int)
    q.add_argument("--ram", type=int, help=RAM_HELP)
    q.add_argument("--timeout", type=int, help="New per-attempt limit in seconds")
    q = sub.add_parser("jobs")
    q.add_argument("--agent", default="", help="Agent name or key ID")
    return p


def local(root, name):
    path = root / projects.relative(name)
    if not path.exists() or path.resolve() != path:
        raise ValueError(
            f"Missing path or symlink: {name}. Supply a regular project-relative path."
        )
    return path


def dependencies(root, args, *, extracted=False):
    for directory in args.I:
        if not local(root, directory).is_dir():
            raise ValueError(f"Invalid include directory: {directory}")
    env = os.environ.copy()
    if extracted:
        for name in ("CPATH", "CPLUS_INCLUDE_PATH", "C_INCLUDE_PATH"):
            env.pop(name, None)

    def compile_unit(flags, *mode):
        return subprocess.run(
            ["c++", *mode, *flags],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )

    for unit in args.cpp:
        src = local(root, unit)
        flags = (
            ["-std=" + args.std]
            + ["-I" + i for i in args.I]
            + ["-D" + d for d in args.D]
            + ["./" + src.relative_to(root).as_posix()]
        )
        result = compile_unit(flags, "-MM", "-MT", "orchard")
        if result.returncode:
            raise projects.InvalidProject(
                result.stderr.strip()[-2000:] or "C++ dependency scan failed.",
                "Check the source path, -I directories, -D macros and generated headers before submitting.",
                "dependency_scan",
            )
        manifest = result.stdout.replace("\\\n", " ").partition(":")[2]
        if not manifest.strip():
            raise ValueError(
                "Compiler produced no dependencies. Check the C++ source extension."
            )
        for name in shlex.split(manifest):
            resolved = (root / name).resolve()
            if not resolved.is_relative_to(root):
                raise ValueError(
                    f"Dependency outside project: {name}. Vendor it under the project root."
                )
            yield local(root, str(resolved.relative_to(root)))
        if extracted and args.syntax_check:
            result = compile_unit(flags, "-fsyntax-only")
            if result.returncode:
                raise projects.InvalidProject(
                    result.stderr.strip()[-2000:]
                    or f"C++ syntax check failed for {unit}.",
                    "Correct the code or match the worker's -I, -D and --std flags, then rebuild the archive.",
                    "syntax_check",
                )


def package(args, tmp, limit, storage=None):
    if (args.I or args.D or args.syntax_check) and not args.cpp:
        raise ValueError("Pass --cpp SOURCE with -I, -D or --syntax-check.")
    if getattr(args, "source", ""):
        if args.project or args.include or args.cpp:
            raise ValueError(
                "Use --source ID alone, without --project, --include or --cpp. Required paths are checked by the coordinator."
            )
        return None, None
    if not args.project:
        if (
            args.include
            or args.require
            or args.cpp
            or args.requirements
            or args.keep_project
        ):
            raise ValueError(
                "Specify --project DIR or --project ARCHIVE for project options."
            )
        return None, None
    if args.project.is_symlink():
        raise ValueError(
            "Choose a regular project archive or directory, not a symlink."
        )
    root = args.project.resolve()
    required = args.require + ([args.requirements] if args.requirements else [])
    if root.is_file():
        if args.include:
            raise ValueError("Use --project DIR to select files with --include.")
        projects.check_input(root.name, args.key_file)
        archive = root
    else:
        archive = tmp / "project.zip"
        if not root.is_dir():
            raise ValueError(
                "Project not found. Use --project DIR or --project ARCHIVE."
            )
        selected = set()
        selections = args.include if args.include or args.cpp else ["."]
        for name in selections:
            path = local(root, name)
            if path.is_dir():
                selected.update(files(path, True, limit))
            else:
                selected.add(path)
        if args.requirements:
            selected.add(local(root, args.requirements))
        selected.update(dependencies(root, args))
        total = 0
        policy = projects.input_names(args.key_file)
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as output:
            for path in sorted(selected):
                rel = path.relative_to(root)
                projects.check_input(rel.as_posix(), policy=policy)
                if not path.is_file() or path.is_symlink() or path == archive:
                    raise ValueError(
                        f"Refusing sensitive, hidden or non-regular path {rel}. Stage a clean project or narrow --include."
                    )
                total += path.stat().st_size
                if total > limit or len(selected) > 5000:
                    raise ValueError(
                        "Project exceeds limits. Narrow --include or use --cpp to collect dependencies."
                    )
                output.write(path, rel)
    size = archive.stat().st_size
    if storage:
        projects.check_archive_size(size, storage)
    extract = (
        tmp / "check" if args.cpp and (root.is_file() or args.syntax_check) else None
    )
    if extract:
        extract.mkdir()
    meta = projects.inspect_project(
        archive,
        limit,
        folder=extract,
        required=required,
        key_file=args.key_file,
        include_paths=args.action == "check",
    )
    if extract:
        list(dependencies(extract.resolve(), args, extracted=True))
        meta["cpp_checked"] = args.cpp
        meta["syntax_checked"] = args.syntax_check
    meta["archive_bytes"] = size
    return archive, meta


def connect(args):
    url = os.getenv("ORCHARD_URL") or os.getenv("ORCHARD_HOST")
    if not url:
        raise ValueError(
            "Set ORCHARD_URL to the coordinator HTTPS address, including its port."
        )
    key = (
        args.key_file.read_text().strip() if args.key_file else os.getenv("ORCHARD_KEY")
    )
    if not key:
        raise ValueError("Set ORCHARD_KEY_FILE to a key file or supply ORCHARD_KEY.")
    return Client(url, key)


def exclusive(path):
    return os.fdopen(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "wb")


def watch(c, uid, machine):
    def report(event):
        print(json.dumps(event), file=sys.stderr, flush=True)

    listener = memory_watch.Listener(report if machine else memory_watch.print_warning)
    previous = None
    for job in c.wait_updates(uid):
        if job["ended"] is not None:
            return job
        listener.update(job)
        message = queue_message(job)
        if previous != message:
            previous = message
            if previous:
                print(
                    json.dumps(
                        {
                            "event": "job.waiting",
                            "job_id": uid,
                            "message": message,
                            "queue_position": job.get("queue_position"),
                            "queue_size": job.get("queue_size"),
                        }
                    )
                    if machine
                    else previous,
                    file=sys.stderr,
                    flush=True,
                )


def execute(a, tmp):
    action = a.action
    if getattr(a, "bundle_file", None):
        if not a.bundle_file.is_file():
            raise ValueError(
                "--bundle-file requires a ZIP or tar.gz file. Use --project DIR for a directory."
            )
        a.project = a.bundle_file
    if action == "check":
        archive, meta = package(a, tmp, 167 * 10**9)
        if a.out:
            with archive.open("rb") as src, exclusive(a.out) as sink:
                shutil.copyfileobj(src, sink)
        return {
            "ok": True,
            "project": meta,
            "required": a.require,
            "requirements": a.requirements,
        }
    c = connect(a)
    if action == "sources":
        return c.sources(a.offset)
    if action == "upload-source":
        if not 1 <= a.reuse_hours <= 168:
            raise ValueError("Use --reuse-hours from 1 to 168.")
        limits = c.call("/storage")
        if not limits.get("source_reuse"):
            raise ValueError(
                "Reusable sources require an R2 coordinator running Orchard 0.6.6 or newer."
            )
        archive, meta = package(a, tmp, limits["file_limit"], limits)
        info = transfers.upload(
            c,
            archive,
            archive.name,
            "source",
            reuse_hours=a.reuse_hours,
            match_source=limits.get("source_digest_lookup", False),
            return_info=True,
        )
        if info.get("reuse_until"):
            info["reuse_until_utc"] = datetime.fromtimestamp(
                info["reuse_until"],
                timezone.utc,  # noqa: UP017 - CLI supports Python 3.9
            ).isoformat(timespec="seconds")
        return {**info, "reuse_hours": a.reuse_hours, "project": meta}
    if action == "issue":
        with exclusive(a.out) as dest:
            try:
                issued = c.call(
                    "/keys",
                    {
                        "role": "agent",
                        "name": a.name,
                        **({"allow_untrusted": True} if a.allow_untrusted else {}),
                    },
                )
                dest.write((issued["key"] + "\n").encode())
                dest.flush()
            except Exception:
                a.out.unlink(missing_ok=True)
                raise
        return {"id": issued["id"], "name": a.name, "key_file": str(a.out)}
    if action == "resources":
        fleet = c.fleet(compact=True)
        return {
            "coordinator_version": fleet.get("coordinator_version"),
            "release": fleet.get("release"),
            "worker_trust": fleet.get("worker_trust", False),
            "allow_untrusted": fleet.get("allow_untrusted", False),
            "workers": [
                {
                    k: n.get(k, []) if k in ("environments", "datasets") else n.get(k)
                    for k in (
                        "id",
                        "name",
                        "host",
                        "worker_version",
                        "update",
                        "platform",
                        "arch",
                        "online",
                        "paused",
                        "dispatch_paused",
                        "running_jobs",
                        "stopping_jobs",
                        "awaiting_jobs",
                        "availability",
                        "availability_reason",
                        "seen",
                        "restricted",
                        "untrusted",
                        "artifact_inputs",
                        "cpu",
                        "ram",
                        "gpu",
                        "used",
                        "gpu_reserve",
                        "gpu_hold",
                        "environments",
                        "datasets",
                    )
                }
                for n in fleet["keys"]
                if n["role"] == "worker"
            ],
        }
    if action == "jobs":
        return c.jobs(agent=a.agent)
    if action in ("submit", "run"):
        if a.sensitive is False and a.target:
            note = "Non-sensitive job. An untrusted target can read all inputs and alter results. Verify outputs independently."
            print(
                json.dumps(
                    {"event": "job.non_sensitive", "target": a.target, "message": note}
                )
                if a.json
                else note,
                file=sys.stderr,
                flush=True,
            )
        projects.check_resources(a.environment, a.dataset, a.requirements)
        if a.timeout is not None and not 1 <= a.timeout <= 604800:
            raise ValueError(
                "Set --timeout to 1–604800 seconds per attempt, including setup."
            )
        limits = c.call("/storage") if a.project else {}
        archive, meta = package(
            a, tmp, limits.get("file_limit", projects.INLINE), limits
        )
        warning = (
            projects.timeout_warning(a.timeout, None if a.input_artifact else meta)
            if archive or a.source or a.input_artifact
            else None
        )
        timeout = projects.DEFAULT_TIMEOUT if a.timeout is None else a.timeout
        if warning:
            print(
                json.dumps(
                    {
                        "event": "job.timeout_warning",
                        "timeout": timeout,
                        "message": warning,
                    }
                )
                if a.json
                else warning,
                file=sys.stderr,
                flush=True,
            )
        uid = c.run(
            a.command,
            project=archive,
            source=a.source,
            input_artifact=a.input_artifact,
            required=a.require,
            requirements=a.requirements,
            tools=a.tool,
            environment=a.environment,
            dataset=a.dataset,
            name=a.name,
            cpu=a.cpu,
            ram=a.ram,
            gpu=a.gpu,
            restricted=a.restricted,
            sensitive=a.sensitive,
            timeout=a.timeout,
            target=a.target,
            keep_project=a.keep_project,
            tags=a.tag,
            retries=a.retries,
            priority=a.priority,
        )
        if action == "submit":
            return {
                "id": uid,
                "project": meta,
                "timeout": timeout,
                **({"timeout_warning": warning} if warning else {}),
                **({"source": a.source} if a.source else {}),
                **({"input_artifact": a.input_artifact} if a.input_artifact else {}),
            }
        print(
            json.dumps({"event": "job.submitted", "job_id": uid})
            if a.json
            else "Submitted " + uid,
            file=sys.stderr,
            flush=True,
        )
        a.submitted_id = uid
        return watch(c, uid, a.json)
    if not a.id.isalnum():
        raise ValueError("Use the ID alone, without a URL or query string.")
    if action == "files":
        return {"id": a.id, "files": c.artifacts(a.id, attempt=a.attempt)}
    if action == "output":
        c.download(a.id, a.out, overwrite=False)
        return {"id": a.id, "file": str(a.out)}
    if action == "resize":
        return c.resize(a.id, cpu=a.cpu, ram=a.ram, timeout=a.timeout)
    if action in ("wait", "watch"):
        return watch(c, a.id, a.json)
    if action == "revoke":
        return c.call(
            "/keys/" + a.id + ("?cancel_active=true" if a.cancel_active else ""),
            method="DELETE",
        )
    if action == "inputs":

        def fetch():
            return c.call("/jobs/" + a.id + "/inputs")

        info = fetch()
        with exclusive(a.out) as sink:
            try:
                if "bundle" in info:
                    sink.write(base64.b64decode(info["bundle"], validate=True))
                else:
                    transfers.download(c, fetch, sink)
            except Exception:
                a.out.unlink(missing_ok=True)
                raise
        return {"id": a.id, "file": str(a.out)}
    if action == "cancel":
        c.cancel(a.id)
    if action == "retry":
        return {"id": c.retry(a.id)}
    if action == "logs":
        indexed = "".join(row["text"] for row in c.logs(a.id))
        job = c.status(a.id)
        tail = job["log"]
        return {
            "id": a.id,
            "untrusted": job.get("untrusted", False),
            "log": tail if tail.startswith(indexed) else indexed,
            "failure": job.get("failure"),
        }
    return c.status(a.id)


def main():
    raw = sys.argv[1:]
    machine = "--json" in raw
    args = None
    try:
        args = parser().parse_args([a for a in raw if a != "--json"])
        args.json = machine
        if not args.key_file and os.getenv("ORCHARD_KEY_FILE"):
            args.key_file = Path(os.environ["ORCHARD_KEY_FILE"])
        with tempfile.TemporaryDirectory(prefix="orchard-agent-") as tmp:
            result = execute(args, Path(tmp))
    except OrchardError as exc:
        result = {
            "error": exc.problem
            or {
                "code": exc.kind,
                "message": exc.message,
                "hint": "Check the coordinator address and request.",
            }
        }
        exc.close()
    except (
        OSError,
        ValueError,
        subprocess.SubprocessError,
        KeyError,
        http.client.HTTPException,
        zipfile.LargeZipFile,
    ) as exc:
        infra = isinstance(
            exc,
            (
                ConnectionError,
                TimeoutError,
                http.client.HTTPException,
                json.JSONDecodeError,
            ),
        ) or hasattr(exc, "reason")
        result = {
            "error": {
                "code": getattr(
                    exc, "code", "connection_failed" if infra else "invalid_request"
                ),
                "message": str(exc),
                "phase": "infrastructure" if infra else "preparation",
                "hint": getattr(
                    exc,
                    "hint",
                    "Check coordinator connectivity and job history before resubmitting."
                    if infra
                    else "Check the paths and options with --help.",
                ),
            }
        }
        if isinstance(exc, ArtifactDownloadError):
            result.update(id=exc.job_id, file_id=exc.file_id)
    if "error" in result and getattr(args, "submitted_id", None):
        result["id"] = args.submitted_id
        result["error"]["hint"] = (
            f"Job was submitted. Check status or reattach with orchard-agent wait {args.submitted_id}."
        )
    issue = result.get("error") or result.get("failure")
    if machine:
        print(json.dumps(result))
    else:
        if result.get("memory_warning"):
            memory_watch.print_warning(result["memory_warning"])
        if result.get("log"):
            print(result["log"])
        if issue:
            print(
                result.get("id", ""),
                issue.get("phase", "request"),
                issue["code"],
                issue["message"],
                issue.get("hint", ""),
                file=sys.stderr,
            )
        elif "log" not in result or "state" in result:
            print(json.dumps({k: v for k, v in result.items() if k != "log"}, indent=2))
    return (
        2
        if "error" in result
        else int(bool(issue) or result.get("state") in ("failed", "lost", "cancelled"))
    )


if __name__ == "__main__":
    sys.exit(main())
