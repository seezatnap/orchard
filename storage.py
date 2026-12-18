"""Coordinator-side R2 metadata, multipart signing and retention."""

import json
import logging
import os
import re
import secrets
import sqlite3
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

import projects

DAY = 86400
PART = 16 * 1024**2
PREFIX = "orchard/v1/"
ERRORS = (ClientError, BotoCoreError)
log = logging.getLogger("uvicorn.error")


def settings():
    values = {}
    path = Path(os.getenv("ORCHARD_STORAGE_CONFIG", ".env.r2"))
    if path.is_file():
        for line in path.read_text().splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            name, sep, value = line.partition("=")
            if not sep or not name.startswith("ORCHARD_R2_"):
                raise ValueError("Invalid entry in .env.r2")
            values[name] = value.strip()
    values.update(os.environ)
    return {
        k.removeprefix("ORCHARD_R2_"): v
        for k, v in values.items()
        if k.startswith("ORCHARD_R2_") and v
    }


class Store:
    def __init__(self, config):
        self.local_budget = int(os.getenv("ORCHARD_LOCAL_RESULT_BUDGET_BYTES", "0"))
        self.local_days = int(os.getenv("ORCHARD_LOCAL_RESULT_DAYS", "0"))
        if min(self.local_budget, self.local_days) < 0:
            raise ValueError("Local result budget and retention must be nonnegative.")
        self.enabled = bool(config)
        self.origin = ""
        if not self.enabled:
            return
        account = config.get("ACCOUNT_ID", "")
        endpoint = config.get("ENDPOINT", "").rstrip("/")
        if not endpoint and re.fullmatch("[a-fA-F0-9]{32}", account):
            endpoint = f"https://{account}.r2.cloudflarestorage.com"
        uri = urlsplit(endpoint)
        if (
            not uri.hostname
            or uri.username is not None
            or uri.path
            or uri.query
            or uri.fragment
            or not re.fullmatch(r"https?://[a-zA-Z0-9.-]+(:[0-9]+)?", endpoint)
            or (
                uri.scheme != "https" and uri.hostname not in {"127.0.0.1", "localhost"}
            )
        ):
            raise ValueError("Set ORCHARD_R2_ACCOUNT_ID or an HTTPS S3 endpoint")
        self.origin = endpoint
        self.bucket = config.get("BUCKET", "")
        if (
            not re.fullmatch("[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", self.bucket)
            or not config.get("ACCESS_KEY_ID")
            or not config.get("SECRET_ACCESS_KEY")
        ):
            raise ValueError(
                "Incomplete R2 configuration. Set bucket, access key ID and secret."
            )
        self.file_limit = int(config.get("FILE_GB", "100")) * 10**9
        self.job_limit = int(config.get("JOB_GB", "250")) * 10**9
        self.budget = int(config.get("BUDGET_GB", "1000")) * 10**9
        self.days = int(config.get("DAYS", "30"))
        if (
            min(self.days, self.file_limit, self.job_limit, self.budget) < 1
            or self.file_limit > PART * 10000
        ):
            raise ValueError(
                "Use positive R2 limits and a file limit of at most 167 GB"
            )
        self.client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            region_name=config.get("REGION", "auto"),
            aws_access_key_id=config["ACCESS_KEY_ID"],
            aws_secret_access_key=config["SECRET_ACCESS_KEY"],
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                retries={"total_max_attempts": 3},
                connect_timeout=5,
                read_timeout=20,
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )

    def setup(self, c):
        c.executescript("""
        CREATE TABLE IF NOT EXISTS objects(
          id TEXT PRIMARY KEY, job TEXT, owner TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL,
          size INTEGER NOT NULL, created REAL NOT NULL, upload TEXT, state TEXT NOT NULL, pinned INTEGER NOT NULL DEFAULT 0,
          sha256 TEXT, UNIQUE(job,kind,name));
        CREATE INDEX IF NOT EXISTS object_status ON objects(state,created);
        CREATE TABLE IF NOT EXISTS storage_config(destination TEXT PRIMARY KEY);
        """)
        fields = {r[1] for r in c.execute("PRAGMA table_info(objects)")}
        if "attempt" not in fields:
            c.execute("ALTER TABLE objects ADD COLUMN attempt INTEGER DEFAULT 1")
        if "reuse_until" not in fields:
            c.execute("ALTER TABLE objects ADD COLUMN reuse_until REAL")
        c.execute(
            "CREATE INDEX IF NOT EXISTS source_owner ON objects(owner,created DESC) WHERE kind='source' AND state='ready'"
        )
        if "validation" not in fields:
            c.execute("ALTER TABLE objects ADD COLUMN validation TEXT")
        c.execute(
            "CREATE INDEX IF NOT EXISTS source_digest ON objects(owner,sha256,size) WHERE kind='source' AND state='ready'"
        )
        if "display" not in fields:
            c.execute("ALTER TABLE objects ADD COLUMN display TEXT")
        old = c.execute("SELECT destination FROM storage_config").fetchone()
        dest = self.origin + "/" + self.bucket if self.enabled else ""
        if (
            old
            and old[0] != dest
            and c.execute("SELECT 1 FROM objects LIMIT 1").fetchone()
        ):
            raise RuntimeError(
                "Restore this database's original R2 endpoint and bucket before starting Orchard"
            )
        if self.enabled and (not old or old[0] != dest):
            c.execute("DELETE FROM storage_config")
            c.execute("INSERT INTO storage_config VALUES(?)", (dest,))
            c.commit()

    def local_usage(self, c):
        return c.execute(
            "SELECT coalesce(sum(result_bytes),0) FROM jobs WHERE result_bytes>0"
        ).fetchone()[0]

    def expire_local(self, c, now):
        if self.local_days:
            c.execute(
                """UPDATE jobs SET result=NULL,result_bytes=0 WHERE id IN
                (SELECT id FROM jobs WHERE result_bytes>0 AND ended<? ORDER BY ended LIMIT 16)""",
                (now - self.local_days * DAY,),
            )

    def summary(self, c):
        if not self.enabled:
            return {"backend": "local"}
        used = c.execute("SELECT coalesce(sum(size),0) FROM objects").fetchone()[0]
        return {
            "backend": "r2",
            "file_limit": self.file_limit,
            "job_limit": self.job_limit,
            "budget": self.budget,
            "used": used,
            "days": self.days,
            "part_size": PART,
            "source_reuse": True,
            "source_digest_lookup": True,
            "artifact_inputs": True,
        }

    def require(self):
        if not self.enabled:
            raise HTTPException(503, "R2 storage is not configured")

    def params(self, oid):
        return {"Bucket": self.bucket, "Key": PREFIX + oid}

    def get(self, row):
        self.require()
        return {
            "size": row["size"],
            "sha256": row["sha256"],
            "url": self.client.generate_presigned_url(
                "get_object", Params=self.params(row["id"]), ExpiresIn=900
            ),
        }

    def artifact_input(self, c, now, oid, who):
        # Output ownership follows the submitting key. objects.owner is the
        # worker that uploaded the file, and names can repeat across attempts.
        if not self.enabled:
            return None
        row = c.execute(
            """SELECT o.job,o.attempt,coalesce(o.display,o.name) AS name,o.size,o.sha256,
               coalesce(json_extract(j.spec,'$.sensitive'),1) AS sensitive,
               coalesce(json_extract(j.spec,'$.untrusted'),0) AS untrusted
               FROM objects o JOIN jobs j ON j.id=o.job
               WHERE o.id=? AND o.kind='artifact' AND o.state='ready'
               AND j.state IN ('succeeded','failed') AND j.ended IS NOT NULL
               AND json_extract(j.spec,'$.agent.id')=?
               AND (o.pinned OR j.ended>?) AND o.size BETWEEN 0 AND ?""",
            (oid, who, now - self.days * DAY, self.file_limit),
        ).fetchone()
        if row and re.fullmatch("[0-9a-f]{64}", row["sha256"] or ""):
            return dict(
                row, sensitive=bool(row["sensitive"]), untrusted=bool(row["untrusted"])
            )
        return None

    def files(self, c, uid, attempt=1):
        if not self.enabled:
            return []
        return [
            dict(r, untrusted=bool(r["untrusted"]), sensitive=bool(r["sensitive"]))
            for r in c.execute(
                """SELECT o.id,coalesce(o.display,o.name) AS name,o.attempt,o.kind,o.size,o.sha256,o.pinned,
            coalesce(json_extract(jobs.spec,'$.untrusted'),0) AS untrusted,
            coalesce(json_extract(jobs.spec,'$.sensitive'),1) AS sensitive,
            CASE WHEN NOT pinned THEN jobs.ended+? END AS expires
            FROM objects o JOIN jobs ON jobs.id=o.job WHERE job=? AND o.attempt=? AND kind!='source' AND o.state='ready'
            ORDER BY kind,name""",
                (self.days * DAY, uid, attempt),
            )
        ]

    def start(self, transaction, owner, body, job=None, reuse_hours=0):
        self.require()
        oid = secrets.token_hex(16)
        if body.size > self.file_limit:
            raise HTTPException(413, "File exceeds the R2 per-file limit")
        if (
            any(x in ("", ".", "..") for x in body.name.split("/"))
            or "\\" in body.name
            or any(ord(x) < 32 for x in body.name)
        ):
            raise HTTPException(422, "Invalid file name")
        with transaction() as (c, now):
            attempt = 1
            if not job and isinstance(body, SourceUpload) and body.reuse_sha256:
                # Match only server-validated, still accessible inputs. Claim
                # the requested window under the same lock used by cleanup.
                match = c.execute(
                    """SELECT id,reuse_until,validation FROM objects WHERE sha256=:digest AND size=:size
                       AND validation IS NOT NULL AND json_extract(validation,'$.bytes')<=:limit
                       AND """
                    + AVAILABLE_SOURCE
                    + " ORDER BY reuse_until DESC,created DESC,id LIMIT 1",
                    dict(
                        source_args(owner, now),
                        digest=body.reuse_sha256,
                        size=body.size,
                        limit=self.file_limit,
                    ),
                ).fetchone()
                if match and projects.checked_manifest(json.loads(match["validation"])):
                    until = match["reuse_until"]
                    if reuse_hours:
                        until = max(until or 0, now + reuse_hours * 3600)
                        c.execute(
                            "UPDATE objects SET reuse_until=? WHERE id=?",
                            (until, match["id"]),
                        )
                    return {"id": match["id"], "reused": True, "reuse_until": until}
            if job:
                check_lease(c, job, owner, body.lease, body.kind == "log")
                attempt = c.execute(
                    "SELECT attempt FROM jobs WHERE id=?", (job,)
                ).fetchone()[0]
                c.execute(
                    "UPDATE jobs SET input_pending=0 WHERE id=? AND input_pending=1",
                    (job,),
                )
                # The response can be lost after R2 and SQLite both committed.
                # Resume only this lease's pending object, before charging quota.
                existing = c.execute(
                    "SELECT * FROM objects WHERE job=? AND kind=? AND name=?",
                    (job, body.kind, f"{attempt}/{body.name}"),
                ).fetchone()
                if existing:
                    if (
                        existing["state"] != "pending"
                        or existing["owner"] != owner
                        or existing["size"] != body.size
                        or existing["attempt"] != attempt
                    ):
                        raise HTTPException(409, "File already registered")
                    if not existing["upload"] and body.size:
                        raise HTTPException(
                            503, "Upload registration in progress. Retry shortly."
                        )
                    return {"id": existing["id"], "part_size": PART}
                n, total = c.execute(
                    "SELECT count(*),coalesce(sum(size),0) FROM objects WHERE job=? AND kind!='source'",
                    (job,),
                ).fetchone()
                if total + body.size > self.job_limit or n >= 5001:
                    raise HTTPException(413, "Job exceeds its R2 artifact quota")
            if self.summary(c)["used"] + body.size > self.budget:
                raise HTTPException(413, "Orchard R2 budget exhausted")
            try:
                c.execute(
                    "INSERT INTO objects(id,job,owner,kind,name,size,created,state,attempt,display) VALUES(?,?,?,?,?,?,?,'pending',?,?)",
                    (
                        oid,
                        job,
                        owner,
                        body.kind,
                        f"{attempt}/{body.name}",
                        body.size,
                        now,
                        attempt,
                        body.name,
                    ),
                )
            except sqlite3.IntegrityError as e:
                raise HTTPException(409, "File already registered") from e
        params = self.params(oid)
        params.update(
            ContentType="application/octet-stream",
            ContentDisposition="attachment; filename*=UTF-8''"
            + quote(body.name.split("/")[-1], safe=""),
        )
        try:
            if body.size:
                upload = self.client.create_multipart_upload(**params)["UploadId"]
            else:
                self.client.put_object(**params, Body=b"")
                upload = None
        except ERRORS:
            with transaction() as (c, _):
                # Keep the cleanup record, but free the attempt's filename so
                # the next registration can use a fresh R2 object key.
                c.execute(
                    "UPDATE objects SET state='deleting',name=id,size=0 WHERE id=?",
                    (oid,),
                )
            raise
        # The network round trip can outlive the lease. Keep the upload ID
        # for cleanup, but do not authorize new parts after the deadline.
        rejected = None
        with transaction() as (c, now):
            if job:
                try:
                    check_lease(c, job, owner, body.lease, body.kind == "log")
                except HTTPException as exc:
                    rejected = exc
                    c.execute("UPDATE objects SET state='deleting' WHERE id=?", (oid,))
            reuse_until = now + reuse_hours * 3600 if reuse_hours else None
            c.execute(
                "UPDATE objects SET upload=?,reuse_until=? WHERE id=?",
                (upload, reuse_until, oid),
            )
        if rejected:
            raise rejected
        return {
            "id": oid,
            "part_size": PART,
            **({"reuse_until": reuse_until} if reuse_until else {}),
        }

    def cleanup(self, transaction):
        # First claim rows under the SQLite write lock. Object I/O must never
        # delay lease renewal or let a concurrent pin race a deletion.
        with transaction() as (c, now):
            c.execute(
                """UPDATE objects SET state='deleting' WHERE pinned=0 AND (
                  (job IS NULL AND created<? AND (state!='ready' OR coalesce(reuse_until,0)<=?)) OR
                  (kind='source' AND coalesce(reuse_until,0)<=? AND job IN (SELECT id FROM jobs WHERE ended IS NOT NULL AND replayable=0)
                   AND NOT EXISTS (SELECT 1 FROM jobs j WHERE json_extract(j.spec,'$.source')=objects.id
                         AND (j.ended IS NULL OR j.replayable=1))) OR
                  (kind!='source' AND NOT EXISTS (SELECT 1 FROM jobs j
                    WHERE j.ended IS NULL AND json_extract(j.spec,'$.input_artifact')=objects.id)
                    AND EXISTS (SELECT 1 FROM jobs WHERE id=objects.job AND ended IS NOT NULL AND
                    (objects.state='pending' OR ended<?))))""",
                (now - DAY, now, now, now - self.days * DAY),
            )
            rows = c.execute(
                "SELECT id,upload FROM objects WHERE state='deleting' ORDER BY created LIMIT 100"
            ).fetchall()
        for row in rows:
            args = self.params(row["id"])
            try:
                if row["upload"]:
                    try:
                        self.client.abort_multipart_upload(
                            **args, UploadId=row["upload"]
                        )
                    except ClientError as e:
                        if e.response["Error"]["Code"] != "NoSuchUpload":
                            raise
                self.client.delete_object(**args)
            except ERRORS:
                log.warning("R2 cleanup deferred for %s", row["id"])
                continue
            with transaction() as (c, _):
                c.execute(
                    "DELETE FROM objects WHERE id=? AND state='deleting'", (row["id"],)
                )

    def maintenance(self, transaction, stop):
        while not stop.is_set():
            try:
                self.cleanup(transaction)
            except (sqlite3.Error, *ERRORS):
                log.warning("R2 maintenance deferred")
            stop.wait(60)


def check_lease(c, uid, node, lease, log_upload=False, *, output=True):
    row = c.execute(
        "SELECT result_backend FROM jobs WHERE id=? AND node=? AND lease=? AND (state='running' OR (? AND state='stopping'))",
        (uid, node, lease, log_upload),
    ).fetchone()
    if not row:
        raise HTTPException(409, "Inactive job lease")
    if output and row[0] != "r2":
        raise HTTPException(
            422,
            "This lease was not assigned R2. Use only the result backend returned with the job.",
        )


def owned(c, oid, who, lease):
    row = c.execute(
        "SELECT * FROM objects WHERE id=? AND owner=?", (oid, who)
    ).fetchone()
    if not row or (row["state"] == "deleting" and row["kind"] == "source"):
        raise HTTPException(404, "Upload not found")
    if row["state"] == "deleting":
        raise HTTPException(409, "Upload no longer active")
    if row["kind"] != "source":
        check_lease(c, row["job"], who, lease, row["kind"] == "log")
        if not c.execute(
            "SELECT 1 FROM jobs WHERE id=? AND attempt=?", (row["job"], row["attempt"])
        ).fetchone():
            raise HTTPException(409, "Previous attempt")
    return row


class RequestBody(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    lease: str = Field(default="", max_length=64)


class Upload(RequestBody):
    name: str = Field(min_length=1, max_length=1024)
    size: int = Field(ge=0)
    kind: Literal["source", "artifact", "log"] = Field(
        description="source is a ZIP or tar.gz project. artifact and log are worker output types."
    )


class SourceUpload(Upload):
    reuse_sha256: str | None = Field(
        default=None,
        pattern="^[a-f0-9]{64}$",
        description="Check for a validated source with this exact archive SHA-256 and size under this key. If reused is true, use the returned ID directly without sending parts or completing an upload.",
    )
    reuse_hours: int = Field(
        0,
        ge=0,
        le=168,
        description="Keep this source available for new jobs under the uploading key for 1–168 hours from upload start, even after success or cancellation. Zero adds no retention.",
    )


# Check with the same predicate at validation and again under the admission
# write lock, before a new job could make its own source appear live.
AVAILABLE_SOURCE = """
  kind='source' AND state='ready' AND owner=:owner AND (
    (job IS NULL AND created>:unattached) OR reuse_until>:now OR
    EXISTS (SELECT 1 FROM jobs j WHERE json_extract(j.spec,'$.source')=objects.id
      AND (j.ended IS NULL OR (j.replayable=1 AND (j.inputs_until IS NULL OR j.inputs_until>:now)))))
"""


def source_args(who, now):
    return {"owner": who, "now": now, "unattached": now - DAY}


class SourceUnavailable(HTTPException):
    def __init__(self):
        # The same response covers expired, unknown and other keys' IDs.
        super().__init__(
            409,
            "This source is unavailable to the current key. Parallel jobs can share one completed source ID while it remains available.",
        )


def require_source(c, now, oid, who, *, metadata=False):
    columns = "*" if metadata else "id"
    row = c.execute(
        f"SELECT {columns} FROM objects WHERE id=:oid AND " + AVAILABLE_SOURCE,
        dict(source_args(who, now), oid=oid),
    ).fetchone()
    if not row:
        raise SourceUnavailable()
    return row


class Part(RequestBody):
    number: int = Field(ge=1, le=10000)
    md5: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9+/]{22}==$")


class Complete(RequestBody):
    parts: list[str] = Field(max_length=10000)
    sha256: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")


class Pin(BaseModel):
    pinned: bool = Field(strict=True)


def register(
    app,
    store,
    transaction,
    admin,
    user,
    worker,
    reader,
    uploader,
    validate_upload,
    error_model,
    snapshot,
    protect_transfer,
):
    async def storage_error(request, exc):
        log.warning("R2 operation failed (%s)", type(exc).__name__)
        return JSONResponse(
            {
                "detail": "R2 request failed. Check bucket access and connectivity.",
                "error": {
                    "status": 502,
                    "code": "storage_error",
                    "message": "R2 request failed",
                    "phase": "infrastructure",
                    "hint": "Check bucket access and connectivity.",
                },
            },
            status_code=502,
        )

    for err in ERRORS:
        app.add_exception_handler(err, storage_error)

    @app.get("/storage")
    def summary(who=reader):
        """Check backend and byte limits before encoding a project. On R2, use /sources for multipart upload."""
        with snapshot() as (c, _):
            return {
                **store.summary(c),
                "local_result_bytes": store.local_usage(c),
                "local_result_budget_bytes": store.local_budget,
                "local_result_days": store.local_days,
                "inline_archive_limit": projects.INLINE_ARCHIVE,
                "inline_expanded_limit": projects.INLINE,
            }

    @app.get("/artifacts")
    def artifacts(q: str = "", offset: int = 0, pinned: bool = False, who=reader):
        store.require()
        if offset < 0 or len(q) > 1024:
            raise HTTPException(422, "Invalid search")
        with snapshot() as (c, _):
            rows = c.execute(
                """SELECT o.id,coalesce(o.display,o.name) AS name,o.attempt,o.job,o.kind,o.size,o.pinned,
                    coalesce(json_extract(j.spec,'$.untrusted'),0) AS untrusted,
                    coalesce(json_extract(j.spec,'$.sensitive'),1) AS sensitive,
                    json_extract(j.spec,'$.name') AS title,CASE WHEN NOT pinned THEN j.ended+? END AS expires
                FROM objects o JOIN jobs j ON o.job=j.id
                WHERE o.state='ready' AND o.kind!='source' AND o.pinned>=?
                  AND instr(lower(o.name||' '||o.job||' '||json_extract(j.spec,'$.name')),lower(?))>0
                ORDER BY o.created DESC,o.id LIMIT 26 OFFSET ?""",
                (store.days * DAY, pinned, q, offset),
            ).fetchall()
            return {
                "files": [
                    dict(
                        row,
                        untrusted=bool(row["untrusted"]),
                        sensitive=bool(row["sensitive"]),
                    )
                    for row in rows[:25]
                ],
                "more": len(rows) > 25,
            }

    @app.get("/sources")
    def sources(offset: int = 0, who=user):
        """List ready, reusable sources owned by this key. Returns at most 50 per page, without URLs or archive paths."""
        store.require()
        if offset < 0 or offset > 2**63 - 1:
            raise HTTPException(
                422, "Use a nonnegative source offset within the integer range."
            )
        with snapshot() as (c, now):
            rows = c.execute(
                """SELECT id,coalesce(display,name) AS name,size,sha256,created,reuse_until
                   FROM objects WHERE """
                + AVAILABLE_SOURCE
                + " ORDER BY created DESC,id DESC LIMIT 51 OFFSET :offset",
                dict(source_args(who, now), offset=offset),
            ).fetchall()
            return {
                "sources": [dict(row) for row in rows[:50]],
                "next": offset + 50 if len(rows) > 50 else None,
            }

    transfer_guard = Depends(protect_transfer)

    @app.post("/sources")
    def source(body: SourceUpload, who=user, _guard=transfer_guard):
        """Start a ZIP or tar.gz upload with kind=source. For parallel jobs stage once with reuse_hours, then submit the same ID with the uploading key. With reuse_sha256, a matching source returns reused=true and needs no upload. Otherwise send parts and complete the upload first."""
        if body.kind != "source" or not body.size:
            raise HTTPException(422, "Expected a nonempty project ZIP or tar.gz")
        return store.start(transaction, who, body, reuse_hours=body.reuse_hours)

    @app.post("/jobs/{uid}/uploads")
    def artifact(uid: str, body: Upload, node=worker, _guard=transfer_guard):
        if body.kind == "source":
            raise HTTPException(422, "Expected a job output")
        return store.start(transaction, node, body, uid)

    @app.post("/uploads/{oid}/part")
    def part(oid: str, body: Part, who=uploader):
        store.require()
        with transaction() as (c, now):
            r = owned(c, oid, who, body.lease)
            length = min(PART, r["size"] - (body.number - 1) * PART)
            if r["state"] != "pending" or not r["upload"] or length <= 0:
                raise HTTPException(409, "Invalid part")
            c.execute("UPDATE objects SET created=? WHERE id=?", (now, oid))
        args = store.params(oid)
        args.update(UploadId=r["upload"], PartNumber=body.number, ContentLength=length)
        if body.md5:
            args["ContentMD5"] = body.md5
        return {
            "url": store.client.generate_presigned_url(
                "upload_part", Params=args, ExpiresIn=900
            )
        }

    @app.post(
        "/uploads/{oid}/complete",
        responses={
            400: {
                "model": error_model,
                "description": "Malformed or unsafe project archive. Rebuild and upload again.",
            }
        },
    )
    def complete(oid: str, body: Complete, who=uploader, _guard=transfer_guard):
        """Finalize multipart data. Source archives are checked for integrity, expansion limits and safe paths before they become ready."""
        store.require()
        with transaction() as (c, _):
            r = owned(c, oid, who, body.lease)
            if r["state"] == "ready":
                return {"id": oid}
            if len(body.parts) != (r["size"] + PART - 1) // PART or any(
                not re.fullmatch(r'"?[a-fA-F0-9]{32}"?', t) for t in body.parts
            ):
                raise HTTPException(422, "Invalid multipart manifest")
        args = store.params(oid)
        if r["upload"]:
            parts = [{"PartNumber": i, "ETag": t} for i, t in enumerate(body.parts, 1)]
            try:
                store.client.complete_multipart_upload(
                    **args, UploadId=r["upload"], MultipartUpload={"Parts": parts}
                )
            except ClientError as e:
                if e.response["Error"]["Code"] != "NoSuchUpload":
                    raise
        if store.client.head_object(**args)["ContentLength"] != r["size"]:
            raise HTTPException(422, "R2 object size mismatch")
        validation = None
        digest = body.sha256
        if r["kind"] == "source":
            try:
                metadata = validate_upload(r, body.sha256)
            except projects.InvalidProject:
                with transaction() as (c, _):
                    c.execute(
                        "UPDATE objects SET state='deleting',upload=NULL WHERE id=? AND state='pending'",
                        (oid,),
                    )
                raise
            digest = metadata["sha256"]
            validation = json.dumps(metadata)
        with transaction() as (c, _):
            owned(c, oid, who, body.lease)
            c.execute(
                "UPDATE objects SET state='ready',sha256=?,validation=?,upload=NULL WHERE id=? AND state='pending'",
                (digest, validation, oid),
            )
        return {"id": oid}

    @app.post("/jobs/{uid}/source")
    def fetch_project(uid: str, body: RequestBody, node=worker):
        with transaction() as (c, _):
            check_lease(c, uid, node, body.lease, output=False)
            row = c.execute(
                """SELECT o.* FROM objects o JOIN jobs j ON json_extract(j.spec,'$.source')=o.id
                              WHERE j.id=? AND o.kind='source' AND o.state='ready'""",
                (uid,),
            ).fetchone()
            if not row:
                raise HTTPException(404)
        return store.get(row)

    @app.post("/jobs/{uid}/input-artifact")
    def fetch_input_artifact(uid: str, body: RequestBody, node=worker):
        """Sign only the file reserved by this job for its active worker lease."""
        with transaction() as (c, _):
            check_lease(c, uid, node, body.lease, output=False)
            row = c.execute(
                """SELECT o.id,o.size,o.sha256 FROM objects o JOIN jobs j
                   ON json_extract(j.spec,'$.input_artifact')=o.id
                   WHERE j.id=? AND o.kind='artifact' AND o.state='ready'""",
                (uid,),
            ).fetchone()
            if not row:
                raise HTTPException(404, "No retained input artifact for this job.")
        return store.get(row)

    @app.get("/jobs/{uid}/files/{oid}")
    def download(uid: str, oid: str, who=reader):
        with snapshot() as (c, _):
            r = c.execute(
                "SELECT * FROM objects WHERE id=? AND job=? AND kind!='source' AND state='ready'",
                (oid, uid),
            ).fetchone()
            if not r:
                raise HTTPException(404, "Artifact unavailable")
        return store.get(r)

    @app.post("/jobs/{uid}/files/{oid}/pin")
    def pin(uid: str, oid: str, body: Pin, who=admin):
        with transaction() as (c, _):
            if not c.execute(
                "UPDATE objects SET pinned=? WHERE id=? AND job=? AND kind!='source' AND state='ready'",
                (body.pinned, oid, uid),
            ).rowcount:
                raise HTTPException(404)
        return {"pinned": body.pinned}
