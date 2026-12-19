"""Orchard single-coordinator service."""

import asyncio
import base64
import hashlib
import io
import json
import os
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
from contextlib import asynccontextmanager, closing, contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import mistune
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.security import HTTPBearer
from mistune.plugins.table import table
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as HTTPError
from starlette.middleware.gzip import GZipMiddleware

import agent_bundle
import control
import projects
import releases
import storage
import upgrade
from diagnostics import diagnose

store = storage.Store(storage.settings())
# Only the bundled Mac launcher can arrange an app replacement and relaunch.
coordinator_update = None


@asynccontextmanager
async def lifespan(app):
    stop = threading.Event()
    if os.environ.get("ORCHARD_CHECK_UPDATES", "1") != "0":
        threading.Thread(target=releases.monitor, args=(stop,), daemon=True).start()
    threading.Thread(
        target=control.maintain,
        args=(transaction, stop, getattr(store, "days", 30), store.expire_local),
        daemon=True,
    ).start()
    if store.enabled:
        threading.Thread(
            target=store.maintenance, args=(transaction, stop), daemon=True
        ).start()
    try:
        yield
    finally:
        stop.set()


class Diagnostic(BaseModel):
    phase: Literal["preparation", "execution", "infrastructure"]
    code: str
    message: str
    hint: str


class Problem(Diagnostic):
    field: str | None = None
    status: int


class ErrorResponse(BaseModel):
    error: Problem
    detail: str | list[dict]


class Submitted(BaseModel):
    id: str
    timeout_warning: str | None = None


class Accepted(BaseModel):
    ok: bool


class JobSummary(BaseModel):
    model_config = ConfigDict(extra="allow")
    sensitive: bool = True
    untrusted: bool = False
    id: str
    name: str
    state: str
    command: str
    created: float
    started: float | None
    ended: float | None
    attempt: int
    node: str | None
    code: int | None
    tags: list[str]
    priority: int
    retries: int
    backoff: int
    ready: float
    waiting: str | None = None
    hold_lease: bool = False
    awaiting_worker: bool = False
    queue_position: int | None = Field(
        None,
        description="One-based position in the global dispatch scan. Workers skip incompatible jobs. Absent during retry backoff.",
    )
    queue_size: int | None = Field(
        None,
        description="Number of queued jobs out of backoff, before worker matching.",
    )
    agent: dict | None = None
    failure: Diagnostic | None = None
    memory_warning: control.MemoryWarning | None = None
    timeout_warning: str | None = None
    project: dict | None = None
    input_artifact: str = ""
    artifact_info: dict | None = None
    artifact_available: bool | None = None
    project_retained: bool | None = None
    replayable: bool
    inputs_until: float | None = None


class History(BaseModel):
    jobs: list[JobSummary]
    total: int
    next: int | None


class JobDetail(JobSummary):
    attempts: list[dict]
    files: list[dict]
    log: str
    output: bool


app = FastAPI(
    responses={
        n: {"model": ErrorResponse} for n in (401, 403, 404, 409, 413, 422, 502, 503)
    },
    title="Orchard",
    version=releases.VERSION,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    description="Manage compute jobs using a bearer key. Admins manage access and notifications. Agents control their own jobs. Submitters control all jobs. Viewers have read access. Worker routes require a worker key and assigned lease.",
)


def failure(status, detail, *, code=None, hint=None, field=None):
    kind = {
        401: "unauthorized",
        403: "forbidden",
        404: "not_found",
        409: "conflict",
        413: "too_large",
        422: "invalid_request",
        502: "storage_error",
        503: "unavailable",
    }.get(status, "request_failed")
    message = detail
    if isinstance(detail, list):

        def path(err):
            return ".".join(map(str, err["loc"])) or "request"

        field = path(detail[0])
        message = " · ".join(f"{path(e)} — {e['msg']}" for e in detail[:5])
    if field and not hint:
        hint = {
            "body.cpu": "Set cpu to a whole number of cores between 1 and 1024.",
            "body.ram": "Set ram in whole GiB between 1 and 8192.",
            "body.timeout": "Specify 1 to 604800 seconds per attempt, including download and setup time.",
            "body.bundle": "Use base64 without line breaks. " + projects.INLINE_HINT,
            "body.environment": "Select a Python environment by name from /fleet. Omit requirements.",
            "body.dataset": "Select a dataset by name from /fleet. Read it at $ORCHARD_DATASET.",
            "body.input_artifact": "Use a 32-character lowercase hexadecimal file ID from your own completed job's R2 files.",
            "body.agent": "Omit agent. Orchard attributes the job to the authenticated key.",
            "body.sensitive": "Use a JSON boolean. Omit for trusted workers only. Retries inherit the original value.",
            "body.untrusted": "Only an administrator can mark a worker untrusted when issuing its key.",
            "body.command": "Supply a nonempty Bash command to run in the project root.",
            "body.role": "Use agent, submit, viewer or worker. Only administrators can issue keys.",
        }.get(field)
    hint = hint or {
        401: "Use a current Orchard access key in Authorization: Bearer <key>.",
        403: "Check your key's role and the owner of this job.",
        404: "Check the endpoint, ID and coordinator address.",
        409: "Refresh the resource and check its current state before retrying.",
        413: "Reduce the payload, supply Content-Length and use R2 for projects over 12 MiB.",
        422: "Correct the indicated field and compare your request to the schema in /docs.",
        502: "Check R2 connectivity and bucket permissions.",
        503: "Check the coordinator and storage configuration before retrying.",
    }.get(status, "Check the request method and endpoint in /docs.")
    return JSONResponse(
        {
            "detail": detail,
            "error": {
                "code": code or kind,
                "status": status,
                "message": message,
                "hint": hint,
                "field": field,
                "phase": "infrastructure" if status >= 500 else "preparation",
            },
        },
        status_code=status,
    )


class Restarting(sqlite3.OperationalError):
    """Defer both background writes and HTTP mutations during the final snapshot."""


@app.exception_handler(sqlite3.OperationalError)
async def database_error(req, exc):
    if isinstance(exc, Restarting):
        return failure(
            503,
            "Coordinator restarting.",
            code="coordinator_restarting",
            hint="Retry after it reconnects.",
        )
    if getattr(exc, "sqlite_errorname", "").startswith(
        ("SQLITE_BUSY", "SQLITE_LOCKED")
    ):
        return failure(
            503,
            "Coordinator database is busy.",
            code="database_busy",
            hint="Retry reads shortly. Check job history before repeating a submission.",
        )
    raise exc


@app.exception_handler(projects.InvalidProject)
async def invalid_project(req, exc):
    status = 400 if req.url.path.endswith("/complete") else 422
    return failure(status, str(exc), code=exc.code, hint=exc.hint, field="project")


@app.exception_handler(storage.SourceUnavailable)
async def source_unavailable(req, exc):
    return failure(
        exc.status_code,
        exc.detail,
        code="source_unavailable",
        field="body.source",
        hint=(
            "Check GET /sources with the uploading key. Without a reuse window, the last successful or cancelled job can release the source. "
            "If missing, stage once with orchard-agent upload-source --project project.zip --reuse-hours 24 "
            "or set reuse_hours on POST /sources. Use the returned ID for each submission with that same key."
        ),
    )


@app.exception_handler(HTTPError)
async def http_error(req, exc):
    return failure(exc.status_code, exc.detail)


@app.exception_handler(RequestValidationError)
async def validation_error(req, exc):
    return failure(
        422,
        [
            {k: v for k, v in err.items() if k in ("loc", "type", "msg")}
            for err in exc.errors()
        ],
    )


LINUX_BUNDLE = Path(__file__).parent / "build/linux/Orchard-Linux.tar.gz"


@app.get("/orchard-linux.tar.gz", include_in_schema=False)
def download_linux():
    if not LINUX_BUNDLE.is_file():
        raise HTTPException(404, "Build the Linux worker with python3 linux/build.py.")
    return FileResponse(
        LINUX_BUNDLE, media_type="application/gzip", filename=LINUX_BUNDLE.name
    )


@app.get("/orchard-agent.pyz", include_in_schema=False)
def download_cli():
    return Response(
        content=agent_bundle.bundle(),
        media_type="application/octet-stream",
        headers={"Content-Disposition": "attachment; filename=orchard-agent.pyz"},
    )


@app.get("/docs", include_in_schema=False)
def docs():
    return FileResponse(Path(__file__).with_name("docs.html"))


@app.get("/docs/guides", include_in_schema=False)
@lru_cache(maxsize=1)
def guides():
    """Only these shipped guides can be served. Never read from the data directory."""
    markdown = mistune.create_markdown(escape=True, plugins=[table])
    return {
        name: markdown(
            Path(__file__).with_name(name + ".md").read_text(encoding="utf-8")
        )
        for name in (
            "QUICKSTART",
            "AGENT",
            "COORDINATOR",
            "ACCESS",
            "JOBS",
            "R2",
            "OPERATIONS",
            "HTTP",
        )
    }


@app.get("/docs.css", include_in_schema=False)
def docs_css():
    return FileResponse(Path(__file__).with_name("docs.css"), media_type="text/css")


@app.get("/docs.js", include_in_schema=False)
def docs_js():
    return FileResponse(
        Path(__file__).with_name("docs.js"), media_type="application/javascript"
    )


root = os.environ["ORCHARD_ADMIN"]
if len(root) < 32:
    raise RuntimeError("Set a random ORCHARD_ADMIN of at least 32 characters")
# A missing attribution field is a pre-identity job. A recorded key that
# no longer exists cannot authorize future attempts, even on trusted hosts.
REVOKED_OWNER = """json_type(spec,'$.agent.id') IS NOT NULL
    AND json_extract(spec,'$.agent.id') IS NOT 'admin'
    AND NOT EXISTS (SELECT 1 FROM keys k
        WHERE k.id=json_extract(jobs.spec,'$.agent.id') AND k.role IN ('agent','submit'))"""


def cancel_pending(c, now, condition, args=(), reason="Submitting key revoked"):
    return c.execute(
        f"""UPDATE jobs SET state='cancelled',ended=?,reason=?,
                 bundle=CASE WHEN replayable THEN bundle ELSE '' END
                 WHERE state='queued' AND ({condition}) RETURNING id""",
        (now, reason, *args),
    ).fetchall()


STOP_REPORT_SECONDS = 30
TRANSFER_SECONDS = 1800
clock = time.time


def stop_attempts(c, now, grace, condition, args):
    deadline = now + grace + STOP_REPORT_SECONDS
    c.execute(
        f"""UPDATE jobs SET deadline=min(coalesce(deadline,?),?),
               grace=CASE WHEN state='running' THEN ? ELSE min(grace,?) END,
               state='stopping' WHERE state IN ('running','stopping') AND ({condition})""",
        (deadline, deadline, grace, grace, *args),
    )


db = os.getenv("ORCHARD_DB", "orchard.db")
os.umask(0o077)
with closing(sqlite3.connect(db)) as conn, conn:
    conn.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS keys(id TEXT PRIMARY KEY, digest TEXT UNIQUE, role TEXT, name TEXT, seen REAL, info TEXT);
    CREATE TABLE IF NOT EXISTS worker_updates(worker TEXT PRIMARY KEY, version TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL, problem TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS worker_pauses(worker TEXT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS worker_agents(worker TEXT, agent TEXT, PRIMARY KEY(worker,agent));
    CREATE TABLE IF NOT EXISTS gpu_reserves(worker TEXT PRIMARY KEY, cpu INTEGER NOT NULL, ram INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS untrusted_access(key_id TEXT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, created REAL, spec TEXT, bundle TEXT, state TEXT, node TEXT, lease TEXT, expires REAL, log TEXT DEFAULT '', result TEXT, code INTEGER, started REAL, ended REAL);
    CREATE INDEX IF NOT EXISTS states ON jobs(state,created);
    CREATE INDEX IF NOT EXISTS finished ON jobs(ended DESC);
    """)
    store.setup(conn)
    # Old completed jobs may have had their ZIP discarded. Never replay those blind.
    conn.execute("BEGIN IMMEDIATE")
    fields = {row[1] for row in conn.execute("PRAGMA table_info(jobs)")}
    for name, kind in {
        "attempt": "INTEGER DEFAULT 1",
        "ready": "REAL DEFAULT 0",
        "grace": "INTEGER DEFAULT 0",
        "deadline": "REAL",
        "result_backend": "TEXT",
        "input_pending": "INTEGER NOT NULL DEFAULT 0",
        "result_bytes": "INTEGER NOT NULL DEFAULT 0",
        "log_offset": "INTEGER DEFAULT 0",
        "log_bytes": "INTEGER DEFAULT 0",
        "parent": "TEXT",
        "reason": "TEXT",
        "inputs_until": "REAL",
        "failure": "TEXT",
        "memory_warning": "TEXT",
        "replayable": "INTEGER DEFAULT 0",
        "hold_lease": "INTEGER NOT NULL DEFAULT 0",
    }.items():
        if name not in fields:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {kind}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS result_sizes ON jobs(result_bytes) WHERE result_bytes>0"
    )
    conn.execute("""UPDATE jobs SET result_bytes=length(CAST(result AS BLOB))
        WHERE result IS NOT NULL AND result_bytes=0""")
    store.expire_local(conn, clock())
    if "replayable" not in fields:
        # Queued jobs still have their original inputs. Finished jobs may not.
        conn.execute(
            """UPDATE jobs SET replayable=1 WHERE ended IS NULL AND bundle=''"""
        )

    conn.execute(
        "CREATE INDEX IF NOT EXISTS expiry ON jobs(inputs_until) WHERE inputs_until IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS sources ON jobs(json_extract(spec,'$.source'))"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS active_artifact_inputs ON jobs(json_extract(spec,'$.input_artifact')) WHERE ended IS NULL"
    )
    now = clock()
    conn.execute(
        """UPDATE jobs SET deadline=coalesce(started,?)+coalesce(json_extract(spec,'$.timeout'),3600)+?
        WHERE deadline IS NULL AND state IN ('running','stopping') AND json_extract(spec,'$.untrusted')=1""",
        (now, TRANSFER_SECONDS),
    )
    conn.execute(
        """UPDATE jobs SET deadline=min(coalesce(deadline,?+grace),?+grace)
        WHERE state='stopping'""",
        (now + STOP_REPORT_SECONDS, now + STOP_REPORT_SECONDS),
    )
    control.setup(conn)
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    control.telemetry_setup(conn)
    if "input_pending" not in fields:
        conn.execute(f"""UPDATE jobs SET input_pending=1 WHERE state='running'
            AND {upgrade.LEGACY_PREPARING}""")
    cancel_pending(conn, time.time(), REVOKED_OWNER)


app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=2)


@app.middleware("http")
async def headers(req: Request, call_next):
    if req.method == "POST" and (
        not req.headers.get("content-length", "").isdigit()
        or int(req.headers["content-length"]) > 19000000
        or "transfer-encoding" in req.headers
    ):
        if req.url.path == "/jobs":
            return failure(
                413,
                "POST /jobs requires Content-Length up to 19,000,000 bytes. Check GET /storage before base64 encoding a project.",
                hint=projects.INLINE_HINT,
            )
        return failure(413, "Request exceeds size limit or lacks a valid length")
    r = await call_next(req)
    r.headers["Cache-Control"] = "no-store"
    r.headers["Content-Security-Policy"] = (
        f"connect-src 'self' {store.origin}; "
        "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'"
    )
    r.headers["X-Content-Type-Options"] = "nosniff"
    return r


@app.get("/")
def index():
    return FileResponse(Path(__file__).with_name("index.html"))


@app.get("/ui.js")
def js():
    return FileResponse(
        Path(__file__).with_name("ui.js"), media_type="application/javascript"
    )


@app.get("/icon.svg")
def icon():
    return FileResponse(
        Path(__file__).with_name("icon.svg"), media_type="image/svg+xml"
    )


@app.get("/landscape.svg")
def landscape():
    return FileResponse(
        Path(__file__).with_name("landscape.svg"), media_type="image/svg+xml"
    )


@app.get("/style.css")
def css():
    return FileResponse(Path(__file__).with_name("style.css"))


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


bearer = Depends(HTTPBearer(auto_error=False))


def authorize(*roles):
    def auth(req: Request, credentials=bearer):
        token = req.headers.get("authorization", "")
        if not token.startswith("Bearer "):
            raise HTTPException(401)
        h = digest(token[7:])
        if secrets.compare_digest(h, digest(root)):
            role, uid = "admin", "admin"
        else:
            with closing(sqlite3.connect(db, timeout=15)) as c:
                row = c.execute(
                    "SELECT role,id FROM keys WHERE digest=?", (h,)
                ).fetchone()
            if not row:
                raise HTTPException(401)
            role, uid = row
        if role not in roles:
            raise HTTPException(403)
        return uid

    return Depends(auth)


admin = authorize("admin")
user = authorize("admin", "agent", "submit")
worker = authorize("worker", "untrusted_worker")
reader = authorize("admin", "agent", "submit", "viewer")


RETENTION = 7 * 86400


class JobSignals:
    """Publish committed changes from coordinator threads to async requests."""

    def __init__(self):
        self.lock = threading.Lock()
        self.subscribers = {}

    @contextmanager
    def subscribe(self, uid):
        event = asyncio.Event()
        listener = (asyncio.get_running_loop(), event)
        with self.lock:
            self.subscribers.setdefault(uid, set()).add(listener)
        try:
            yield event
        finally:
            with self.lock:
                self.subscribers[uid].remove(listener)
                if not self.subscribers[uid]:
                    del self.subscribers[uid]

    def publish(self, ids):
        with self.lock:
            targets = self.subscribers if ids is None else ids
            for uid in targets:
                for loop, event in self.subscribers.get(uid, ()):
                    if not loop.is_closed():
                        loop.call_soon_threadsafe(event.set)


signals = JobSignals()
MISSING_ATTEMPT = json.dumps(
    {
        "phase": "infrastructure",
        "code": "worker_attempt_missing",
        "message": "The worker reconnected without this attempt.",
        "hint": "Check for a worker restart, a second worker using the same key, and saved files before rerunning.",
    }
)


@contextmanager
def transaction(notify=(), *, inventory=None):
    c = sqlite3.connect(db, timeout=15)
    c.row_factory = sqlite3.Row
    try:
        c.execute("BEGIN IMMEDIATE")
        if coordinator_update and coordinator_update.installing:
            raise Restarting()
        now = clock()
        c.execute(
            """UPDATE jobs SET bundle='',replayable=0,inputs_until=NULL
                     WHERE inputs_until<=?""",
            (now,),
        )
        # Only an authenticated full poll can confirm that an offline worker
        # no longer has an attempt. /renew may contain a partial inventory.
        node, active = inventory or (None, ())
        expired = c.execute(
            """UPDATE jobs SET state=CASE WHEN state='stopping' THEN 'cancelled' ELSE 'lost' END,
                     ended=?,lease=NULL,reason=CASE WHEN state='stopping' THEN 'Coordinator closed the lease without stop confirmation. Check the remote process before rerunning.'
                         WHEN deadline<=? THEN 'Untrusted attempt deadline reached. Remote termination unconfirmed.'
                         WHEN hold_lease THEN 'Worker reconnected without this attempt'
                         ELSE 'Worker lease expired' END,
                     failure=CASE WHEN state='stopping' THEN NULL WHEN deadline<=? THEN ? WHEN hold_lease THEN ? ELSE ? END,
                     inputs_until=CASE WHEN state='running' AND NOT replayable THEN ? END,
                     replayable=CASE WHEN state='running' THEN 1 ELSE replayable END,
                     bundle=CASE WHEN state='running' OR replayable THEN bundle ELSE '' END
                     WHERE state IN ('running','stopping') AND (deadline<=? OR (expires<?
                     AND (state='stopping' OR NOT hold_lease OR
                          (node=? AND id NOT IN (SELECT value FROM json_each(?))))))
                     RETURNING id""",
            (
                now,
                now,
                now,
                json.dumps(
                    {
                        "phase": "infrastructure",
                        "code": "attempt_deadline",
                        "message": "Untrusted attempt exceeded its execution and transfer allowance.",
                        "hint": "Check the remote process and its side effects before rerunning.",
                    }
                ),
                MISSING_ATTEMPT,
                json.dumps(diagnose("infrastructure", None, "lease expired")),
                now + RETENTION,
                now,
                now,
                node,
                json.dumps(list(active)) if active else "[]",
            ),
        ).fetchall()
        if expired:
            c.executemany(
                """UPDATE objects SET state='deleting' WHERE job=? AND state='pending' AND kind!='source'""",
                expired,
            )
            # A late upload/log/finish may now fail. Commit only housekeeping,
            # never partial changes made by the rejected request.
            c.execute("SAVEPOINT request")
        try:
            yield c, now
        except HTTPException:
            if expired:
                c.execute("ROLLBACK TO request")
                c.commit()
                signals.publish({r[0] for r in expired})
            raise
        c.commit()
        if notify is None or notify or expired:
            signals.publish(
                None if notify is None else set(notify).union(r[0] for r in expired)
            )
    finally:
        c.close()


@contextmanager
def snapshot():
    # WAL readers let even long historical searches run alongside lease renewals.
    with closing(sqlite3.connect(db, timeout=15)) as c:
        c.row_factory = sqlite3.Row
        c.execute("BEGIN")
        yield c, clock()


@contextmanager
def status_snapshot(uid):
    # The maintenance loop normally expires leases. Preserve prompt expiry on
    # reads without acquiring the writer lock to render every detail.
    with snapshot() as (c, now):
        due = c.execute(
            """SELECT 1 FROM jobs WHERE id=? AND
               (((state='stopping' OR (state='running' AND NOT hold_lease)) AND expires<?)
               OR (ended IS NULL AND deadline<=?) OR inputs_until<=?)""",
            (uid, now, now, now),
        ).fetchone()
        if not due:
            yield c, now
            return
    with transaction():
        pass
    with snapshot() as state:
        yield state


control.register(app, transaction, admin, reader, worker, snapshot)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Key(Strict):
    role: Literal["worker", "submit", "viewer", "agent"]
    name: str = Field(min_length=1, max_length=64)
    untrusted: bool = Field(
        False,
        description="Worker keys only. Permanently require explicit targeting and non-sensitive jobs.",
    )
    allow_untrusted: bool = Field(
        False,
        description="Agent and submit keys only. Permit explicitly targeting an untrusted worker for non-sensitive jobs.",
    )


@app.post("/keys")
def issue(k: Key, who=admin):
    if k.untrusted and k.role != "worker":
        raise HTTPException(422, "Only worker keys can be marked untrusted.")
    if k.allow_untrusted and k.role not in ("agent", "submit"):
        raise HTTPException(
            422, "Only agent and submit keys can receive untrusted dispatch permission."
        )
    token = "orch_" + secrets.token_urlsafe(32)
    uid = secrets.token_hex(8)
    # A distinct role fails closed if a database is reopened on an older server.
    role = "untrusted_worker" if k.untrusted else k.role
    with transaction() as (c, _):
        c.execute(
            "INSERT INTO keys VALUES(?,?,?,?,0,NULL)",
            (uid, digest(token), role, k.name),
        )
        if k.allow_untrusted:
            c.execute("INSERT INTO untrusted_access VALUES(?)", (uid,))
    return {"id": uid, "key": token}


class UntrustedAccess(Strict):
    allow_untrusted: bool


def can_dispatch_untrusted(c, who):
    return who == "admin" or bool(
        c.execute(
            "SELECT 1 FROM untrusted_access u JOIN keys k ON k.id=u.key_id WHERE k.id=? AND k.role IN ('agent','submit')",
            (who,),
        ).fetchone()
    )


@app.post("/keys/{uid}/untrusted-access")
def set_untrusted_access(
    uid: str, access: UntrustedAccess, who=admin
) -> UntrustedAccess:
    """Admin only. Change one submitting key's permission at submission and dispatch. Running leases continue."""
    with transaction(notify=None) as (c, _):
        if not c.execute(
            "SELECT 1 FROM keys WHERE id=? AND role IN ('agent','submit')", (uid,)
        ).fetchone():
            raise HTTPException(404, "Choose an existing agent or submit key ID.")
        if access.allow_untrusted:
            c.execute("INSERT OR IGNORE INTO untrusted_access VALUES(?)", (uid,))
        else:
            c.execute("DELETE FROM untrusted_access WHERE key_id=?", (uid,))
    return access


@app.delete("/keys/{uid}")
def revoke(uid: str, who=admin, cancel_active: bool = False):
    """Cancel queued submissions and prevent retries. Optionally stop active submissions too."""
    with transaction(notify=None) as (c, now):
        key = c.execute("SELECT role FROM keys WHERE id=?", (uid,)).fetchone()
        if not key:
            raise HTTPException(
                404, "Key not found or already revoked. Check the ID in Access keys."
            )
        c.execute("DELETE FROM keys WHERE id=?", (uid,))
        if key["role"] in ("agent", "submit"):
            owned = "json_extract(spec,'$.agent.id')=?"
            cancel_pending(c, now, owned, (uid,))
            if cancel_active:
                stop_attempts(c, now, 0, owned, (uid,))
        c.execute("DELETE FROM worker_updates WHERE worker=?", (uid,))
        c.execute("DELETE FROM worker_pauses WHERE worker=?", (uid,))
        # Retain revoked agent IDs until explicitly edited. Revoking the last
        # selected key must never silently open a machine to everyone.
        c.execute("DELETE FROM worker_agents WHERE worker=?", (uid,))
        c.execute("DELETE FROM gpu_reserves WHERE worker=?", (uid,))
        c.execute("DELETE FROM untrusted_access WHERE key_id=?", (uid,))
        c.execute(
            "UPDATE jobs SET hold_lease=0 WHERE node=? AND state='running'", (uid,)
        )
        c.execute(
            """UPDATE jobs SET state='cancelled',ended=?,reason='Target worker revoked',
                     bundle=CASE WHEN replayable THEN bundle ELSE '' END
                     WHERE state='queued' AND json_extract(spec,'$.target')=?""",
            (now, uid),
        )
    return {"ok": True}


# Single coordinator. Change this only under the same writer lock as dispatch.
maintenance = threading.Event()


def dispatch_paused():
    return maintenance.is_set() or bool(
        coordinator_update and coordinator_update.draining
    )


class Maintenance(Strict):
    drain: bool


@app.post("/maintenance")
def prepare_restart(request: Maintenance, who=admin):
    """Admin only. Pause new leases until resume or restart. Existing leases continue and submissions queue."""
    with transaction(notify=None):
        if request.drain:
            maintenance.set()
        else:
            if coordinator_update and coordinator_update.draining:
                raise HTTPException(
                    409, "Cancel the coordinator update before resuming dispatch."
                )
            maintenance.clear()
    return {"draining": dispatch_paused()}


class WorkerDispatch(Strict):
    paused: bool = Field(strict=True)


@app.post("/workers/{uid}/dispatch")
def worker_dispatch(uid: str, request: WorkerDispatch, who=admin) -> WorkerDispatch:
    """Admin only. Pause or resume new assignments on one worker, including targeted jobs.
    Active attempts and heartbeats continue. This setting survives restarts."""
    with transaction(notify=None) as (c, _):
        if not c.execute(
            "SELECT 1 FROM keys WHERE id=? AND role IN ('worker','untrusted_worker')",
            (uid,),
        ).fetchone():
            raise HTTPException(404, "Unknown worker. Check the worker ID in Fleet.")
        if request.paused:
            c.execute("INSERT OR IGNORE INTO worker_pauses(worker) VALUES(?)", (uid,))
        else:
            c.execute("DELETE FROM worker_pauses WHERE worker=?", (uid,))
    return request


class ReleaseUpdate(Strict):
    version: str = Field(pattern=r"^[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}$")


class CoordinatorRelease(ReleaseUpdate):
    mode: Literal["live", "idle"] = "live"


@app.post("/releases/check")
def check_release(who=admin):
    """Check GitHub now without installing, draining or taking a database lock."""
    return releases.refresh()


@app.post("/coordinator/update", status_code=202)
def update_coordinator(request: CoordinatorRelease, who=admin):
    """Stage the latest Mac release. Live mode preserves recoverable work. Idle mode waits for all work."""
    if not coordinator_update:
        raise HTTPException(409, "Use the manual updater for this installation.")
    return coordinator_update.request(request.version, request.mode)


@app.delete("/coordinator/update")
def cancel_coordinator_update(who=admin):
    """Cancel before installation or dismiss a failure. Independent pauses remain in effect."""
    if not coordinator_update:
        raise HTTPException(409, "This installation uses manual updates.")
    coordinator_update.cancel()
    return {"ok": True}


@app.post("/workers/{uid}/update")
def queue_update(uid: str, request: ReleaseUpdate, who=admin):
    """Admin only. Pin the latest stable worker engine after current jobs and uploads finish."""
    with transaction(notify=None) as (c, _):
        return releases.queue(c, uid, request.version)


@app.delete("/workers/{uid}/update")
def cancel_update(uid: str, who=admin):
    """Admin only. Cancel a pending update or clear a failure. An installation already offered cannot be recalled."""
    with transaction(notify=None) as (c, _):
        if not c.execute(
            "DELETE FROM worker_updates WHERE worker=? AND state IN ('queued','draining','failed')",
            (uid,),
        ).rowcount:
            raise HTTPException(409, "There is no cancellable update. Refresh Fleet.")
    return {"ok": True}


# A dashboard visit is separate from ordinary bearer API access. This marker
# never grants privileges. Every change also requires the administrator key.
dashboard_marker = secrets.token_urlsafe(32)


def dashboard_request(req):
    site = req.headers.get("sec-fetch-site")
    if site:
        return site == "same-origin"
    # Some browsers omit Fetch Metadata on plain HTTP.
    try:
        return urlsplit(req.headers.get("referer", "")).netloc == req.headers["host"]
    except (ValueError, KeyError):
        return False


def selected_agents(c, worker):
    return [
        r[0]
        for r in c.execute(
            "SELECT agent FROM worker_agents WHERE worker=? ORDER BY agent", (worker,)
        )
    ]


class WorkerAgents(Strict):
    previous: list[str]
    agent_ids: list[str]


def dashboard_admin(req: Request, who=admin):
    if (
        not dashboard_request(req)
        or req.cookies.get("orchard_dashboard") != dashboard_marker
    ):
        raise HTTPException(403, "Refresh the admin dashboard before making changes.")


class ChangeRole(Strict):
    previous: Literal["submit", "agent"]
    role: Literal["submit", "agent"]


@app.post(
    "/dashboard/keys/{uid}/role",
    include_in_schema=False,
    dependencies=[Depends(dashboard_admin)],
)
def change_key_role(uid: str, change: ChangeRole):
    """Change permissions for the same identity, preserving job attribution."""
    with transaction(notify=None) as (c, _):
        row = c.execute(
            "SELECT role FROM keys WHERE id=? AND role IN ('submit','agent')", (uid,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Choose an active Agent or Submitter key.")
        if row["role"] != change.previous:
            raise HTTPException(
                409,
                "The role changed. Reopen Access keys and review it before continuing.",
            )
        if (
            change.role == "submit"
            and c.execute(
                "SELECT 1 FROM worker_agents WHERE agent=?", (uid,)
            ).fetchone()
        ):
            raise HTTPException(
                409,
                "This agent has reserved workers. Remove it from their selections in Fleet → Choose agents first.",
            )
        c.execute("UPDATE keys SET role=? WHERE id=?", (change.role, uid))
    return {"role": change.role}


@app.post(
    "/dashboard/workers/{uid}/agents",
    include_in_schema=False,
    dependencies=[Depends(dashboard_admin)],
)
def set_worker_agents(uid: str, change: WorkerAgents):
    with transaction(notify=None) as (c, _):
        if not c.execute(
            "SELECT 1 FROM keys WHERE id=? AND role IN ('worker','untrusted_worker')",
            (uid,),
        ).fetchone():
            raise HTTPException(404, "Worker removed. Refresh Fleet.")
        if sorted(change.previous) != selected_agents(c, uid):
            raise HTTPException(
                409, "This selection changed. Reopen the worker's agent settings."
            )
        ids = set(change.agent_ids)
        if ids and (
            len(ids) != len(change.agent_ids)
            or not ids.issubset(
                r[0] for r in c.execute("SELECT id FROM keys WHERE role='agent'")
            )
        ):
            raise HTTPException(
                422,
                "Choose active Agent keys. Reopen the worker's agent settings to refresh the list.",
            )
        c.execute("DELETE FROM worker_agents WHERE worker=?", (uid,))
        c.executemany(
            "INSERT INTO worker_agents(worker,agent) VALUES(?,?)",
            [(uid, agent) for agent in ids],
        )
    return {"ok": True}


class GPUReserve(Strict):
    cpu: int = Field(ge=0, le=1024, description="CPU cores held for GPU jobs.")
    ram: int = Field(ge=0, le=8192, description="GiB of host RAM held for GPU jobs.")


@app.post("/workers/{uid}/gpu-reserve")
def set_gpu_reserve(uid: str, reserve: GPUReserve, who=admin) -> GPUReserve:
    """Admin only. Hold CPU and host RAM for GPU work on this worker, including when idle. Existing jobs keep running. Send both values as zero to disable."""
    with transaction(notify=None) as (c, _):
        row = c.execute(
            "SELECT info FROM keys WHERE id=? AND role IN ('worker','untrusted_worker')",
            (uid,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Unknown worker. Check the worker ID in Fleet.")
        info = json.loads(row["info"] or "{}")
        if reserve.cpu or reserve.ram:
            if not info.get("gpu"):
                raise HTTPException(
                    409,
                    "Enable GPU jobs on this worker and wait for a heartbeat first.",
                )
            if reserve.cpu > info["cpu"] or reserve.ram > info["ram"]:
                raise HTTPException(
                    422,
                    f"Choose at most {info['cpu']} CPU and {info['ram']} GiB for this worker.",
                )
            c.execute(
                "INSERT OR REPLACE INTO gpu_reserves(worker,cpu,ram) VALUES(?,?,?)",
                (uid, reserve.cpu, reserve.ram),
            )
        else:
            c.execute("DELETE FROM gpu_reserves WHERE worker=?", (uid,))
    return reserve


def gpu_reserve(c, uid):
    row = c.execute(
        "SELECT cpu,ram FROM gpu_reserves WHERE worker=?", (uid,)
    ).fetchone()
    return dict(row) if row else {"cpu": 0, "ram": 0}


def remaining_hold(reserve, cpu, ram, gpu):
    if not gpu:
        return {"cpu": 0, "ram": 0}
    return {"cpu": min(cpu, reserve["cpu"]), "ram": min(ram, reserve["ram"])}


def charge_gpu(hold, spec):
    # Running GPU work already occupies part or all of the protected capacity.
    if spec["gpu"]:
        for key in hold:
            hold[key] = max(0, hold[key] - spec[key])


class Resources(Strict):
    cpu: int = Field(
        ge=1,
        le=1024,
        description="CPU cores reserved for scheduling. ORCHARD_CPU exposes this count. The command controls its own parallelism.",
    )
    ram: int = Field(
        ge=1,
        le=8192,
        description="Memory reservation in GiB (2^30 bytes each), exposed as ORCHARD_RAM_GIB and ORCHARD_RAM on 0.6.8+ workers. Exceeding it triggers warnings, not automatic termination.",
    )
    gpu: bool = False


ResourceName = Annotated[str, Field(pattern=f"^{projects.RESOURCE_NAME}$")]
OptionalName = Annotated[str, Field(pattern=f"^({projects.RESOURCE_NAME})?$")]


class Job(Resources):
    sensitive: bool = Field(
        True,
        description="Trusted workers only by default. To use an untrusted worker send false, specify its exact target ID and use an authorized key. Untargeted jobs always stay on trusted workers. Retries inherit this value.",
    )
    input_artifact: str = Field(
        default="",
        pattern="^([0-9a-f]{32})?$",
        description="One retained R2 artifact file ID from a succeeded or failed job submitted with this key. Read the verified scratch copy at $ORCHARD_INPUT_ARTIFACT. Independent of the project archive.",
    )
    restricted: bool = Field(
        False,
        description="Require a Restricted offline Mac worker. CPU only, no prebuilt venv or external network. Defaults to native workers. The two queues never fall back to each other.",
    )
    environment: OptionalName = Field(
        "",
        description="Prebuilt read-only Python venv name from /fleet worker environments. Omit requirements when using this.",
    )
    dataset: OptionalName = Field(
        "",
        description="Read-only dataset name from /fleet worker datasets. Read it at $ORCHARD_DATASET.",
    )
    command: str = Field(
        min_length=1,
        max_length=16384,
        description="Bash command executed in a fresh working directory at the archive root. Subdirectories are preserved. Write output files under $ORCHARD_OUTPUT for collection at completion. The worker sets ORCHARD_JOB_ID, ORCHARD_ATTEMPT, ORCHARD_CPU, ORCHARD_RAM_GIB, ORCHARD_RAM and ORCHARD_GPU.",
    )
    name: str = Field(default="Experiment", min_length=1, max_length=100)
    target: str = Field(default="", max_length=64)
    timeout: int = Field(
        default=projects.DEFAULT_TIMEOUT,
        ge=1,
        le=604800,
        description="Seconds per attempt, including project download and setup. Check timeout_warning when submitting a project with an omitted or short timeout.",
    )
    bundle: str = Field(
        default="",
        max_length=projects.INLINE_ARCHIVE // 3 * 4,
        description="Base64 ZIP or tar.gz containing up to 5,000 entries. Inline limits are 12 MiB compressed and 128 MiB expanded. Check GET /storage before encoding. For larger archives, upload via POST /sources and supply source instead.",
    )
    priority: int = Field(default=0, ge=-100, le=100)
    retries: int = Field(default=0, ge=0, le=10)
    backoff: int = Field(default=5, ge=1, le=3600)
    tags: list[
        Annotated[
            str, Field(min_length=1, max_length=48, pattern=r"^[a-zA-Z0-9_.:/-]+$")
        ]
    ] = Field(default_factory=list, max_length=16)
    keep_project: bool = Field(
        False,
        description="Retain inputs indefinitely. By default failed and lost jobs retain inputs for seven days. Successful and cancelled jobs release them.",
    )
    source: str = Field(
        default="",
        max_length=32,
        description="ID of a ZIP or tar.gz completed via /uploads/{oid}/complete with this key. Parallel jobs can share an ID from GET /sources. Set reuse_hours when staging to keep it after success or cancellation. HTTP 409 source_unavailable means check the uploading key and retention window. Omit when using bundle.",
    )

    requirements: str = Field(
        default="",
        max_length=512,
        description="Project-relative pip requirements file, installed in a fresh venv.",
    )
    tools: list[Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.+-]{1,100}$")]] = Field(
        default_factory=list, max_length=32
    )
    required: list[Annotated[str, Field(min_length=1, max_length=512)]] = Field(
        default_factory=list, max_length=256
    )


def identity(c, who):
    if who == "admin":
        return {"id": "admin", "name": "Administrator", "role": "admin"}
    row = c.execute("SELECT id,name,role FROM keys WHERE id=?", (who,)).fetchone()
    if not row:
        raise HTTPException(401)
    return dict(row)


def check_owner(c, uid, who):
    if identity(c, who)["role"] == "agent":
        row = c.execute(
            "SELECT json_extract(spec,'$.agent.id') FROM jobs WHERE id=?", (uid,)
        ).fetchone()
        if row and row[0] != who:
            raise HTTPException(403, "Agent keys can only control their own jobs.")


class RoutingError(HTTPException):
    def __init__(self, code, message, hint, field="target", status=422):
        super().__init__(status, message)
        self.code, self.hint, self.field = code, hint, field


@app.exception_handler(RoutingError)
async def routing_error(req, exc):
    return failure(
        exc.status_code,
        exc.detail,
        code=exc.code,
        hint=exc.hint,
        field="body." + exc.field,
    )


def check_route(c, spec, who):
    target = spec["target"]
    if not target:
        return False
    row = c.execute(
        "SELECT role FROM keys WHERE id=? AND role IN ('worker','untrusted_worker')",
        (target,),
    ).fetchone()
    if not row:
        raise HTTPException(422, "Unknown worker. Choose a different worker.")
    agents = selected_agents(c, target)
    if agents and who not in agents:
        raise RoutingError(
            "worker_reserved",
            "This worker is reserved for other agents.",
            "Choose another worker, omit the target, or ask an administrator to select your Agent key in Fleet.",
            status=403,
        )
    if row["role"] == "worker":
        return False
    if spec.get("sensitive", True) or spec.get("restricted"):
        raise RoutingError(
            "trusted_worker_required",
            "Sensitive and restricted jobs require a trusted worker.",
            "Select a trusted worker. Only for reviewed, non-sensitive native work, submit a new job with sensitive=false (--no-sensitive) and an explicit target.",
        )
    if not can_dispatch_untrusted(c, who):
        raise RoutingError(
            "untrusted_access_denied",
            "This key cannot use untrusted workers.",
            "Choose a trusted worker or ask an administrator to enable untrusted dispatch for this key in Access keys.",
            status=403,
        )
    return True


def enqueue(c, now, spec, bundle, who, parent=None, *, timeout=None):
    original = spec.get("input_owner", spec.get("agent", {}).get("id"))
    spec["agent"] = identity(c, who)
    spec.setdefault("sensitive", True)
    spec["untrusted"] = check_route(c, spec, who)
    if parent and spec["untrusted"] and who not in ("admin", original):
        raise RoutingError(
            "untrusted_retry_denied",
            "Only the owner or administrator can send this job to an untrusted host.",
            "Use a trusted worker or submit a new job with your own reviewed inputs.",
            status=403,
        )
    if oid := spec.get("input_artifact"):
        # Reserve under the same write lock as cleanup, including on /retry.
        info = store.artifact_input(c, now, oid, who)
        if not info:
            raise HTTPException(
                422,
                "Input artifact unavailable. Use a retained R2 artifact file ID with SHA-256 within the file limit from a succeeded or failed job submitted with this same key. Choose a file from the intended attempt, excluding logs and project uploads.",
            )
        if info["sensitive"] and not spec["sensitive"]:
            raise RoutingError(
                "sensitive_artifact",
                "The input artifact came from a sensitive job.",
                "Keep this job sensitive on trusted workers or omit the file.",
                "input_artifact",
            )
        if info["untrusted"] and not spec["untrusted"]:
            raise RoutingError(
                "untrusted_artifact",
                "An untrusted worker produced this file.",
                "Verify it independently before re-uploading reviewed data. Automatic reuse on trusted workers is blocked.",
                "input_artifact",
            )
        spec["artifact_info"] = info
    if not parent:
        update_timeout_warning(spec, timeout)
    if bundle or spec.get("source"):
        spec.setdefault("input_owner", who if not parent else "admin")
    uid = secrets.token_hex(10)
    replayable = not (bundle or spec.get("source")) or spec.get("keep_project", False)
    c.execute(
        """INSERT INTO jobs(id,created,spec,bundle,state,parent,replayable)
                 VALUES(?,?,?,?,'queued',?,?)""",
        (uid, now, json.dumps(spec), bundle, parent, replayable),
    )
    result = {"id": uid}
    if spec.get("timeout_warning"):
        result["timeout_warning"] = spec["timeout_warning"]
    return result


validation_slots = threading.BoundedSemaphore(2)


def validate_project(bundle, source, who, required, retained=False):
    if bundle:
        with validation_slot():
            try:
                data = base64.b64decode(bundle, validate=True)
            except ValueError as exc:
                raise projects.InvalidProject(
                    "Invalid base64 in bundle.",
                    "Base64-encode the archive bytes without line breaks.",
                ) from exc
            return projects.inspect_project(io.BytesIO(data), required=required)
    store.require()
    with snapshot() as (c, now):
        if retained:
            row = c.execute(
                "SELECT * FROM objects WHERE id=? AND kind='source' AND state='ready'",
                (source,),
            ).fetchone()
            if not row:
                raise HTTPException(
                    409,
                    "Original project unavailable. Submit a new job with the project.",
                )
        else:
            row = storage.require_source(c, now, source, who, metadata=True)
    if row["size"] > store.file_limit:
        raise HTTPException(413, "Project exceeds the R2 per-file limit")
    # Already validated archives only need metadata checks. A parallel sweep
    # should not compete for the two download and decompression slots.
    project = json.loads(row["validation"]) if row["validation"] else None
    if projects.checked_manifest(project):
        projects.check_required(set(project.pop("paths")), required)
        if project["bytes"] > store.file_limit:
            raise HTTPException(413, "Expanded project exceeds the current R2 limit")
        return project
    # Older uploads may not have validation metadata.
    with validation_slot():
        return inspect_upload(row, required)


def inspect_upload(row, required=(), *, include_paths=False):
    # Never hold a SQLite transaction while fetching or decompressing a project.
    with tempfile.TemporaryFile() as tmp:
        if shutil.disk_usage(tempfile.gettempdir()).free < row["size"] + 1024**3:
            raise HTTPException(
                503,
                "Insufficient coordinator scratch space to validate the project. Free disk space or submit a smaller archive.",
            )
        sha = hashlib.sha256()
        with closing(
            store.client.get_object(**store.params(row["id"]))["Body"]
        ) as body:
            while chunk := body.read(projects.CHUNK):
                if tmp.tell() + len(chunk) > row["size"]:
                    raise projects.InvalidProject("Project exceeds declared size.")
                sha.update(chunk)
                tmp.write(chunk)
        if tmp.tell() != row["size"] or (
            row["sha256"] and sha.hexdigest() != row["sha256"]
        ):
            raise projects.InvalidProject(
                "Project length or SHA-256 mismatch.",
                "Rebuild and upload the original project.",
            )
        tmp.seek(0)
        project = projects.inspect_project(
            tmp, store.file_limit, required=required, include_paths=include_paths
        )
        project["sha256"] = sha.hexdigest()
        return project


@contextmanager
def validation_slot():
    if not validation_slots.acquire(timeout=2):
        raise HTTPException(
            503,
            "Both archive validators are busy. Retry with the same upload in a few seconds.",
        )
    try:
        yield
    except OSError as e:
        raise HTTPException(
            503,
            "Could not read the project. Check coordinator scratch space and storage connectivity.",
        ) from e
    finally:
        validation_slots.release()


def validate_upload(row, sha256):
    with validation_slot():
        return inspect_upload(dict(row, sha256=sha256), include_paths=True)


async def protect_transfer():
    if coordinator_update:
        with coordinator_update.transfer():
            yield
    else:
        yield


storage.register(
    app,
    store,
    transaction,
    admin,
    user,
    worker,
    reader,
    authorize("worker", "untrusted_worker", "admin", "agent", "submit"),
    validate_upload,
    ErrorResponse,
    snapshot,
    protect_transfer,
)


def update_timeout_warning(spec, seconds):
    spec.pop("timeout_warning", None)
    if spec.get("project") or spec.get("artifact_info"):
        size = spec.get("project", {}).get("bytes", 0) + spec.get(
            "artifact_info", {}
        ).get("size", 0)
        warning = projects.timeout_warning(seconds, {"bytes": size})
        if warning:
            spec["timeout_warning"] = warning


@app.post("/jobs", responses={200: {"model": Submitted}})
def submit(j: Job, who=user):
    """Validate a ZIP or tar.gz in bundle (base64) or source (completed R2 upload) before queuing."""
    if j.restricted and (j.gpu or j.environment):
        raise HTTPException(
            422,
            "Restricted jobs need CPU execution without a prebuilt Python environment. Remove gpu and environment, and package dependencies locally.",
        )
    try:
        projects.check_resources(j.environment, j.dataset, j.requirements)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if j.source and j.bundle:
        raise HTTPException(
            422, "Choose either source or bundle. Omit the other field."
        )
    if not j.command.strip() or "\0" in j.command:
        raise HTTPException(
            422, "Provide a nonempty Bash command without NUL characters."
        )
    spec = j.model_dump(exclude={"bundle"})
    if j.input_artifact and not store.enabled:
        raise HTTPException(
            422,
            "Input artifacts require R2. Omit input_artifact or use an R2 coordinator.",
        )
    required = j.required + ([j.requirements] if j.requirements else [])
    if j.source or j.bundle:
        spec["project"] = validate_project(j.bundle, j.source, who, required)
    elif required:
        raise projects.InvalidProject("Declared dependencies need a project archive.")
    with transaction() as (c, now):
        if j.source:
            storage.require_source(c, now, j.source, who)
        job = enqueue(
            c,
            now,
            spec,
            j.bundle,
            who,
            timeout=j.timeout if "timeout" in j.model_fields_set else None,
        )
        if j.source:
            c.execute(
                """UPDATE objects SET job=coalesce(job,?),sha256=? WHERE id=?""",
                (job["id"], spec["project"]["sha256"], j.source),
            )
        return job


class Resize(Strict):
    cpu: int | None = Field(None, ge=1, le=1024)
    timeout: int | None = Field(
        None,
        ge=1,
        le=604800,
        description="New per-attempt timeout in seconds, including preparation.",
    )
    ram: int | None = Field(
        None, ge=1, le=8192, description="New memory reservation in GiB."
    )


@app.post("/jobs/{uid}/resources")
def resize(uid: str, opts: Resize, who=user):
    """Adjust a queued job's reservation or timeout before first dispatch without cancelling or uploading again."""
    changes = opts.model_dump(exclude_none=True)
    if not changes:
        raise HTTPException(
            422,
            "Supply cpu in cores, ram in whole GiB or timeout in seconds to change a queued job.",
        )
    with transaction(notify=(uid,)) as (c, now):
        row = c.execute(
            "SELECT spec,state,attempt FROM jobs WHERE id=?", (uid,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Job not found")
        check_owner(c, uid, who)
        if row["state"] != "queued" or row["attempt"] != 1:
            raise HTTPException(
                409,
                "Only queued jobs before their first attempt can change reservation or timeout. Check the job state.",
            )
        spec = json.loads(row["spec"])
        spec.update(changes)
        if "timeout" in changes:
            update_timeout_warning(spec, changes["timeout"])
        c.execute("UPDATE jobs SET spec=? WHERE id=?", (json.dumps(spec), uid))
        return {
            "id": uid,
            "cpu": spec["cpu"],
            "ram": spec["ram"],
            "timeout": spec["timeout"],
            "timeout_warning": spec.get("timeout_warning"),
            "waiting": waiting(dict(spec, ready=0), workers(c, now), now),
        }


class Retry(Strict):
    target: str | None = Field(default=None, max_length=64)


@app.post("/jobs/{uid}/retry", responses={200: {"model": Submitted}})
def retry(uid: str, opts: Retry, who=user):
    with transaction() as (c, now):
        r = c.execute(
            "SELECT spec,bundle,ended,replayable FROM jobs WHERE id=?", (uid,)
        ).fetchone()
        if not r:
            raise HTTPException(404, "Job not found")
        if r["ended"] is None:
            raise HTTPException(409, "Wait for the job to finish")
        if not r["replayable"]:
            raise HTTPException(
                409, "Original inputs unavailable. Submit a new job with the project."
            )
        spec = json.loads(r["spec"])
        check_owner(c, uid, who)
    # Inputs from earlier releases predate the format check. Only use a source
    # taken from the authorized, retained job, never a client-provided ID.
    if r["bundle"] or spec.get("source"):
        required = list(spec.get("required", []))
        if spec.get("requirements"):
            required.append(spec["requirements"])
        spec["project"] = validate_project(
            r["bundle"], spec.get("source"), who, required, retained=True
        )
    if opts.target is not None:
        spec["target"] = opts.target
    with transaction() as (c, now):
        if not c.execute(
            "SELECT 1 FROM jobs WHERE id=? AND replayable=1", (uid,)
        ).fetchone():
            raise HTTPException(
                409, "Inputs expired during validation. Upload the project again."
            )
        # Validation can outlast a Submitter → Agent change. Recheck under the enqueue lock.
        check_owner(c, uid, who)
        return enqueue(c, now, spec, r["bundle"], who, uid)


columns = "attempt,ready,grace,id,created,spec,state,node,code,started,ended,parent,reason,replayable,inputs_until,failure,memory_warning,hold_lease,expires"


def describe_lease(item, now):
    expires = item.pop("expires")
    item["hold_lease"] = bool(item["hold_lease"] and item["state"] == "running")
    item["awaiting_worker"] = item["hold_lease"] and expires < now
    if item["awaiting_worker"]:
        item["waiting"] = "Waiting for worker to reconnect · Do not resubmit"


def unpack(row, c, now):
    item = dict(row)
    describe_lease(item, now)
    item.update(tags=[], priority=0, retries=0, backoff=5)
    item.update(json.loads(item.pop("spec")))
    item.setdefault("sensitive", True)
    item.setdefault("untrusted", False)
    item["replayable"] = bool(item["replayable"])
    if item["ended"] and item.get("input_artifact"):
        item["project_retained"] = bool(item.get("project") and item["replayable"])
        item["artifact_available"] = (
            store.artifact_input(c, now, item["input_artifact"], item["agent"]["id"])
            is not None
        )
        item["replayable"] &= item["artifact_available"]
    warning = item.get("memory_warning")
    item["memory_warning"] = (
        json.loads(warning) if warning and item["state"] == "running" else None
    )
    if item["failure"]:
        item["failure"] = json.loads(item["failure"])
    elif item["state"] in ("failed", "lost") and "log" in item:
        item["failure"] = diagnose(
            "execution" if item["state"] == "failed" else "infrastructure",
            item["code"],
            item["log"] + " " + (item["reason"] or ""),
        )
    return item


def availability(node, now):
    if not node["seen"]:
        return "pending", "Waiting for the first heartbeat."
    if node.get("drain") == "disconnected":
        return (
            "disconnected",
            "Worker drained and disconnected. Reconnect in Orchard Worker.",
        )
    if node["seen"] <= now - 20:
        if node.get("drain") == "draining":
            return (
                "offline",
                "Heartbeat expired during drain. Check the worker before restarting jobs.",
            )
        return (
            "offline",
            "No heartbeat for 20 seconds. Check the worker and its connection.",
        )
    if node.get("drain") == "draining":
        return "draining", "Finishing active jobs and uploads before disconnecting."
    if node.get("dispatch_paused"):
        return "paused", "New jobs paused by an admin. Resume in Fleet."
    if node.get("paused"):
        return "paused", "New jobs paused. Resume in Orchard Worker."
    return "online", ""


def workers(c, now):
    nodes = {}
    updates = {
        row["worker"]: dict(row)
        for row in c.execute("SELECT worker,version,state,problem FROM worker_updates")
    }
    for row in c.execute(
        """SELECT id,name,role,seen,info,r.cpu AS reserved_cpu,r.ram AS reserved_ram,
           EXISTS(SELECT 1 FROM worker_pauses WHERE worker=keys.id) AS dispatch_paused
           FROM keys LEFT JOIN gpu_reserves r ON r.worker=keys.id WHERE role IN ('worker','untrusted_worker')"""
    ):
        k = dict(row)
        k.update(json.loads(k.pop("info") or "{}"))
        k["dispatch_paused"] = bool(row["dispatch_paused"])
        k["paused"] = k["dispatch_paused"] or k.get("paused", False)
        k["running_jobs"] = k["stopping_jobs"] = k["awaiting_jobs"] = 0
        k.setdefault("worker_version", "")
        k["update"] = updates.get(k["id"])
        k["untrusted"] = row["role"] == "untrusted_worker"
        k["role"] = "worker"
        k["availability"], k["availability_reason"] = availability(k, now)
        k["online"] = k["availability"] in ("online", "paused", "draining")
        k["used"] = {"cpu": 0, "ram": 0, "gpu": 0}
        k["gpu_reserve"] = {
            "cpu": k.pop("reserved_cpu") or 0,
            "ram": k.pop("reserved_ram") or 0,
        }
        k["gpu_hold"] = remaining_hold(
            k["gpu_reserve"], k.get("cpu", 0), k.get("ram", 0), k.get("gpu")
        )
        k["agent_ids"] = []
        nodes[k["id"]] = k
    for row in c.execute(
        "SELECT worker,agent FROM worker_agents ORDER BY worker,agent"
    ):
        if row["worker"] in nodes:
            nodes[row["worker"]]["agent_ids"].append(row["agent"])
    for r in c.execute(
        "SELECT node,spec,state,hold_lease,expires FROM jobs WHERE ended IS NULL AND node IS NOT NULL"
    ):
        if r["node"] in nodes:
            if r["state"] == "stopping":
                nodes[r["node"]]["stopping_jobs"] += 1
            elif r["hold_lease"] and r["expires"] < now:
                nodes[r["node"]]["awaiting_jobs"] += 1
            else:
                nodes[r["node"]]["running_jobs"] += 1
            used = nodes[r["node"]]["used"]
            spec = json.loads(r["spec"])
            charge_gpu(nodes[r["node"]]["gpu_hold"], spec)
            for key in used:
                used[key] += spec[key]
    return nodes


def needs_setup(j):
    return (
        j.get("project", {}).get("format") == "tar.gz"
        or j.get("requirements")
        or j.get("tools")
    )


DISPATCH_ORDER = """ FROM jobs WHERE state='queued' AND ready<=?
    ORDER BY coalesce(json_extract(spec,'$.priority'),0) DESC,created,rowid"""


def describe_queue(c, now, jobs, nodes):
    queued = [job for job in jobs if job["state"] == "queued"]
    if not queued:
        return
    # One ranking per snapshot, independent of history filters and pagination.
    ranks = {
        row[0]: n
        for n, row in enumerate(c.execute("SELECT id" + DISPATCH_ORDER, (now,)), 1)
    }
    for job in queued:
        if dispatch_paused():
            job["waiting"] = "Dispatch paused for coordinator maintenance"
        elif job.get("untrusted") and not can_dispatch_untrusted(c, job["agent"]["id"]):
            job["waiting"] = (
                "Untrusted dispatch permission removed. Cancel this job or ask an admin to restore access."
            )
        else:
            job["waiting"] = waiting(job, nodes, now)
        job["queue_size"] = len(ranks)
        if job["id"] in ranks:
            job["queue_position"] = ranks[job["id"]]


def waiting(j, nodes, now):
    if j["ready"] > now:
        return f"Retry in {int(j['ready'] - now) + 1}s"
    if j["target"] and j["target"] not in nodes:
        return "Target worker unavailable"
    pool = [nodes[j["target"]]] if j["target"] else list(nodes.values())
    if not pool:
        return "No workers registered"
    if not j["target"]:
        pool = [n for n in pool if not n["untrusted"]]
        if not pool:
            return "No trusted workers. Any worker only selects trusted machines."
    owner = j.get("agent", {}).get("id")
    pool = [n for n in pool if not n["agent_ids"] or owner in n["agent_ids"]]
    if not pool:
        return "Reserved for other agents. Choose another worker or ask an admin to change agent access in Fleet."
    candidates = [n for n in pool if n["online"]]
    if not candidates:
        if len(pool) == 1 and pool[0]["seen"]:
            return pool[0]["availability_reason"]
        return "Target worker offline" if j["target"] else "No workers online"
    for test, reason in [
        (
            lambda n: n.get("restricted", False) == j.get("restricted", False),
            "Needs a Restricted offline worker. Check the worker mode and target."
            if j.get("restricted")
            else "Needs a native worker. Check the worker mode and target.",
        ),
        (
            lambda n: n["availability"] != "draining",
            "Eligible workers draining before disconnect",
        ),
        (
            lambda n: not n["dispatch_paused"],
            "New jobs paused by an admin. Resume the worker in Fleet or choose another worker.",
        ),
        (
            lambda n: not n.get("update") or n["update"]["state"] == "current",
            "Eligible workers held for an update",
        ),
        (lambda n: not n["paused"], "Eligible workers paused"),
        (lambda n: not store.enabled or n.get("r2"), "Update the worker for R2"),
        (
            lambda n: not j.get("input_artifact") or n.get("artifact_inputs"),
            "Update the worker to 0.6.12+ for R2 artifact inputs",
        ),
        (
            lambda n: not j.get("retries") or n.get("observations"),
            "Update the worker for retries",
        ),
        (
            lambda n: not needs_setup(j) or n.get("projects"),
            "Update the worker to 0.6+ for tar.gz and dependency setup",
        ),
        (
            lambda n: (
                not j.get("environment")
                or j["environment"] in n.get("environments", [])
            ),
            f"No eligible worker offers Python environment {j.get('environment')}. Check names in /fleet.",
        ),
        (
            lambda n: not j.get("dataset") or j["dataset"] in n.get("datasets", []),
            f"No eligible worker offers dataset {j.get('dataset')}. Check names in /fleet.",
        ),
        (lambda n: not j["gpu"] or n["gpu"], "Needs a GPU-enabled worker"),
        (lambda n: n["cpu"] >= j["cpu"], "Needs more CPU cores"),
        (lambda n: n["ram"] >= j["ram"], "Needs more memory"),
    ]:
        candidates = [n for n in candidates if test(n)]
        if not candidates:
            return reason
    deficits = []
    for node in candidates:
        missing = []
        for key, unit in (("ram", "GiB"), ("cpu", "CPU"), ("gpu", "GPU")):
            free = max(0, int(node[key]) - node["used"][key])
            held = 0 if j["gpu"] else node["gpu_hold"].get(key, 0)
            if j[key] > free - held:
                missing.append(
                    f"{int(j[key])} {unit} requested, {max(0, free - held)} of {int(node[key])} {unit} free"
                    + (
                        f" for CPU-only jobs ({held} {unit} reserved for GPU jobs)"
                        if held
                        else ""
                    )
                )
        if not missing:
            return "Waiting for next poll"
        deficits.append((len(missing), node["name"], ", ".join(missing)))
    _, name, reason = min(deficits)
    return f"Waiting for free capacity on {name} · {reason}"


@app.get("/fleet")
def fleet(
    req: Request,
    response: Response,
    who=reader,
    compact: bool = Query(
        False,
        description="Return job states only for the dashboard counters. Read /jobs for paginated detail.",
    ),
):
    """Worker keys include availability (pending, online, paused, draining, disconnected or offline), availability_reason and the last heartbeat timestamp in seen. A stale heartbeat cannot establish why a worker went offline. gpu_reserve is configured CPU and host GiB for GPU jobs. Subtract gpu_hold in addition to used for CPU-only placement."""
    with snapshot() as (c, now):
        nodes = workers(c, now)
        keys = list(nodes.values())
        if who == "admin":
            keys.extend(
                dict(r, allow_untrusted=bool(r["allow_untrusted"]))
                for r in c.execute(
                    "SELECT id,name,role,seen,id IN (SELECT key_id FROM untrusted_access) AS allow_untrusted FROM keys WHERE role NOT IN ('worker','untrusted_worker')"
                )
            )
        role = (
            "admin"
            if who == "admin"
            else c.execute("SELECT role FROM keys WHERE id=?", (who,)).fetchone()
        )
        if not role:
            raise HTTPException(401)
        fields = "id,state" if compact else columns
        jobs = [
            dict(r) if compact else unpack(r, c, now)
            for r in c.execute(f"""SELECT {fields} FROM jobs WHERE ended IS NULL
            OR id IN (SELECT id FROM jobs WHERE ended IS NOT NULL ORDER BY ended DESC LIMIT 100)
            ORDER BY created DESC""")
        ]
        if not compact:
            describe_queue(c, now, jobs, nodes)
        for node in nodes.values():
            agents = node["agent_ids"]
            node["agent_reserved"] = bool(agents)
            node["agent_allowed"] = not agents or who in agents
            if who != "admin":
                del node["agent_ids"]
        if (
            who == "admin"
            and compact
            and dashboard_request(req)
            and req.cookies.get("orchard_dashboard") != dashboard_marker
        ):
            response.set_cookie(
                "orchard_dashboard",
                dashboard_marker,
                httponly=True,
                samesite="strict",
                secure=req.url.scheme == "https",
            )
        draining = dispatch_paused()
        return {
            "storage": store.summary(c),
            "linux_download": LINUX_BUNDLE.is_file(),
            "coordinator_version": app.version,
            "coordinator_update": coordinator_update.describe(c)
            if coordinator_update
            else None,
            "draining": draining,
            "pending_uploads": c.execute(
                "SELECT count(*) FROM objects WHERE state='pending'"
            ).fetchone()[0]
            if draining
            else None,
            "release": releases.latest,
            "worker_trust": True,
            "role_changes": who == "admin",
            "allow_untrusted": can_dispatch_untrusted(c, who),
            "keys": keys,
            "jobs": jobs,
            "key_id": who,
            "admin": who == "admin",
            "role": "admin" if who == "admin" else role["role"],
            "now": now,
        }


@app.get("/jobs", responses={200: {"model": History}})
def history(
    q: str = Query("", max_length=512),
    agent: str = Query("", max_length=64),
    tag: str = Query("", max_length=48),
    state: str = Query("", max_length=24),
    node: str = Query("", max_length=64),
    since: float = Query(0, ge=0),
    until: float = Query(253402300799, ge=0),
    offset: int = Query(0, ge=0, le=2**63 - 1),
    limit: int = Query(25, ge=1, le=100),
    who=reader,
):
    """Search job names, commands, IDs, workers and tags. Dates use Unix seconds."""
    clauses = ["created BETWEEN ? AND ?"]
    args = [since, until]
    if state == "finished":
        clauses.append("ended IS NOT NULL")
    elif state:
        clauses.append("state=?")
        args.append(state)
    if node:
        clauses.append("coalesce(node,json_extract(spec,'$.target'))=?")
        args.append(node)
    if agent:
        clauses.append(
            "(json_extract(spec,'$.agent.id')=? OR json_extract(spec,'$.agent.name')=?)"
        )
        args.extend([agent, agent])
    if tag:
        clauses.append("EXISTS(SELECT 1 FROM json_each(spec,'$.tags') WHERE value=?)")
        args.append(tag)
    if q:
        clauses.append("""instr(lower(id||' '||coalesce(json_extract(spec,'$.agent'),'')||' '||json_extract(spec,'$.name')||' '||json_extract(spec,'$.command')||
          ' '||coalesce(json_extract(spec,'$.tags'),'')||' '||coalesce(node,json_extract(spec,'$.target'),'')||
          ' '||coalesce((SELECT name FROM keys WHERE keys.id=coalesce(jobs.node,json_extract(jobs.spec,'$.target'))),'')),lower(?))>0""")
        args.append(q)
    where = " AND ".join(clauses)
    with snapshot() as (c, now):
        total = c.execute("SELECT count(*) FROM jobs WHERE " + where, args).fetchone()[
            0
        ]
        rows = c.execute(
            f"SELECT {columns} FROM jobs WHERE {where} ORDER BY created DESC,id DESC LIMIT ? OFFSET ?",
            [*args, limit, offset],
        )
        jobs = [unpack(r, c, now) for r in rows]
        nodes = workers(c, now)
        describe_queue(c, now, jobs, nodes)
        return {
            "jobs": jobs,
            "total": total,
            "next": offset + limit if offset + limit < total else None,
        }


@app.get("/jobs/{uid}", responses={200: {"model": JobDetail}})
def detail(uid: str, who=reader):
    with status_snapshot(uid) as (c, now):
        return job_detail(c, now, uid)


def job_detail(c, now, uid):
    r = c.execute(
        f"SELECT {columns},log,result IS NOT NULL AS output FROM jobs WHERE id=?",
        (uid,),
    ).fetchone()
    if not r:
        raise HTTPException(404, "Job not found")
    j = unpack(r, c, now)
    j["attempts"] = [
        dict(a)
        for a in c.execute(
            "SELECT attempt,node,started,ended,code,state,reason FROM attempts WHERE job=? ORDER BY attempt",
            (uid,),
        )
    ]
    for a in j["attempts"]:
        if a["attempt"] == j["attempt"]:
            a["failure"] = j["failure"]
        else:
            entry = c.execute(
                "SELECT data FROM attempt_failures WHERE job=? AND attempt=?",
                (uid, a["attempt"]),
            ).fetchone()
            a["failure"] = json.loads(entry[0]) if entry else None
    j["files"] = store.files(c, uid, j["attempt"])
    j["inline"] = bool(j["output"])
    j["output"] = j["inline"] or any(f["kind"] == "artifact" for f in j["files"])
    if j["state"] == "queued":
        describe_queue(c, now, [j], workers(c, now))
    return j


def wait_snapshot(uid, who, *, full=False):
    # One consistent read, with no write lock or open connection while idle.
    with snapshot() as (c, now):
        if (
            who != "admin"
            and not c.execute("SELECT 1 FROM keys WHERE id=?", (who,)).fetchone()
        ):
            raise HTTPException(401, "Access key revoked during wait")
        row = c.execute(
            """SELECT state,ended,attempt,log,memory_warning,hold_lease,expires,
               coalesce(json_extract(spec,'$.sensitive'),1) AS sensitive,
               coalesce(json_extract(spec,'$.untrusted'),0) AS untrusted FROM jobs WHERE id=?""",
            (uid,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Job not found")
        if full or row["ended"] is not None or row["state"] == "queued":
            return job_detail(c, now, uid)
        update = dict(row)
        describe_lease(update, now)
        for flag in ("sensitive", "untrusted"):
            update[flag] = bool(update[flag])
        warning = update["memory_warning"]
        update["memory_warning"] = (
            json.loads(warning) if warning and row["state"] == "running" else None
        )
        update["id"] = uid
        return update


async def wait_changes(uid, who, timeout, request=None):
    """Subscribe before reading so a finish cannot fall between the read and sleep."""
    clock = asyncio.get_running_loop().time
    deadline = clock() + timeout if timeout is not None else None
    with signals.subscribe(uid) as changed:
        previous = None
        heartbeat_at = clock() + 10
        while True:
            changed.clear()
            if coordinator_update and coordinator_update.installing:
                raise Restarting()
            expired = deadline is not None and clock() >= deadline
            job = await asyncio.to_thread(wait_snapshot, uid, who, full=expired)
            if job["ended"] is not None:
                yield "job.finished", job
                return
            if expired:
                yield "wait.timeout", job
                return
            # Keep updates small. The terminal event always includes the full detail.
            update = {
                k: job.get(k)
                for k in (
                    "id",
                    "attempt",
                    "state",
                    "ended",
                    "waiting",
                    "hold_lease",
                    "awaiting_worker",
                    "queue_position",
                    "queue_size",
                    "log",
                    "memory_warning",
                    "sensitive",
                    "untrusted",
                )
            }
            if update != previous:
                yield "job.update", update
                previous = update
                heartbeat_at = clock() + 10
            # Periodic recheck covers other coordinator processes and missed signals.
            while not changed.is_set():
                if request is not None and await request.is_disconnected():
                    return
                remaining = (
                    min(heartbeat_at, deadline)
                    if deadline is not None
                    else heartbeat_at
                ) - clock()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait_for(
                        changed.wait(),
                        min(1, remaining) if request is not None else remaining,
                    )
                except TimeoutError:
                    pass
            if clock() >= heartbeat_at:
                yield "heartbeat", None
                heartbeat_at = clock() + 10


async def stream_wait(uid, who, timeout):
    try:
        async for event, data in wait_changes(uid, who, timeout):
            if event == "heartbeat":
                yield ": keep-alive\n\n"
            else:
                yield f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"
    except Restarting:
        body = failure(
            503,
            "Coordinator restarting.",
            code="coordinator_restarting",
            hint="Reconnect to the same job.",
        ).body.decode()
        yield f"event: error\ndata: {body}\n\n"
    except HTTPException as exc:
        # The HTTP headers are already on the wire. Carry the normal error envelope.
        body = failure(exc.status_code, exc.detail).body.decode()
        yield f"event: error\ndata: {body}\n\n"


@app.get(
    "/jobs/{uid}/wait",
    responses={
        200: {
            "model": JobDetail,
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        },
        202: {
            "model": JobDetail,
            "description": "Wait deadline reached. Job is still active.",
        },
    },
)
async def wait_for_job(
    uid: str,
    request: Request,
    who=reader,
    timeout: float | None = Query(
        None,
        ge=0,
        le=604800,
        allow_inf_nan=False,
        description="Optional wait limit in seconds. Does not cancel the job.",
    ),
    stream: bool = Query(
        False, description="Stream job.update and job.finished as server-sent events."
    ),
):
    """Wait across automatic retries. Returns final detail and files, or HTTP 202 with current detail on timeout.
    With stream=true, the last event is job.finished, wait.timeout or error. Disconnecting leaves the job running."""
    if stream:
        await asyncio.to_thread(wait_snapshot, uid, who)
        return StreamingResponse(
            stream_wait(uid, who, timeout),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no"},
        )
    async for event, job in wait_changes(uid, who, timeout, request):
        if event == "job.finished":
            return job
        if event == "wait.timeout":
            return JSONResponse(job, status_code=202)
    return Response(status_code=499)


@app.get("/jobs/{uid}/inputs")
def inputs(uid: str, who=user):
    """Original submitting key or admin only. Returns inline base64 bundle or a temporary R2 link."""
    with status_snapshot(uid) as (c, _):
        row = c.execute(
            "SELECT spec,bundle,replayable,ended FROM jobs WHERE id=?", (uid,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Job not found")
        spec = json.loads(row["spec"])
        if who != "admin" and who != spec.get("input_owner"):
            raise HTTPException(
                403,
                "Only the original project owner or administrator can retrieve inputs.",
            )
        if row["ended"] and row["replayable"]:
            if row["bundle"]:
                return {"bundle": row["bundle"]}
            if spec.get("source"):
                project = c.execute(
                    "SELECT * FROM objects WHERE id=? AND kind='source' AND state='ready'",
                    (spec["source"],),
                ).fetchone()
                if project:
                    return store.get(project)
        raise HTTPException(
            409,
            "No retained archive. Download after a failed job or submit with keep_project.",
        )


@app.get("/jobs/{uid}/files")
def attempt_files(
    uid: str,
    attempt: int = Query(0, ge=0, le=11),
    signed: bool = Query(
        False,
        description="Include private 15-minute download URLs for all retained artifacts and logs. Do not log or share these URLs.",
    ),
    who=reader,
):
    """List retained R2 files for one execution, defaulting to the current attempt."""
    with snapshot() as (c, _):
        row = control.job_row(c, uid)
        entries = store.files(c, uid, attempt or row["attempt"])
    if signed:
        for entry in entries:
            entry["url"] = store.get(entry)["url"]
    return entries


@app.get("/jobs/{uid}/output")
def output(uid: str, who=reader):
    """Download the inline ZIP. R2 jobs publish individual files at /jobs/{uid}/files even on failure. Workers from 0.6.17 also collect partial output on execution timeout. Files may be incomplete."""
    with snapshot() as (c, _):
        r = c.execute(
            "SELECT result,ended,attempt FROM jobs WHERE id=?", (uid,)
        ).fetchone()
        if not r:
            raise HTTPException(404, "Job not found")
        if not r[0]:
            files = f"/jobs/{uid}/files"
            if any(f["kind"] == "artifact" for f in store.files(c, uid, r["attempt"])):
                return failure(
                    404,
                    f"Outputs are stored in R2. List them at GET {files}.",
                    code="r2_output",
                    hint=f"Use orchard-agent output {uid} results.zip or GET {files}?signed=true.",
                )
            message = (
                "Job has no retained output files."
                if r["ended"] is not None
                else "Job has not yet published output."
            )
            return failure(
                404,
                message,
                code="no_output",
                hint=f"Check GET {files} and the job log. Write results under $ORCHARD_OUTPUT.",
            )
    try:
        with validation_slot():
            raw = decode_result(r[0])
    except (ValueError, TypeError):
        return failure(
            422,
            "The saved inline output is not a valid ZIP.",
            code="invalid_result",
            hint="Check retained files or run the job again to regenerate outputs.",
        )
    return Response(raw, media_type="application/zip")


class Cancel(Strict):
    grace: int = Field(
        0,
        ge=0,
        le=60,
        description="Seconds from SIGTERM to SIGKILL. Zero kills immediately.",
    )


class Priority(Strict):
    priority: int = Field(ge=-100, le=100)


@app.post("/jobs/{uid}/priority", responses={200: {"model": Priority}})
def prioritize(uid: str, body: Priority, who=user):
    """Reorder a queued job without preempting running work."""
    with transaction() as (c, _):
        check_owner(c, uid, who)
        control.job_row(c, uid)
        if not c.execute(
            "UPDATE jobs SET spec=json_set(spec,'$.priority',?) WHERE id=? AND state='queued'",
            (body.priority, uid),
        ).rowcount:
            raise HTTPException(409, "Only queued jobs can change priority")
    return {"priority": body.priority}


@app.post("/jobs/{uid}/cancel", responses={200: {"model": Accepted}})
def cancel(uid: str, opts: Cancel | None = None, who=user):
    """Cancel immediately, or request graceful shutdown. Grace may be escalated to a forced stop."""
    opts = opts or Cancel()
    with transaction(notify=(uid,)) as (c, now):
        check_owner(c, uid, who)
        if not c.execute("SELECT id FROM jobs WHERE id=?", (uid,)).fetchone():
            raise HTTPException(404, "Job not found")
        cancel_pending(c, now, "id=?", (uid,), "Cancelled before start")
        stop_attempts(c, now, opts.grace, "id=?", (uid,))
    return {"ok": True}


class Progress(Strict):
    metrics: control.Sample | None = None
    lease: str
    log: str | None = Field(
        None,
        max_length=32768,
        description="Omit an unchanged, acknowledged tail only after compact_heartbeats negotiation.",
    )


class Renew(Strict):
    active: dict[str, str] = Field(max_length=1024)


@app.post("/renew")
def renew(body: Renew, node=worker):
    """Fallback if a poll stalls. Renew existing leases only, without dispatch, logs or metrics."""
    keep, terminate = [], {}
    with transaction() as (c, now):
        if not c.execute("SELECT 1 FROM keys WHERE id=?", (node,)).fetchone():
            raise HTTPException(401)
        for uid, lease in body.active.items():
            r = c.execute(
                """UPDATE jobs SET expires=min(?1,coalesce(deadline,?1)) WHERE id=? AND node=? AND lease=?
                   AND state IN ('running','stopping') AND (expires>=? OR hold_lease)
                   RETURNING state,grace""",
                (now + 90, uid, node, lease, now),
            ).fetchone()
            if r:
                keep.append(uid)
                if r["state"] == "stopping":
                    terminate[uid] = r["grace"]
        if keep:
            c.execute("UPDATE keys SET seen=? WHERE id=?", (now, node))
    return {"keep": keep, "terminate": terminate}


class Poll(Resources):
    recover_inputs: bool = False
    hold_lease: bool = Field(
        False,
        description="Keep new attempts through outages until worker reconciliation. Requires hold_lease negotiation.",
    )
    deferred_bundles: bool = Field(
        False, description="Fetch inline projects separately after acquiring a lease."
    )
    worker_version: str = Field("", pattern=r"^([0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6})?$")
    managed_updates: bool = False
    update_failed: str = Field("", max_length=24)
    platform: OptionalName = Field(
        "", description="OS reported after worker_platform negotiation."
    )
    arch: OptionalName = Field("", description="CPU architecture from the worker.")
    artifact_inputs: bool = Field(
        False,
        description="Send only after artifact_inputs is advertised. Supports verified R2 input files.",
    )
    restricted: bool = False
    host: str = Field(max_length=128)
    active: dict[str, Progress] = Field(max_length=1024)
    paused: bool = False
    drain: Literal["", "draining", "disconnected"] = Field(
        default="",
        description="Send only after drain_status is advertised. Both states suspend dispatch. Send disconnected after jobs and uploads finish.",
    )
    r2: bool = False
    observations: bool = False
    environments: list[ResourceName] = Field(
        default_factory=list, max_length=projects.RESOURCE_LIMIT
    )
    datasets: list[ResourceName] = Field(
        default_factory=list, max_length=projects.RESOURCE_LIMIT
    )
    projects: bool = False


@app.post("/jobs/{uid}/bundle", response_class=Response)
def leased_bundle(uid: str, body: storage.RequestBody, node=worker):
    """Download the original ZIP or tar.gz for this worker's active attempt."""
    # Don't hold a writer lock or a WAL snapshot while sending the archive.
    with snapshot() as (c, now):
        row = c.execute(
            """SELECT bundle FROM jobs WHERE id=? AND node=? AND lease=?
               AND state='running' AND expires>? AND (deadline IS NULL OR deadline>?)""",
            (uid, node, body.lease, now, now),
        ).fetchone()
    if not row:
        raise HTTPException(409, "Inactive job lease")
    if not row["bundle"]:
        raise HTTPException(404, "This job has no inline project.")
    data = base64.b64decode(row["bundle"], validate=True)
    return Response(
        data,
        media_type="application/octet-stream",
        headers={"X-Orchard-SHA256": hashlib.sha256(data).hexdigest()},
    )


@app.post("/poll")
def poll(p: Poll, node=worker):
    if p.drain:
        p.paused = True
    if p.drain == "disconnected" and p.active:
        raise HTTPException(
            422, "Finish active jobs before reporting a completed drain."
        )
    changed = set()
    with transaction(notify=changed, inventory=(node, p.active)) as (c, now):
        key = c.execute(
            """UPDATE keys SET seen=?,info=? WHERE id=? RETURNING role,
               EXISTS(SELECT 1 FROM worker_pauses WHERE worker=keys.id) AS dispatch_paused""",
            (now, p.model_dump_json(exclude={"active"}), node),
        ).fetchone()
        if not key:
            raise HTTPException(401)
        untrusted = key["role"] == "untrusted_worker"
        cpu, ram, gpu = p.cpu, p.ram, int(p.gpu)
        hold = remaining_hold(gpu_reserve(c, node) if gpu else None, cpu, ram, gpu)
        keep = []
        terminate = {}
        leased = False
        for r in c.execute(
            "SELECT id,spec,state,lease,attempt,grace,memory_warning FROM jobs WHERE node=? AND ended IS NULL",
            (node,),
        ):
            s = json.loads(r["spec"])
            leased = True
            cpu -= s["cpu"]
            ram -= s["ram"]
            gpu -= s["gpu"]
            charge_gpu(hold, s)
            a = p.active.get(r["id"])
            if a and a.lease == r["lease"]:
                if a.metrics:
                    c.execute(
                        "UPDATE jobs SET input_pending=0 WHERE id=? AND input_pending=1",
                        (r["id"],),
                    )
                control.sample(
                    c,
                    r["id"],
                    r["attempt"],
                    a.metrics,
                    now,
                    ram=s["ram"] if r["state"] == "running" else None,
                    previous=r["memory_warning"],
                )
                if r["state"] == "stopping":
                    if not p.observations:
                        continue
                    terminate[r["id"]] = r["grace"]
                keep.append(r["id"])
                changed.add(r["id"])
                if a.log is None:
                    c.execute(
                        "UPDATE jobs SET expires=min(?1,coalesce(deadline,?1)) WHERE id=?",
                        (now + 90, r["id"]),
                    )
                else:
                    c.execute(
                        "UPDATE jobs SET expires=min(?1,coalesce(deadline,?1)),log=? WHERE id=?",
                        (
                            now + 90,
                            control.safe_log(a.log) if untrusted else a.log,
                            r["id"],
                        ),
                    )
        hold_update, action = releases.directive(c, node, p, bool(p.active or leased))
        if (
            not dispatch_paused()
            and not key["dispatch_paused"]
            and not hold_update
            and not p.paused
            and cpu > 0
            and ram > 0
            and (not store.enabled or p.r2)
        ):
            agents = set(selected_agents(c, node))
            changed.update(r[0] for r in cancel_pending(c, now, REVOKED_OWNER))
            for r in c.execute(
                "SELECT id,spec,attempt" + DISPATCH_ORDER,
                (now,),
            ):
                s = json.loads(r["spec"])
                # Reservations apply to every new lease, including automatic retries.
                if agents and s.get("agent", {}).get("id") not in agents:
                    continue
                # Repeat at lease time, under the same write lock as key revocation.
                if untrusted and (
                    s.get("untrusted") is not True
                    or s.get("sensitive") is not False
                    or s.get("restricted")
                    or s["target"] != node
                    or not can_dispatch_untrusted(c, s["agent"]["id"])
                ):
                    continue
                if (
                    r["id"] in p.active
                    or bool(s.get("restricted")) != p.restricted
                    or (s.get("environment") and s["environment"] not in p.environments)
                    or (s.get("dataset") and s["dataset"] not in p.datasets)
                    or (s.get("input_artifact") and not p.artifact_inputs)
                    or (needs_setup(s) and not p.projects)
                    or (s.get("retries") and not p.observations)
                    or s["target"] not in ("", node)
                    or s["cpu"] > cpu
                    or s["ram"] > ram
                    or s["gpu"] > gpu
                    or (
                        not s["gpu"]
                        and (
                            s["cpu"] > cpu - hold["cpu"] or s["ram"] > ram - hold["ram"]
                        )
                    )
                ):
                    continue
                uid, lease = r["id"], secrets.token_hex(24)
                changed.add(uid)
                c.execute(
                    "UPDATE jobs SET state='running',node=?,lease=?,expires=?,started=?,hold_lease=?,deadline=?,result_backend=? WHERE id=?",
                    (
                        node,
                        lease,
                        now + 90,
                        now,
                        p.hold_lease,
                        now + s["timeout"] + TRANSFER_SECONDS if untrusted else None,
                        "r2" if store.enabled else "local",
                        uid,
                    ),
                )
                if p.deferred_bundles:
                    # Keep archive bytes off the lease-renewal connection, even
                    # for old queued or retried jobs without project metadata.
                    deferred = bool(
                        c.execute(
                            "SELECT length(CAST(bundle AS BLOB)) FROM jobs WHERE id=?",
                            (uid,),
                        ).fetchone()[0]
                    )
                    bundle = ""
                else:
                    deferred = False
                    bundle = c.execute(
                        "SELECT bundle FROM jobs WHERE id=?", (uid,)
                    ).fetchone()[0]
                if not p.recover_inputs and (
                    deferred or s.get("source") or s.get("input_artifact")
                ):
                    c.execute("UPDATE jobs SET input_pending=1 WHERE id=?", (uid,))
                limits = store.summary(c)
                if untrusted:
                    # Share only execution inputs. New coordinator metadata stays private by default.
                    s = {
                        k: s[k]
                        for k in (
                            "cpu",
                            "ram",
                            "gpu",
                            "command",
                            "timeout",
                            "restricted",
                            "environment",
                            "dataset",
                            "requirements",
                            "tools",
                            "source",
                            "input_artifact",
                            "artifact_info",
                            "sensitive",
                            "untrusted",
                        )
                        if k in s
                    }
                    limits = {
                        k: limits[k]
                        for k in ("backend", "file_limit", "job_limit")
                        if k in limits
                    }
                    if "artifact_info" in s:
                        s["artifact_info"] = {
                            k: s["artifact_info"][k] for k in ("size", "sha256")
                        }
                return {
                    "hold_lease": True,
                    "recover_inputs": True,
                    "compact_heartbeats": True,
                    "deferred_bundles": True,
                    "drain_status": True,
                    "worker_platform": True,
                    "worker_versions": True,
                    "update": action,
                    "artifact_inputs": True,
                    "projects": True,
                    "resources": True,
                    "keep": keep,
                    "terminate": terminate,
                    "job": dict(
                        s,
                        id=uid,
                        lease=lease,
                        hold_lease=p.hold_lease,
                        bundle=bundle,
                        deferred_bundle=deferred,
                        storage=limits,
                        attempt=r["attempt"],
                        observations=p.observations,
                        diagnostics=True,
                    ),
                }
        return {
            "hold_lease": True,
            "recover_inputs": True,
            "compact_heartbeats": True,
            "deferred_bundles": True,
            "drain_status": True,
            "worker_platform": True,
            "worker_versions": True,
            "update": action,
            "artifact_inputs": True,
            "projects": True,
            "resources": True,
            "keep": keep,
            "terminate": terminate,
            "job": None,
        }


class Finish(Progress):
    log: str = Field(max_length=32768)
    code: int
    command_failed: bool = False
    phase: Literal["preparation", "execution", "infrastructure"] | None = None
    result: str | None = Field(
        default=None,
        description="Only for a local result assignment. Strict base64 of a ZIP up to 12 MiB.",
    )


def decode_result(encoded):
    if len(encoded) > 16777216:
        raise ValueError("Encoded ZIP exceeds the inline limit")
    raw = base64.b64decode(encoded, validate=True)
    if len(raw) > projects.INLINE_ARCHIVE or base64.b64encode(raw).decode() != encoded:
        raise ValueError("Invalid base64 ZIP")
    projects.inspect_project(io.BytesIO(raw), result_zip=True)
    return raw


def completion_lease(c, uid, node, lease):
    if not c.execute(
        "SELECT 1 FROM keys WHERE id=? AND role IN ('worker','untrusted_worker')",
        (node,),
    ).fetchone():
        raise HTTPException(401)
    row = c.execute(
        "SELECT state,spec,attempt,started,result_backend FROM jobs WHERE id=? AND node=? AND lease=? AND ended IS NULL",
        (uid, node, lease),
    ).fetchone()
    if not row:
        raise HTTPException(409, "Inactive job lease")
    return row


@app.post("/finish/{uid}")
def finish(uid: str, f: Finish, node=worker):
    invalid = False
    if f.result is not None:
        with transaction() as (c, _):
            before = completion_lease(c, uid, node, f.lease)
            if before["result_backend"] != "local":
                raise HTTPException(
                    422,
                    "Inline output requires a local result assignment. For R2 or a legacy lease, omit result and submit completion again.",
                )
        with validation_slot():
            try:
                decode_result(f.result)
            except ValueError:
                invalid = True
    with transaction(notify=(uid,)) as (c, now):
        row = completion_lease(c, uid, node, f.lease)
        if f.result is not None:
            if row["attempt"] != before["attempt"] or row["result_backend"] != "local":
                raise HTTPException(409, "Assignment changed during result validation")
            if invalid:
                raise HTTPException(
                    422,
                    "Use strict base64 of a safe ZIP with up to 5,000 entries, 12 MiB compressed and 128 MiB expanded, or omit result.",
                )
            if (
                store.local_budget
                and store.local_usage(c) + len(f.result) > store.local_budget
            ):
                raise HTTPException(
                    413,
                    "Local result budget exceeded. Omit result or ask an administrator to increase the budget.",
                )
        control.sample(c, uid, row["attempt"], f.metrics, now)
        spec = json.loads(row["spec"])
        if spec.get("untrusted"):
            f.log = control.safe_log(f.log)
        issue = None
        phase = f.phase
        if row["state"] == "running" and f.code:
            phase = f.phase or (
                "execution"
                if f.command_failed
                or "File is not a zip file" in f.log
                or "Timed out" in f.log
                else "infrastructure"
            )
            issue = diagnose(
                phase,
                f.code,
                f.log,
                spec.get("timeout"),
                restricted=spec.get("restricted", False),
            )
        if (
            row["state"] == "running"
            and f.code
            and f.command_failed
            and phase == "execution"
            and row["attempt"] <= spec.get("retries", 0)
            and not c.execute(
                f"SELECT 1 FROM jobs WHERE id=? AND {REVOKED_OWNER}", (uid,)
            ).fetchone()
            and (
                not spec["target"]
                or c.execute(
                    "SELECT 1 FROM keys WHERE id=?", (spec["target"],)
                ).fetchone()
            )
        ):
            c.execute(
                "INSERT INTO attempt_failures VALUES(?,?,?)",
                (uid, row["attempt"], json.dumps(issue)),
            )
            delay = min(3600, spec["backoff"] * 2 ** (row["attempt"] - 1))
            c.execute(
                "INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?)",
                (
                    uid,
                    row["attempt"],
                    node,
                    row["started"],
                    now,
                    f.code,
                    "failed",
                    "Automatic retry",
                ),
            )
            c.execute(
                """UPDATE jobs SET state='queued',memory_warning=NULL,attempt=attempt+1,ready=?,started=NULL,node=NULL,
                        lease=NULL,expires=NULL,deadline=NULL,result_backend=NULL,input_pending=0,grace=0,log='',log_bytes=0,log_offset=0 WHERE id=?""",
                (now + delay, uid),
            )
            return {"ok": True, "retry_at": now + delay}
        count = c.execute(
            """UPDATE jobs SET state=CASE WHEN state='stopping' THEN 'cancelled' ELSE ? END,
            ended=?,code=?,result=?,result_bytes=?,log=?,lease=NULL,memory_warning=NULL,
            reason=CASE WHEN state='stopping' THEN 'Cancelled by request' ELSE ? END,
            failure=?,inputs_until=CASE WHEN ? AND NOT replayable THEN ? END,
            replayable=CASE WHEN ? THEN 1 ELSE replayable END,
            bundle=CASE WHEN replayable OR ? THEN bundle ELSE '' END WHERE id=? AND node=? AND lease=? AND ended IS NULL""",
            (
                "succeeded" if f.code == 0 else "failed",
                now,
                f.code,
                f.result,
                len(f.result or ""),
                f.log,
                issue["message"] if issue else None,
                json.dumps(issue) if issue else None,
                bool(issue),
                now + RETENTION,
                bool(issue),
                bool(issue),
                uid,
                node,
                f.lease,
            ),
        ).rowcount
        if not count:
            raise HTTPException(409)
    return {"ok": True}
