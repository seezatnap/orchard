#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
if [ ! -e .admin ]; then
  python3 -c 'import secrets; print(secrets.token_urlsafe(36))' > .admin
fi
export ORCHARD_ADMIN="$(cat .admin)"
exec .venv/bin/python -m uvicorn server:app --host 127.0.0.1 --port 8787
