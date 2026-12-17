"""Headless Linux worker. systemd supplies a root-owned key on standard input."""

import json
import os
import platform
import re
import signal
import socket
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit

from orchard import Client
from worker import serve


def load(config, key):
    url = config["url"].rstrip("/")
    address = urlsplit(url)
    if (
        address.scheme != "https"
        or address.path
        or not address.hostname
        or address.username is not None
        or address.query
        or address.fragment
    ):
        raise ValueError("Set url to the coordinator HTTPS origin including its port.")
    if not re.fullmatch(r"orch_[a-zA-Z0-9_-]{43}", key):
        raise ValueError("Supply one worker key on standard input.")
    cpu = config["cpu"]
    ram = config["ram"]
    if type(cpu) is not int or not 1 <= cpu <= len(os.sched_getaffinity(0)):
        raise ValueError("Set cpu within the available CPU count.")
    if (
        type(ram) is not int
        or not 1
        <= ram
        <= os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 2**30
    ):
        raise ValueError("Set ram to a positive whole GiB within physical memory.")
    return Client(url, key), {
        "host": socket.gethostname()[:94] + " · Linux " + platform.machine()[:20],
        "cpu": cpu,
        "ram": ram,
        "gpu": False,
        "path": "/usr/local/bin:/usr/bin:/bin",
        "private_home": True,
    }


def main():
    if sys.platform != "linux" or os.geteuid() == 0:
        raise SystemExit("Run this worker under a dedicated non-root Linux account.")
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    with sys.stdin as source:
        client, policy = load(config, source.read(256).strip())
    stop, paused, draining = threading.Event(), threading.Event(), threading.Event()
    for sig, event in [
        (signal.SIGTERM, stop),
        (signal.SIGINT, stop),
        (signal.SIGUSR1, draining),
    ]:
        signal.signal(sig, lambda signum, frame, event=event: event.set())
    print(
        f"Starting {policy['host']} with {policy['cpu']} CPU and {policy['ram']} GiB",
        flush=True,
    )
    serve(policy, client, stop, paused, draining=draining)
    if not draining.is_set():
        raise SystemExit(1)


if __name__ == "__main__":
    main()
