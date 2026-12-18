"""Public release discovery and transactional, per-worker upgrade requests."""

import json
import re
import time
import urllib.request

from fastapi import HTTPException

from upgrade import FILES, REPO, asset_info, version

VERSION = "0.6.27"
latest = {}
INTERVAL = 3600


def check():
    url = f"https://api.github.com/repos/{REPO}/releases/latest"
    with urllib.request.urlopen(url, timeout=10) as response:
        data = json.loads(response.read(1024 * 1024))
    tag = data["tag_name"]
    if not re.fullmatch(r"v[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", tag):
        raise ValueError("Invalid release tag")
    digest, _ = asset_info(data, tag, "worker.pyz")
    result = {"version": tag[1:], "digest": digest, "checked": time.time()}
    try:
        result["coordinator_digest"], _ = asset_info(data, tag, FILES["coordinator"])
    except (ValueError, KeyError, TypeError):
        # A worker-only release can still be offered to workers.
        pass
    return result


def monitor(stop):
    global latest
    while not stop.is_set():
        try:
            latest = check()
        except Exception:  # noqa: BLE001 - keep polling after unexpected provider errors
            # Never delay API startup, job dispatch or heartbeats on GitHub.
            latest = {**latest, "unavailable": True}
        stop.wait(INTERVAL)


def queue(c, uid, target):
    row = c.execute(
        "SELECT info FROM keys WHERE id=? AND role IN ('worker','untrusted_worker')",
        (uid,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "Unknown worker. Refresh Fleet.")
    info = json.loads(row["info"] or "{}")
    current = info.get("worker_version")
    if not current or not info.get("managed_updates"):
        raise HTTPException(
            409, "Install an update-capable native worker manually first."
        )
    release = latest
    if (
        release.get("unavailable")
        or target != release.get("version")
        or version(target) <= version(current)
    ):
        raise HTTPException(
            409,
            "Choose the latest verified release newer than this worker. Refresh Fleet.",
        )
    if c.execute(
        "SELECT 1 FROM worker_updates WHERE worker=? AND state IN ('queued','draining','installing')",
        (uid,),
    ).fetchone():
        raise HTTPException(409, "An update is already in progress.")
    c.execute(
        "INSERT OR REPLACE INTO worker_updates VALUES(?,?,?,'queued','')",
        (uid, target, release["digest"]),
    )
    return {"state": "queued", "version": target}


def directive(c, node, poll, busy):
    """Hold dispatch until the requested runtime reports its version, even after a reboot."""
    row = c.execute("SELECT * FROM worker_updates WHERE worker=?", (node,)).fetchone()
    if not row:
        return False, None
    target = row["version"]
    if not poll.worker_version:
        # First poll negotiates support. Legacy workers never receive executable instructions.
        return True, None
    problem = ""
    action = None
    if version(poll.worker_version) >= version(target):
        state = "current"
    elif row["state"] == "failed":
        return True, None
    elif (
        row["state"] == "installing" and poll.update_failed == target
    ) or not poll.managed_updates:
        state = "failed"
        problem = "Update failed. Check GitHub access, release checksum and worker compatibility. Retry or install manually."
    elif busy or poll.drain:
        state = "draining"
    else:
        state = "installing"
        action = {"version": target, "digest": row["digest"]}
    if state != row["state"]:
        c.execute(
            "UPDATE worker_updates SET state=?,problem=? WHERE worker=?",
            (state, problem, node),
        )
    return state != "current", action
