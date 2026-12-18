"""Durable job observations and coordinator-wide completion notifications."""

import hashlib
import hmac
import http.client
import json
import logging
import re
import shutil
import sqlite3
import time
from urllib.parse import urlsplit

from fastapi import HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

import memory_watch

DAY = 86400
MAX_LOG = 64 * 1024**2
logger = logging.getLogger("uvicorn.error")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Process(Strict):
    pid: int = Field(gt=0)
    name: str = Field(max_length=128)
    cpu: float = Field(ge=0)
    rss: int = Field(ge=0)


class Sample(Strict):
    elapsed: float = Field(ge=0)
    cpu: float = Field(ge=0)
    rss: int = Field(ge=0, le=2**63 - 1)
    gpu: float | None = Field(None, ge=0)
    host_gpu: float | None = Field(None, ge=0)
    read: int | None = Field(None, ge=0)
    written: int | None = Field(None, ge=0)
    received: int | None = Field(None, ge=0)
    sent: int | None = Field(None, ge=0)
    processes: list[Process] = Field(max_length=64)


class Record(Strict):
    time: float = Field(ge=0, le=253402300799)
    text: str = Field(max_length=32768)


class MemoryWarning(Strict):
    event: str
    code: str
    id: str
    job_id: str
    attempt: int
    time: float
    elapsed: float
    rss_bytes: int
    reserved_bytes: int
    ratio: float
    message: str
    action: str
    hint: str


class SavedRecord(Record):
    warning: MemoryWarning | None = None
    id: int
    attempt: int


class LogPage(Strict):
    records: list[SavedRecord]
    chunks: list[str] | None = Field(
        None,
        description="Plain text for simple clients on unfiltered pages. An initial empty index can return a rolling tail without advancing next.",
    )
    tail_only: bool | None = None
    live_tail: str | None = Field(
        None,
        description="Latest heartbeat console snapshot. Replace in place, never append to indexed records.",
    )
    next: int
    more: bool
    done: bool


class MetricPage(Strict):
    truncated: bool = False
    attempt: int
    samples: list[dict[str, float | int | None]]
    processes: list[Process]


class Batch(Strict):
    lease: str
    offset: int = Field(ge=0, le=MAX_LOG)
    records: list[Record] = Field(min_length=1, max_length=256)


class Hook(Strict):
    url: str = Field(max_length=2048)
    secret: str = Field(min_length=32, max_length=256, pattern=r"^[!-~]+$")


def setup(c):
    c.executescript("""
    CREATE INDEX IF NOT EXISTS job_dates ON jobs(created DESC,id DESC);
    CREATE TABLE IF NOT EXISTS attempts(
        job TEXT,attempt INTEGER,node TEXT,started REAL,ended REAL,code INTEGER,state TEXT,
        reason TEXT,PRIMARY KEY(job,attempt));
    CREATE TABLE IF NOT EXISTS logs(
        id INTEGER PRIMARY KEY AUTOINCREMENT,job TEXT,attempt INTEGER,time REAL,text TEXT);
    CREATE INDEX IF NOT EXISTS log_index ON logs(job,id);
    CREATE TABLE IF NOT EXISTS samples(
        id INTEGER PRIMARY KEY,job TEXT,attempt INTEGER,time REAL,elapsed REAL,data TEXT,
        UNIQUE(job,attempt,elapsed));
    CREATE INDEX IF NOT EXISTS sample_index ON samples(job,id);
    CREATE TABLE IF NOT EXISTS hook(id INTEGER PRIMARY KEY,url TEXT,secret TEXT);
    CREATE TABLE IF NOT EXISTS deliveries(
        id TEXT PRIMARY KEY,job TEXT,payload TEXT,due REAL,tries INTEGER DEFAULT 0,status TEXT DEFAULT 'pending');
    CREATE INDEX IF NOT EXISTS delivery_due ON deliveries(status,due);
    CREATE TABLE IF NOT EXISTS attempt_failures(job TEXT,attempt INTEGER,data TEXT,PRIMARY KEY(job,attempt));
    DROP TRIGGER IF EXISTS on_completed;
    CREATE TRIGGER on_completed AFTER UPDATE OF ended ON jobs
    WHEN NEW.ended IS NOT NULL AND OLD.ended IS NULL
    BEGIN
        INSERT OR IGNORE INTO attempts VALUES(NEW.id,NEW.attempt,NEW.node,NEW.started,NEW.ended,NEW.code,NEW.state,NEW.reason);
        INSERT INTO deliveries(id,job,payload,due)
        SELECT lower(hex(randomblob(16))),NEW.id,json_object('event','job.finished','id',NEW.id,
        'state',NEW.state,'attempt',NEW.attempt,'ended',NEW.ended,'code',NEW.code,
        'agent_id',json_extract(NEW.spec,'$.agent.id'),'phase',json_extract(NEW.failure,'$.phase'),
        'failure_code',json_extract(NEW.failure,'$.code')),NEW.ended FROM hook;
    END;
    """)
    if "warning" not in {row[1] for row in c.execute("PRAGMA table_info(logs)")}:
        c.execute("ALTER TABLE logs ADD COLUMN warning TEXT")
    c.execute(
        "CREATE INDEX IF NOT EXISTS warnings ON logs(job,id) WHERE warning IS NOT NULL"
    )


# Charge serialized bytes plus fixed row/index overhead. Counters survive
# reconnects and are released only after observation cleanup removes the rows.
ATTEMPT_BYTES = 32 * 1024**2
WORKER_BYTES = 512 * 1024**2
DISK_RESERVE = 256 * 1024**2
ROW_COST = 256


def telemetry_setup(c):
    if c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='telemetry'"
    ).fetchone():
        return
    c.execute("""CREATE TABLE telemetry(
        job TEXT,attempt INTEGER,worker TEXT,used INTEGER DEFAULT 0,
        elapsed REAL DEFAULT -1,next REAL DEFAULT 0,truncated INTEGER DEFAULT 0,
        PRIMARY KEY(job,attempt))""")
    c.execute("CREATE INDEX worker_usage ON telemetry(worker,used)")
    c.execute(
        """INSERT INTO telemetry(job,attempt,worker,used,elapsed,next)
        SELECT x.job,x.attempt,coalesce(a.node,j.node),sum(cost),max(x.elapsed),max(x.time)
        FROM (SELECT job,attempt,elapsed,time,length(CAST(data AS BLOB))+? cost FROM samples
              UNION ALL SELECT job,attempt,-1,time,length(CAST(warning||text AS BLOB))+?
              FROM logs WHERE warning IS NOT NULL) x
        JOIN jobs j ON j.id=x.job LEFT JOIN attempts a ON a.job=x.job AND a.attempt=x.attempt
        GROUP BY x.job,x.attempt""",
        (ROW_COST, ROW_COST),
    )


def disk_available(c):
    try:
        path = c.execute("PRAGMA database_list").fetchone()[2]
        return shutil.disk_usage(path or ".").free >= DISK_RESERVE
    except OSError:
        return False


def sample(c, job, attempt, metrics, now, ram=None, previous=None):
    if not metrics:
        return
    c.execute(
        """INSERT OR IGNORE INTO telemetry(job,attempt,worker)
        SELECT id,attempt,node FROM jobs WHERE id=? AND attempt=?""",
        (job, attempt),
    )
    key = (job, attempt)
    worker, used, last, available = c.execute(
        "SELECT worker,used,elapsed,next FROM telemetry WHERE job=? AND attempt=?", key
    ).fetchone()
    if metrics.elapsed <= last:
        return
    # Elapsed is only a cursor. The coordinator grants a two-sample burst
    # and replenishes one slot per second, including across restarts.
    allowed = available <= now + 1
    next_slot = max(now, available) + 1 if allowed else available
    warning = active = json.loads(previous) if previous else None
    text = payload = None
    if ram is not None:
        warning = memory_watch.observe(
            job,
            attempt,
            ram,
            metrics.rss,
            metrics.elapsed,
            now,
            active,
            server_time=True,
        )
        if warning is not active:
            payload = json.dumps(warning) if warning else None
            c.execute("UPDATE jobs SET memory_warning=? WHERE id=?", (payload, job))
            if warning:
                last_text = c.execute(
                    """SELECT warning FROM logs WHERE job=? AND attempt=?
                   AND warning IS NOT NULL AND text!='' ORDER BY id DESC LIMIT 1""",
                    key,
                ).fetchone()
                visible = memory_watch.show_text(
                    warning, json.loads(last_text[0]) if last_text else None
                )
                text = "\n" + memory_watch.describe(warning) + "\n" if visible else ""
    data = metrics.model_dump_json()
    cost = ROW_COST + len(data.encode())
    if payload:
        cost += ROW_COST + len(text.encode()) + len(payload.encode())
    if allowed and used + cost <= ATTEMPT_BYTES:
        total = (
            c.execute(
                "SELECT sum(used) FROM telemetry WHERE worker=?", (worker,)
            ).fetchone()[0]
            or 0
        )
        allowed = total + cost <= WORKER_BYTES and disk_available(c)
    else:
        allowed = False
    c.execute(
        """UPDATE telemetry SET elapsed=?,next=?,used=used+?,truncated=max(truncated,?)
        WHERE job=? AND attempt=?""",
        (metrics.elapsed, next_slot, cost if allowed else 0, int(not allowed), *key),
    )
    if not allowed:
        return
    c.execute(
        "INSERT INTO samples(job,attempt,time,elapsed,data) VALUES(?,?,?,?,?)",
        (*key, now, metrics.elapsed, data),
    )
    if payload:
        c.execute(
            "INSERT INTO logs(job,attempt,time,text,warning) VALUES(?,?,?,?,?)",
            (*key, now, text, payload),
        )


def send(url, secret, event_id, payload):
    u = urlsplit(url)
    connection = (
        http.client.HTTPSConnection
        if u.scheme == "https"
        else http.client.HTTPConnection
    )(u.hostname, u.port, timeout=6)
    timestamp = str(int(time.time()))
    signature = hmac.new(
        secret.encode(), f"{timestamp}.{event_id}.{payload}".encode(), hashlib.sha256
    ).hexdigest()
    try:
        connection.request(
            "POST",
            (u.path or "/") + ("?" + u.query if u.query else ""),
            payload.encode(),
            {
                "Content-Type": "application/json",
                "Orchard-Timestamp": timestamp,
                "Orchard-Event-Id": event_id,
                "Orchard-Signature": "sha256=" + signature,
            },
        )
        return 200 <= connection.getresponse().status < 300
    finally:
        connection.close()


def dispatch(transaction):
    with transaction() as (c, now):
        row = c.execute(
            """SELECT d.*,h.url,h.secret FROM deliveries d CROSS JOIN hook h
            WHERE status='pending' AND due<=? ORDER BY due LIMIT 1""",
            (now,),
        ).fetchone()
        if not row:
            return False
        c.execute("UPDATE deliveries SET due=? WHERE id=?", (now + 60, row["id"]))
    try:
        ok = send(row["url"], row["secret"], row["id"], row["payload"])
    except (OSError, ValueError, http.client.HTTPException):
        ok = False
    with transaction() as (c, now):
        tries = row["tries"] + 1
        status = "delivered" if ok else "failed" if tries >= 8 else "pending"
        c.execute(
            "UPDATE deliveries SET status=?,tries=?,due=? WHERE id=?",
            (status, tries, now + min(3600, 5 * 2 ** (tries - 1)), row["id"]),
        )
    return True


def maintain(transaction, stop, days, expire_local):
    cleanup = 0
    while not stop.is_set():
        try:
            if time.monotonic() >= cleanup:
                with transaction() as (c, now):
                    expire_local(c, now)
                    for table in ("logs", "samples"):
                        c.execute(
                            f"""DELETE FROM {table} WHERE rowid IN
                            (SELECT t.rowid FROM {table} t JOIN jobs j ON t.job=j.id
                            WHERE j.ended<? AND NOT EXISTS (SELECT 1 FROM objects o
                            WHERE o.job=t.job AND o.kind='log' AND pinned=1) LIMIT 5000)""",
                            (now - days * DAY,),
                        )
                    c.execute(
                        """DELETE FROM telemetry WHERE job IN (SELECT id FROM jobs WHERE ended<?)
                        AND NOT EXISTS(SELECT 1 FROM samples s WHERE s.job=telemetry.job AND s.attempt=telemetry.attempt)
                        AND NOT EXISTS(SELECT 1 FROM logs l WHERE l.job=telemetry.job AND l.attempt=telemetry.attempt AND warning IS NOT NULL)""",
                        (now - days * DAY,),
                    )
                    c.execute(
                        "DELETE FROM deliveries WHERE due<? AND status!='pending'",
                        (now - 30 * DAY,),
                    )
                cleanup = time.monotonic() + 60
            if dispatch(transaction):
                continue
        except sqlite3.Error:
            logger.warning("Observation maintenance deferred")
        stop.wait(1)


def safe_log(text):
    """Keep untrusted terminal control sequences out of live and replayed logs."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)


def job_row(c, uid):
    row = c.execute(
        "SELECT id,attempt,ended,log_offset,log_bytes,state,json_extract(spec,'$.untrusted') AS untrusted FROM jobs WHERE id=?",
        (uid,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "Job not found")
    return row


def register(app, transaction, admin, reader, worker, snapshot):
    @app.post("/jobs/{uid}/logs")
    def append(uid: str, batch: Batch, node=worker):
        """Append a batch once, using a per-attempt record offset and worker lease."""
        with transaction() as (c, _):
            j = job_row(c, uid)
            if not c.execute(
                "SELECT 1 FROM jobs WHERE id=? AND node=? AND lease=? AND ended IS NULL",
                (uid, node, batch.lease),
            ).fetchone():
                raise HTTPException(409, "Inactive job lease")
            if batch.offset > j["log_offset"]:
                raise HTTPException(409, "Unexpected log offset")
            # Old workers may include fresh lines in a retry after a lost ACK.
            records = batch.records[j["log_offset"] - batch.offset :]
            if not records:
                return {"offset": j["log_offset"]}
            size = sum(len(x.text.encode()) + 32 for x in records)
            if size + j["log_bytes"] > MAX_LOG:
                raise HTTPException(413, "Attempt log limit exceeded")
            c.executemany(
                "INSERT INTO logs(job,attempt,time,text) VALUES(?,?,?,?)",
                [
                    (
                        uid,
                        j["attempt"],
                        x.time,
                        safe_log(x.text) if j["untrusted"] else x.text,
                    )
                    for x in records
                ],
            )
            c.execute(
                "UPDATE jobs SET log_offset=log_offset+?,log_bytes=log_bytes+? WHERE id=?",
                (len(records), size, uid),
            )
            return {"offset": batch.offset + len(batch.records)}

    @app.get(
        "/jobs/{uid}/logs", response_model=LogPage, response_model_exclude_none=True
    )
    def logs(
        uid: str,
        after: int | None = Query(None, ge=0, le=2**63 - 1),
        limit: int = Query(100, ge=1, le=256),
        q: str = Query("", max_length=512),
        warnings_only: bool = False,
        records_only: bool = False,
        attempt: int = Query(0, ge=0, le=11),
        who=reader,
    ):
        """Read console chunks and typed warnings in order. Omit after for a rolling snapshot when no records exist. Resume with after=next until done. Small repeated overruns can have empty text. Read records[].warning for every event."""
        initial = after is None
        after = after or 0
        with snapshot() as (c, _):
            j = job_row(c, uid)
            rows = c.execute(
                "SELECT id,attempt,time,text,warning FROM logs WHERE job=? AND id>? "
                + ("AND warning IS NOT NULL " if warnings_only else "")
                + """AND (?=0 OR attempt=?) AND (?='' OR instr(lower(text),lower(?))>0)
              ORDER BY id LIMIT ?""",
                (uid, after, attempt, attempt, q, q, limit + 1),
            ).fetchall()
            records = [dict(r) for r in rows[:limit]]
            for record in records:
                if record["warning"]:
                    record["warning"] = json.loads(record["warning"])
            more = len(rows) > limit
            cursor = records[-1]["id"] if records else after
            if not more and (q or attempt or warnings_only):
                # Skip nonmatching records already scanned in this same read snapshot.
                cursor = max(
                    cursor,
                    c.execute(
                        "SELECT coalesce(max(id),0) FROM logs WHERE job=?", (uid,)
                    ).fetchone()[0],
                )
            plain = {}
            if not (q or attempt or warnings_only or records_only):
                chunks = [r["text"] for r in records if r["text"]]
                tail_only = False
                if not j["ended"] or (not records and initial):
                    tail = c.execute(
                        "SELECT log FROM jobs WHERE id=?", (uid,)
                    ).fetchone()[0]
                    if tail and not j["ended"]:
                        plain["live_tail"] = tail
                    prefix = "".join(chunks) if initial and not more else ""
                    if (
                        tail
                        and initial
                        and (
                            not records
                            or (
                                prefix
                                and j["attempt"] == 1
                                and len(tail) > len(prefix)
                                and tail.startswith(prefix)
                            )
                        )
                    ):
                        chunks = [tail]
                        tail_only = True
                plain.update(chunks=chunks, tail_only=tail_only)
            return {
                **plain,
                "records": records,
                "next": cursor,
                "more": more,
                "done": bool(j["ended"] or (attempt and attempt < j["attempt"]))
                and not more,
            }

    @app.get("/jobs/{uid}/metrics", response_model=MetricPage)
    def metrics(
        uid: str,
        attempt: int = Query(0, ge=0, le=11),
        points: int = Query(180, ge=2, le=1000),
        after_elapsed: float | None = Query(
            None,
            ge=0,
            description="Return up to points newer samples from this attempt in ascending elapsed order.",
        ),
        who=reader,
    ):
        """CPU uses 100% per core. cpu_cores reports cores used, cpu_reserved_percent and rss_reserved_percent compare use to the job reservation."""
        with snapshot() as (c, _):
            j = job_row(c, uid)
            cpu, ram = c.execute(
                "SELECT json_extract(spec,'$.cpu'),json_extract(spec,'$.ram') FROM jobs WHERE id=?",
                (uid,),
            ).fetchone()
            number = attempt or j["attempt"]
            if after_elapsed is not None:
                rows = c.execute(
                    """SELECT time,data FROM samples WHERE job=? AND attempt=? AND elapsed>?
                       ORDER BY elapsed LIMIT ?""",
                    (uid, number, after_elapsed, points),
                ).fetchall()
            else:
                rows = c.execute(
                    """WITH ranked AS (SELECT id,row_number() OVER (ORDER BY id) AS n,
                    count(*) OVER () AS total FROM samples WHERE job=? AND attempt=?)
                    SELECT time,data FROM samples JOIN ranked USING(id)
                    WHERE (n-1) % max(1,(total+?-2)/(?-1))=0 OR n=total ORDER BY id""",
                    (uid, number, points, points),
                ).fetchall()
            history = []
            processes = []
            for r in rows:
                item = json.loads(r["data"])
                processes = item.pop("processes")
                item["cpu_cores"] = item["cpu"] / 100
                item["cpu_reserved_percent"] = item["cpu"] / cpu if cpu else None
                item["rss_reserved_percent"] = (
                    100 * item["rss"] / (ram * memory_watch.GIB) if ram else None
                )
                history.append(dict(item, time=r["time"]))
            truncated = c.execute(
                "SELECT truncated FROM telemetry WHERE job=? AND attempt=?",
                (uid, number),
            ).fetchone()
            return {
                "attempt": number,
                "samples": history,
                "processes": processes,
                "truncated": bool(truncated and truncated[0]),
            }

    @app.get("/webhook")
    def webhook(who=admin):
        """Inspect the coordinator completion hook and recent delivery results."""
        with snapshot() as (c, _):
            row = c.execute("SELECT url FROM hook").fetchone()
            return {
                "url": row[0] if row else None,
                "deliveries": [
                    dict(x)
                    for x in c.execute(
                        "SELECT id,job,tries,status,due FROM deliveries ORDER BY rowid DESC LIMIT 30"
                    )
                ],
            }

    @app.post("/webhook")
    def configure_hook(body: Hook, who=admin):
        """Replace the admin-managed HTTPS endpoint and HMAC secret. Drop old pending deliveries."""
        try:
            u = urlsplit(body.url)
            valid = (
                body.url.isascii()
                and all(ord(x) > 32 and ord(x) < 127 for x in body.url)
                and u.hostname
                and u.port != 0
                and u.username is None
                and not u.fragment
                and (
                    u.scheme == "https"
                    or (u.scheme == "http" and u.hostname in ("127.0.0.1", "::1"))
                )
            )
        except ValueError:
            valid = False
        if not valid:
            raise HTTPException(
                422, "Use an HTTPS endpoint without credentials or a fragment"
            )
        with transaction() as (c, _):
            c.execute("DELETE FROM deliveries WHERE status='pending'")
            c.execute(
                "INSERT OR REPLACE INTO hook VALUES(1,?,?)", (body.url, body.secret)
            )
        return {"ok": True}

    @app.delete("/webhook")
    def disable_hook(who=admin):
        with transaction() as (c, _):
            c.execute("DELETE FROM hook")
            c.execute("DELETE FROM deliveries WHERE status='pending'")
        return {"ok": True}
