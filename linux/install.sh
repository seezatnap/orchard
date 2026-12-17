#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
if [[ $EUID -ne 0 || $# -ne 3 ]]; then
  echo "Usage: sudo bash install.sh HTTPS_COORDINATOR CPU RAM_GIB" >&2
  exit 2
fi
if systemctl is-active --quiet orchard-worker; then
  echo "Drain the running worker before updating." >&2
  exit 1
fi
if ! id orchard-worker >/dev/null 2>&1; then
  useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin orchard-worker
fi
install -d -m 0755 /opt/orchard /etc/orchard
install -m 0644 worker.pyz /opt/orchard/worker.pyz
install -m 0644 orchard-worker.service /etc/systemd/system/orchard-worker.service
/usr/bin/python3 -I - "$@" <<'PY'
import json, os, sys
from pathlib import Path
from urllib.parse import urlsplit
url, cpu, ram = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
address = urlsplit(url.rstrip("/"))
if (address.scheme != "https" or not address.hostname or address.username is not None
    or address.path or address.query or address.fragment or address.port == 0
    or not 1 <= cpu <= len(os.sched_getaffinity(0))
    or not 1 <= ram <= os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 2**30):
    sys.exit("Supply an HTTPS coordinator and valid CPU and RAM reservations.")
Path("/etc/orchard/worker.json").write_text(json.dumps(dict(url=url,cpu=cpu,ram=ram))+"\n")
PY
systemctl daemon-reload
echo "Supply /etc/orchard/worker.key (root:root, 0600) then systemctl enable --now orchard-worker"
