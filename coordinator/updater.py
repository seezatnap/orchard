"""Mac app self-update. Only the bundled engine enables this, never standalone ASGI."""

import os
import platform
import sqlite3
import subprocess
import sys
import tempfile
import threading
from contextlib import closing
from pathlib import Path

from fastapi import HTTPException

import releases
import upgrade


def installed_app(database):
    executable = Path(sys.executable)
    app = executable.parent.parent.parent
    if (
        getattr(sys, "frozen", False)
        and sys.platform == "darwin"
        and platform.machine() == "arm64"
        and app.name == upgrade.MACS["coordinator"][0]
        and executable == app / "Contents/MacOS/orchard-server"
        and not app.is_symlink()
        and os.access(app.parent, os.W_OK)
        and not database.resolve().is_relative_to(app.resolve())
    ):
        return app
    return None


class CoordinatorUpdate:
    def __init__(self, current, failure=None):
        self.current = current
        self.lock = threading.Lock()
        self.status = (
            {"state": "failed", "problem": failure} if failure else {"state": "idle"}
        )
        self.stage = None

    @property
    def draining(self):
        return self.status["state"] in ("draining", "installing")

    @property
    def installing(self):
        return self.status["state"] == "installing"

    def request(self, target):
        with self.lock:
            if self.status["state"] not in ("idle", "failed"):
                raise HTTPException(409, "A coordinator update is already in progress.")
            latest = releases.latest
            digest = latest.get("coordinator_digest")
            if (
                not digest
                or latest.get("unavailable")
                or latest.get("version") != target
                or upgrade.version(target) <= upgrade.version(releases.VERSION)
            ):
                raise HTTPException(
                    409,
                    "Refresh Fleet and select the latest verified coordinator release.",
                )
            # Each attempt owns a fresh immutable snapshot. A cancelled download
            # can finish in the background but cannot become the active stage.
            request = {"state": "downloading", "version": target}
            threading.Thread(
                target=self._prepare, args=(request, digest), daemon=True
            ).start()
            self.status = request
            return request

    def _prepare(self, request, digest):
        target = request["version"]
        tmp = None
        try:
            backup = self.current.with_name(self.current.name + ".before-" + target)
            if os.path.lexists(backup):
                raise ValueError(
                    "An app backup for this release exists. Move it before retrying."
                )
            latest = releases.check()
            if (
                latest.get("version") != target
                or latest.get("coordinator_digest") != digest
            ):
                raise ValueError(
                    "The GitHub release changed. Wait for the next release check."
                )
            tmp = tempfile.TemporaryDirectory(
                dir=self.current.parent, prefix=".orchard-", ignore_cleanup_errors=True
            )
            archive = upgrade.download(
                "coordinator", target, Path(tmp.name), digest, quiet=True
            )
            new = upgrade.stage_mac("coordinator", target, archive, self.current)
            with self.lock:
                if self.status is request:
                    self.stage = tmp, new, backup
                    tmp = None
                    self.status = {"state": "draining", "version": target}
        except Exception as exc:  # noqa: BLE001 - always publish a terminal state for the background task
            # Fail closed without disclosing paths, redirects or local settings.
            problem = (
                str(exc)
                if type(exc) is ValueError
                else (
                    "Could not stage the coordinator. Check GitHub access, disk space, app folder permissions and signature."
                )
            )
            with self.lock:
                if self.status is request:
                    self.status = {
                        "state": "failed",
                        "version": target,
                        "problem": problem,
                    }
        finally:
            if tmp:
                tmp.cleanup()

    def cancel(self):
        with self.lock:
            if self.status["state"] in ("installing", "idle"):
                raise HTTPException(409, "There is no cancellable coordinator update.")
            stage, self.stage = self.stage, None
            self.status = {"state": "idle"}
        if stage:
            stage[0].cleanup()

    def begin_install(self, transaction):
        """Called by the engine. Serialize the idle check with leases and upload creation."""
        if not self.draining:
            return False
        try:
            with transaction() as (c, _), self.lock:
                if self.status["state"] != "draining":
                    return False
                if c.execute(
                    "SELECT 1 FROM jobs WHERE state IN ('running','stopping') LIMIT 1"
                ).fetchone():
                    return False
                if c.execute(
                    "SELECT 1 FROM objects WHERE state='pending' LIMIT 1"
                ).fetchone():
                    return False
                self.status = {**self.status, "state": "installing"}
                return True
        except sqlite3.Error:
            # A failed commit must not leave the write gate permanently closed.
            with self.lock:
                if self.installing:
                    self.status = {**self.status, "state": "draining"}
            raise

    def install(self, database, release_lock):
        """The listener has stopped and we still own the coordinator DB lock."""
        tmp, new, backup = self.stage
        with tmp:
            target = self.status["version"]
            upgrade.verify_mac("coordinator", target, self.current, new)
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
            upgrade.replace(self.current, new, backup, quiet=True)
            try:
                release_lock()
                # LaunchServices starts a separate app instance. Never inherit
                # the private helper environment (R2 credentials and admin key).
                subprocess.run(
                    ["/usr/bin/open", "-n", self.current, "--args", "--after-update"],
                    env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin"},
                    check=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                )
            except (OSError, subprocess.CalledProcessError):
                self.current.rename(new)
                backup.rename(self.current)
                raise
