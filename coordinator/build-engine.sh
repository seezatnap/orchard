#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
build="$PWD/build/coordinator"
mkdir -p "$build"
export PYINSTALLER_CONFIG_DIR="$build/cache"
python="${COORDINATOR_PYTHON:-.venv-coordinator/bin/python}"
"$python" linux/build.py
guides=(--add-data "$PWD/build/linux/Orchard-Linux.tar.gz:build/linux")
for file in memory_watch.py AGENT.md projects.py orchard_agent.py orchard.py transfers.py docs.css QUICKSTART.md COORDINATOR.md ACCESS.md JOBS.md R2.md OPERATIONS.md HTTP.md; do
  guides+=(--add-data "$PWD/$file:.")
done
"$python" -m PyInstaller "${guides[@]}" --noconfirm --clean --onefile --name orchard-server \
  --specpath "$build" --distpath "$build/bin" --workpath "$build/temp" \
  --paths "$PWD" --log-level WARN \
  --add-data "$PWD/docs.html:." --add-data "$PWD/docs.js:." --add-data "$PWD/index.html:." --add-data "$PWD/ui.js:." --add-data "$PWD/style.css:." \
  --add-data "$PWD/icon.svg:." --add-data "$PWD/landscape.svg:." \
  --hidden-import uvicorn.protocols.http.h11_impl --hidden-import uvicorn.lifespan.on \
  --hidden-import uvicorn.loops.asyncio --hidden-import uvicorn.protocols.websockets.auto \
  "$PWD/coordinator/engine.py"
