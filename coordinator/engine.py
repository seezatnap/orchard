"""Private child of Orchard Coordinator. The parent owns the lifetime of stdin."""

import asyncio
import errno
import fcntl
import json
import os
import socket
import sqlite3
import ssl
import sys
from contextlib import closing
from pathlib import Path

import uvicorn

import storage
from configure_r2 import verify


def event(kind, **fields):
    print(json.dumps({"kind": kind, **fields}), flush=True)


def stats(database):
    with closing(sqlite3.connect(database, timeout=1)) as conn:
        online = conn.execute(
            """SELECT count(*) FROM keys WHERE role IN ('worker','untrusted_worker') AND seen>strftime('%s','now')-20
               AND coalesce(json_extract(info,'$.drain'),'') != 'disconnected'"""
        ).fetchone()[0]
        counts = dict(
            conn.execute(
                "SELECT state,count(*) FROM jobs WHERE ended IS NULL GROUP BY state"
            )
        )
        return {
            "online": online,
            "running": counts.get("running", 0) + counts.get("stopping", 0),
            "queued": counts.get("queued", 0),
        }


async def run(server, listener, database, service):
    # The controller closes its pipe on Stop, Quit or an unexpected exit.
    loop = asyncio.get_running_loop()

    def stop():
        loop.remove_reader(0)
        server.should_exit = True

    loop.add_reader(0, stop)
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        while not task.done() and not server.started:
            await asyncio.sleep(0.04)
        if server.started and not server.should_exit:
            event("ready")
        while not task.done():
            if not server.should_exit:
                try:
                    update = service.coordinator_update
                    if (
                        update
                        and update.draining
                        and await asyncio.to_thread(
                            update.begin_install, service.transaction
                        )
                        and not server.should_exit
                    ):
                        # Release long waits before ASGI shutdown.
                        service.signals.publish(None)
                        event("installing")
                        server.should_exit = True
                        await task
                        return True
                    event("fleet", **await asyncio.to_thread(stats, database))
                except sqlite3.Error:
                    pass
            await asyncio.wait([task], timeout=3)
        await task
    finally:
        loop.remove_reader(0)


def main():
    os.umask(0o077)
    cfg = json.loads(sys.stdin.buffer.readline())
    checks = os.environ.get("ORCHARD_CHECK_UPDATES", "1")
    for key in list(os.environ):
        if key.startswith(("ORCHARD_", "AWS_")):
            del os.environ[key]
    os.environ["ORCHARD_CHECK_UPDATES"] = checks
    os.environ["ORCHARD_STORAGE_CONFIG"] = os.devnull
    for name, value in cfg["r2"].items():
        if value:
            os.environ["ORCHARD_R2_" + name] = value
    if cfg["action"] == "test":
        verify(storage.Store(storage.settings()))
        event("verified")
        return
    port = int(cfg["port"])
    if not 1 <= port <= 65535:
        raise ValueError("Choose a port from 1 to 65535.")
    if (
        not cfg["admin"].isascii()
        or not cfg["admin"].isprintable()
        or len(cfg["admin"]) < 32
    ):
        raise ValueError("Use an admin key of at least 32 printable ASCII characters.")
    database = Path(cfg["database"]).expanduser()
    if not database.is_absolute() or database.is_dir():
        raise ValueError("Choose a writable database file.")
    database.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.environ["ORCHARD_DB"] = str(database)
    os.environ["ORCHARD_ADMIN"] = cfg["admin"]
    budget = int(cfg.get("localBudgetMiB", "0"))
    days = int(cfg.get("localDays", "0"))
    if not (0 <= budget <= 10**9 and 0 <= days <= 10**9):
        raise ValueError("Invalid local result budget or retention period.")
    os.environ["ORCHARD_LOCAL_RESULT_BUDGET_BYTES"] = str(budget * 1024**2)
    os.environ["ORCHARD_LOCAL_RESULT_DAYS"] = str(days)
    network = cfg["access"] == "https"
    host = "0.0.0.0" if network else "127.0.0.1"
    with (
        socket.socket() as listener,
        open(str(database) + ".coordinator.lock", "a") as lock,
    ):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(
                "Another coordinator is already using this database."
            ) from exc
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((host, port))
        listener.listen(128)
        listener.setblocking(False)
        tls = None
        if network:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(
                cfg["certificate"],
                cfg["privateKey"],
                password=cfg.get("passphrase", ""),
            )
        # Only migrate an existing file if it is an Orchard database.
        if database.exists() and database.stat().st_size:
            with closing(
                sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
            ) as db:
                try:
                    db.execute("SELECT id, role, digest FROM keys LIMIT 0")
                    db.execute(
                        "SELECT id, spec, state, lease, bundle FROM jobs LIMIT 0"
                    )
                except sqlite3.Error as exc:
                    raise ValueError(
                        "This file is not an Orchard database. Choose orchard.db or a new folder."
                    ) from exc
        # Bind and validate TLS before opening or migrating a database.
        import server
        from coordinator.updater import CoordinatorUpdate, installed_app

        if cfg.get("managedUpdates") and (current := installed_app(database)):
            server.coordinator_update = CoordinatorUpdate(
                current, cfg.get("updateFailure")
            )

        config = uvicorn.Config(
            server.app,
            host=host,
            port=port,
            loop="asyncio",
            http="h11",
            ws="none",
            lifespan="on",
            access_log=False,
            log_level="warning",
            proxy_headers=False,
            timeout_graceful_shutdown=5,
            ssl_context_factory=(lambda *_: tls) if tls else None,
        )
        if asyncio.run(run(uvicorn.Server(config), listener, str(database), server)):
            try:
                server.coordinator_update.install(
                    database, lambda: fcntl.flock(lock, fcntl.LOCK_UN)
                )
            except Exception:  # noqa: BLE001 - report handoff failures to the supervising app
                event(
                    "updateFailed",
                    message="Coordinator update failed. Check free space, app permissions and backups on the Mac.",
                )
            else:
                event("updated")


if __name__ == "__main__":
    try:
        main()
    except storage.ERRORS as e:
        code = getattr(e, "response", {}).get("Error", {}).get("Code", type(e).__name__)
        event(
            "error",
            message=f"Storage check failed ({code}). Check bucket, credentials and network access.",
        )
        sys.exit(1)
    except ssl.SSLError:
        event(
            "error",
            message="Cannot load HTTPS certificate. Check the PEM certificate, matching private key and passphrase.",
        )
        sys.exit(1)
    except OSError as e:
        message = (
            "Port in use. Stop the other server or choose another port."
            if e.errno == errno.EADDRINUSE
            else str(e)
        )
        event("error", message=message)
        sys.exit(1)
    except (ValueError, RuntimeError, sqlite3.Error) as e:
        event("error", message=str(e))
        sys.exit(1)
