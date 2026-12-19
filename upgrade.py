#!/usr/bin/env python3
"""Fetch a specific public Orchard release. Installation is always explicit."""

import argparse
import hashlib
import json
import os
import platform
import plistlib
import re
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from contextlib import closing
from pathlib import Path

REPO = "seezatnap/orchard"
FILES = {
    "coordinator": "Orchard-Coordinator-Mac.zip",
    "mac": "Orchard-Mac.zip",
    "linux": "worker.pyz",
    "agent": "orchard-agent.pyz",
}
MACS = {
    "coordinator": ("Orchard Coordinator.app", "dev.orchard.coordinator"),
    "mac": ("Orchard.app", "dev.orchard.runner"),
}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def version(value):
    require(
        re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value), "Use a version like 0.6.19."
    )
    return tuple(map(int, value.split(".")))


def asset_info(data, tag, name):
    require(
        data["tag_name"] == tag and not data["draft"] and not data["prerelease"],
        "Expected a published, stable release.",
    )
    matches = [a for a in data["assets"] if a["name"] == name]
    require(len(matches) == 1, f"Missing or ambiguous release asset {name}.")
    asset = matches[0]
    digest = asset.get("digest") or ""
    require(
        re.fullmatch(r"sha256:[0-9a-f]{64}", digest), "Missing GitHub SHA-256 digest."
    )
    require(0 < asset["size"] <= 512 * 1024**2, "Unexpected asset size.")
    return digest[7:], asset["size"]


def github_open(url, timeout):
    # Frozen macOS builds can inherit an OpenSSL trust path that only
    # exists on the build host. Keep certificate and hostname checks on.
    context = None
    if sys.platform == "darwin" and not (
        os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR")
    ):
        context = ssl.create_default_context()
        if not context.get_ca_certs() and Path("/etc/ssl/cert.pem").is_file():
            context.load_verify_locations(cafile="/etc/ssl/cert.pem")
    return urllib.request.urlopen(url, timeout=timeout, context=context)


def download(component, release, directory, pin=None, *, quiet=False):
    version(release)
    name = FILES[component]
    tag = "v" + release
    api = f"https://api.github.com/repos/{REPO}/releases/tags/{tag}"
    with github_open(api, timeout=30) as r:
        expected, size = asset_info(json.load(r), tag, name)
    require(
        not pin or expected == pin.lower(), "Release differs from the pinned checksum."
    )
    path = directory / name
    url = f"https://github.com/{REPO}/releases/download/{tag}/{name}"
    digest = hashlib.sha256()
    with github_open(url, timeout=90) as r, path.open("xb") as f:
        require(r.geturl().startswith("https://"), "Insecure download redirect.")
        while chunk := r.read(1024**2):
            require(
                f.tell() + len(chunk) <= size, "Download exceeded the release size."
            )
            digest.update(chunk)
            f.write(chunk)
        require(
            f.tell() == size and digest.hexdigest() == expected,
            "Corrupt or incomplete download.",
        )
    if not quiet:
        print(f"Verified {name} {tag}  {expected}", flush=True)
    return path


def replace(current, new, backup, *, quiet=False):
    require(not os.path.lexists(backup), f"Backup already exists at {backup}")
    current.rename(backup)
    try:
        new.rename(current)
    except OSError:
        backup.rename(current)
        raise
    if not quiet:
        print(f"Previous installation saved at {backup}", flush=True)


def stage_mac(component, release, archive, current):
    name, _ = MACS[component]
    require(
        sys.platform == "darwin" and platform.machine() == "arm64",
        "Requires Apple silicon.",
    )
    require(current.name == name and current.is_dir(), f"Choose the installed {name}.")
    subprocess.run(
        ["/usr/bin/ditto", "-xk", archive, archive.parent / "stage"], check=True
    )
    new = archive.parent / "stage" / name
    verify_mac(component, release, current, new)
    return new


def verify_mac(component, release, current, new):
    name, identifier = MACS[component]
    for app in (current, new):
        require(app.name == name and not app.is_symlink(), "Unexpected app path.")
        meta = plistlib.loads((app / "Contents/Info.plist").read_bytes())
        require(meta["CFBundleIdentifier"] == identifier, "Wrong app identifier.")
        installed = meta["CFBundleShortVersionString"]
        if app == current:
            require(
                version(installed) < version(release),
                f"Installed version is {installed}.",
            )
        else:
            require(installed == release, "Unexpected app version.")
            if component == "coordinator":
                require(
                    meta.get("CFBundleExecutable") == "Orchard Coordinator"
                    and all(
                        os.access(app / "Contents/MacOS" / exe, os.X_OK)
                        for exe in ("Orchard Coordinator", "orchard-server")
                    ),
                    "Missing coordinator executable.",
                )
            subprocess.run(
                ["/usr/bin/codesign", "--verify", "--deep", "--strict", new], check=True
            )


# Before explicit input recovery, a process sample or output registration
# is evidence that the attempt made it past the download phase.
LEGACY_PREPARING = """(length(CAST(bundle AS BLOB))>0 OR length(json_extract(spec,'$.source'))>0
                 OR length(json_extract(spec,'$.input_artifact'))>0)
            AND NOT EXISTS (SELECT 1 FROM telemetry t WHERE t.job=jobs.id AND t.attempt=jobs.attempt)
            AND NOT EXISTS (SELECT 1 FROM objects o WHERE o.job=jobs.id AND o.attempt=jobs.attempt AND o.kind!='source')"""


def handoff(c, *, bootstrap=False):
    """Use one snapshot for the Fleet preview and the final writer-locked decision."""
    counts = {
        "protected": 0,
        "legacy": 0,
        "stopping": 0,
        "preparing": 0,
        "resumable_uploads": 0,
        "uploads": 0,
    }
    # The original 0.6.26 database does not track input recovery yet.
    pending_sql = LEGACY_PREPARING if bootstrap else "input_pending"
    for state, held, lease, backend, pending in c.execute(
        f"""SELECT state,hold_lease,lease,result_backend,{pending_sql}
           FROM jobs WHERE state IN ('running','stopping')"""
    ):
        if state == "stopping":
            counts["stopping"] += 1
        elif not held or not lease or backend not in ("local", "r2"):
            counts["legacy"] += 1
        elif pending:
            counts["preparing"] += 1
        else:
            counts["protected"] += 1

    # A worker knows the multipart ID and can re-sign or finish the same
    # object after reconnect. A submitting client has no such lease.
    for resumable, count in c.execute(
        """SELECT CASE WHEN o.kind IN ('artifact','log') AND j.state='running'
                    AND j.hold_lease=1 AND j.result_backend='r2'
                    AND o.owner=j.node AND o.attempt=j.attempt
                    AND (o.size=0 OR length(o.upload)>0) THEN 1 ELSE 0 END AS resumable,
                  count(*) FROM objects o LEFT JOIN jobs j ON j.id=o.job
           WHERE o.state='pending' GROUP BY resumable"""
    ):
        counts["resumable_uploads" if resumable else "uploads"] += count
    return counts


def blocked(counts):
    return any(counts[k] for k in ("legacy", "stopping", "preparing", "uploads"))


def launch_coordinator(current):
    # LaunchServices starts a separate app instance. Never inherit
    # the private helper environment (R2 credentials and admin key).
    subprocess.run(
        ["/usr/bin/open", "-n", current, "--args", "--after-update"],
        env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin"},
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
    )


def swap_coordinator(current, new, backup, target, database, release_lock):
    """Replace only under the exclusive coordinator lock, after the listener exits."""
    verify_mac("coordinator", target, current, new)
    with tempfile.NamedTemporaryFile(
        prefix=database.name + ".before-" + target + "-",
        dir=database.parent,
        delete=False,
    ) as snapshot:
        try:
            with (
                closing(sqlite3.connect(database)) as db,
                closing(sqlite3.connect(snapshot.name)) as dest,
            ):
                db.backup(dest)
        except Exception:
            os.unlink(snapshot.name)
            raise
    replace(current, new, backup, quiet=True)
    try:
        release_lock()
        launch_coordinator(current)
    except (OSError, subprocess.CalledProcessError):
        current.rename(new)
        backup.rename(current)
        raise


def preflight(database):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        counts = handoff(db, bootstrap=True)
    require(
        not blocked(counts),
        "Live upgrade blocked. Leave the coordinator running and retry after "
        f"{counts['legacy']} incompatible jobs, {counts['preparing']} input downloads, "
        f"{counts['stopping']} stopping jobs and {counts['uploads']} non-resumable uploads clear.",
    )
    return counts


def bootstrap_mac(current, new, backup, release, database):
    """One-time bridge for Mac coordinators with an idle-only or unavailable updater."""
    import fcntl

    database = database.expanduser().resolve(strict=True)
    installed = plistlib.loads((current / "Contents/Info.plist").read_bytes())
    require(
        (installed["CFBundleShortVersionString"], release)
        in {
            ("0.6.26", "0.6.27"),
            ("0.6.27", "0.6.29"),
            ("0.6.28", "0.6.29"),
        },
        "Live bootstrap supports 0.6.26 → 0.6.27 or 0.6.27/0.6.28 → 0.6.29. Otherwise use Fleet.",
    )
    require(
        database.is_file() and current.resolve() not in database.parents,
        "Use the active database outside the app.",
    )
    require(
        not os.path.lexists(backup), "An app backup for this version already exists."
    )
    with open(str(database) + ".coordinator.lock", "rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise ValueError(
                "No active coordinator lock. Check the database path and running app."
            )
        counts = preflight(database)
        print(
            f"Staged. {counts['protected']} protected jobs and {counts['resumable_uploads']} resumable uploads. "
            "With Drain fleet enabled, quit only Orchard Coordinator normally now. Keep workers running.",
            flush=True,
        )
        wait_for_mac("coordinator", live=True)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            preflight(database)
            swap_coordinator(
                current,
                new,
                backup,
                release,
                database,
                lambda: fcntl.flock(lock, fcntl.LOCK_UN),
            )
        except (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError):
            fcntl.flock(lock, fcntl.LOCK_UN)
            # The operator quit a running coordinator. Bring the previous
            # version back if the final check, backup or replacement failed.
            if current.is_dir() and not backup.exists():
                launch_coordinator(current)
            raise


def wait_for_mac(component, *, live=False):
    processes = (
        ["Orchard Coordinator", "orchard-server"]
        if component == "coordinator"
        else ["Orchard"]
    )
    waiting = False
    while True:
        states = [
            subprocess.run(
                ["/usr/bin/pgrep", "-x", name], check=False, stdout=subprocess.DEVNULL
            ).returncode
            for name in processes
        ]
        require(
            all(code in (0, 1) for code in states),
            "Could not determine whether Orchard is running.",
        )
        if all(states):
            break
        if not waiting and not live:
            print(
                "Staged. Waiting for you to drain work and quit the app. Ctrl-C cancels this update.",
                flush=True,
            )
            waiting = True
        time.sleep(2)


def install_mac(component, release, archive, current, backup, live_database=None):
    new = stage_mac(component, release, archive, current)
    if live_database:
        bootstrap_mac(current, new, backup, release, live_database)
        return
    wait_for_mac(component)
    replace(current, new, backup)
    subprocess.run(["/usr/bin/open", current], check=True)
    print("Check Keychain prompts and confirm the connection in Fleet.")


def systemctl(*args):
    return subprocess.check_output(["/usr/bin/systemctl", *args], text=True).strip()


def install_linux(new, current, backup):
    unit = "orchard-worker.service"
    require(
        sys.platform == "linux" and os.geteuid() == 0,
        "Run as root on a systemd worker.",
    )
    require(
        current.is_file() and current.stat().st_uid == 0,
        "Expected a root-owned Linux installation.",
    )
    require(not os.path.lexists(backup), f"Backup already exists at {backup}")
    with zipfile.ZipFile(current) as z:
        require(
            b"SIGUSR1, draining" in z.read("__main__.py"),
            "Existing worker lacks graceful drain.",
        )
    if new.read_bytes() == current.read_bytes():
        print("Already installed.")
        return

    def state(prop):
        return systemctl("show", unit, "-p", prop, "--value")

    require(
        state("ActiveState") == "active" and str(current) in state("ExecStart"),
        "Expected an active Orchard systemd worker.",
    )
    print("Draining jobs and uploads. Waiting for a clean exit…", flush=True)
    systemctl("kill", "--kill-whom=main", "--signal=SIGUSR1", unit)
    while state("ActiveState") in ("active", "deactivating"):
        time.sleep(2)
    require(
        state("ActiveState") == "inactive" and state("Result") == "success",
        "Drain failed. Original executable remains installed.",
    )
    new.chmod(0o644)
    replace(current, new, backup)
    systemctl("start", unit)
    time.sleep(4)
    require(
        state("ActiveState") == "active" and state("NRestarts") == "0",
        "Check journalctl -u orchard-worker before restoring the backup.",
    )
    print("Service started. Confirm a fresh heartbeat in Fleet.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("component", choices=FILES)
    parser.add_argument("version")
    parser.add_argument(
        "--sha256", help="Also require this independently supplied digest"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Install over an existing copy, retaining a backup",
    )
    parser.add_argument("--path", type=Path, help="Installed Mac app or agent path")
    parser.add_argument(
        "--live-database",
        type=Path,
        help="One-time Mac coordinator upgrade for 0.6.26–0.6.28. Enable Drain fleet first and provide its active SQLite path.",
    )
    args = parser.parse_args()
    require(
        not args.live_database or (args.apply and args.component == "coordinator"),
        "--live-database requires coordinator and --apply.",
    )
    version(args.version)
    kind = args.component
    if kind in MACS:
        current = args.path or Path.home() / "Applications/Orchard" / MACS[kind][0]
        if not args.path and not current.exists():
            current = Path.home() / "Applications" / MACS[kind][0]
    elif kind == "linux":
        require(not args.path, "Linux uses /opt/orchard/worker.pyz.")
        current = Path("/opt/orchard/worker.pyz")
    else:
        current = args.path or Path(FILES[kind])
    current = current.expanduser().absolute()
    root = current.parent if args.apply else Path.cwd()
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        new = download(kind, args.version, Path(tmp), args.sha256)
        if kind in ("agent", "linux"):
            with zipfile.ZipFile(new) as z:
                require(
                    "__main__.py" in z.namelist() and not z.testzip(),
                    "Invalid Python bundle.",
                )
        if not args.apply:
            dest = root / new.name
            os.link(new, dest)
            print(f"Downloaded {dest}. Installed software is unchanged.")
            return
        require(
            current.exists() and not current.is_symlink(),
            "Choose a real existing installation.",
        )
        backup = current.with_name(current.name + ".before-" + args.version)
        if kind in MACS:
            install_mac(kind, args.version, new, current, backup, args.live_database)
        elif kind == "linux":
            install_linux(new, current, backup)
        else:
            require(
                current.is_file() and current.name == FILES[kind],
                "Choose orchard-agent.pyz.",
            )
            new.chmod(0o755)
            replace(current, new, backup)


if __name__ == "__main__":
    try:
        main()
    except (
        ValueError,
        KeyError,
        OSError,
        subprocess.CalledProcessError,
        zipfile.BadZipFile,
        sqlite3.Error,
    ) as exc:
        sys.exit(f"Orchard upgrade failed — {exc}")
