"""Direct object transfers. Never attach the Orchard bearer token to an object URL."""

import base64
import hashlib
import http.client
import time
import urllib.error
import urllib.parse
import urllib.request


def request(client, url, body=None, headers=None, *, timeout=90):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1")
    ):
        raise ValueError("Expected HTTPS object URL")
    req = urllib.request.Request(
        url,
        data=body,
        headers=headers or {},
        method="PUT" if body is not None else "GET",
    )
    return client.http.open(req, timeout=timeout)


def retry(operation, check, reconnect=None):
    for attempt in range(5):
        check()
        try:
            return operation()
        except (OSError, http.client.HTTPException) as e:
            if isinstance(e, urllib.error.HTTPError):
                e.close()
                if e.code not in (403, 408, 429) and e.code < 500:
                    raise
            if attempt == 4:
                raise
            if reconnect:
                reconnect()
            time.sleep(2**attempt)


def upload(
    client,
    path,
    name,
    kind,
    job=None,
    check=lambda: None,
    progress=lambda done, total: None,
    *,
    reconnect=None,
    reuse_hours=0,
    match_source=False,
    return_info=False,
):
    check()
    size = path.stat().st_size
    lease = job["lease"] if job else ""
    route = "/jobs/" + job["id"] + "/uploads" if job else "/sources"
    body = {"size": size, "kind": kind, "name": name, "lease": lease}
    if reuse_hours:
        body["reuse_hours"] = reuse_hours
    if match_source and kind == "source" and not job:
        fingerprint = hashlib.sha256()
        with path.open("rb") as stream:
            while block := stream.read(1024**2):
                check()
                fingerprint.update(block)
            if stream.tell() != size:
                raise ValueError(
                    "File changed during source lookup. Retry with a stable archive."
                )
        body["reuse_sha256"] = fingerprint.hexdigest()

    # Only worker uploads have a unique (job, attempt, kind, name). Retrying a
    # source registration could allocate a second, unrelated billable object.
    def step(operation, stage):
        try:
            return retry(operation, check, reconnect)
        except (OSError, http.client.HTTPException) as error:
            error.upload_stage = stage
            raise

    meta = (
        step(lambda: client.call(route, body), "registration")
        if job
        else client.call(route, body)
    )
    if meta.get("reused"):
        return meta if return_info else meta["id"]
    endpoint = "/uploads/" + meta["id"]
    digest = hashlib.sha256()
    parts = []
    with path.open("rb") as f:
        while f.tell() < size:
            check()
            chunk = f.read(min(meta["part_size"], size - f.tell()))
            if not chunk:
                raise ValueError("File changed during upload")
            digest.update(chunk)
            md5 = base64.b64encode(
                hashlib.md5(chunk, usedforsecurity=False).digest()
            ).decode()

            def send(chunk=chunk, md5=md5):
                link = client.call(
                    endpoint + "/part",
                    {"number": len(parts) + 1, "lease": lease, "md5": md5},
                )
                with request(
                    client,
                    link["url"],
                    chunk,
                    {"Content-MD5": md5, "Content-Type": "application/octet-stream"},
                ) as res:
                    return res.headers["ETag"]

            parts.append(step(send, f"part {len(parts) + 1}"))
            progress(f.tell(), size)
        if f.read(1):
            raise ValueError("File changed during upload")
    manifest = {"parts": parts, "sha256": digest.hexdigest(), "lease": lease}
    oid = step(lambda: client.call(endpoint + "/complete", manifest), "completion")[
        "id"
    ]
    if return_info:
        return {"id": oid, "reused": False, "reuse_until": meta.get("reuse_until")}
    return oid


def download(client, sign, sink, check=lambda: None, *, reconnect=None):
    """Resume an interrupted stream using fresh, short-lived range requests."""
    digest = hashlib.sha256()
    offset = 0
    expected = None

    def fetch():
        nonlocal offset, expected
        link = sign()
        metadata = link["size"], link["sha256"]
        if expected is not None and metadata != expected:
            raise ValueError(
                "R2 file size or checksum changed while resuming the download"
            )
        expected = metadata
        if not offset or offset < link["size"]:
            headers = {"Range": f"bytes={offset}-"} if offset else {}
            # Fail over sooner for small reports. Keep the longer inactivity
            # timeout for large archives, regardless of their final range size.
            timeout = 60 if link["size"] <= 1024**2 else 90
            with request(
                client, link["url"], headers=headers, timeout=timeout
            ) as response:
                if offset and (
                    response.status != 206
                    or not response.headers.get("Content-Range", "").startswith(
                        f"bytes {offset}-"
                    )
                ):
                    raise ValueError("Unexpected range response")
                while True:
                    check()
                    chunk = response.read(1024**2)
                    if not chunk:
                        break
                    if offset + len(chunk) > link["size"]:
                        raise ValueError("Unexpected object length")
                    sink.write(chunk)
                    offset += len(chunk)
                    digest.update(chunk)
        if offset != link["size"]:
            raise ConnectionError("Incomplete R2 download")
        if link["sha256"] and digest.hexdigest() != link["sha256"]:
            raise ValueError("R2 checksum mismatch")

    retry(fetch, check, reconnect)
