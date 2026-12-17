#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
build="$PWD/build/coordinator"
if [[ "${1:-}" != "--reuse-engine" ]]; then
  if [[ ! -x .venv-coordinator/bin/python ]]; then
    "${PYTHON:-python3}" -m venv .venv-coordinator
  fi
  .venv-coordinator/bin/python -m pip install -r requirements.lock -r coordinator/build.lock
  bash coordinator/build-engine.sh
fi
export CLANG_MODULE_CACHE_PATH="$build/modules"
mkdir -p "$build/OrchardCoordinator.iconset"
app="$build/Orchard Coordinator.app"
mkdir -p "$app/Contents/"{MacOS,Resources}
cp coordinator/Info.plist "$app/Contents/Info.plist"
cp "$build/bin/orchard-server" "$app/Contents/MacOS/orchard-server"
xcrun swift coordinator/tools/icon.swift "$build/OrchardCoordinator.iconset" coordinator "$app/Contents/Resources"
iconutil -c icns "$build/OrchardCoordinator.iconset" -o "$app/Contents/Resources/OrchardCoordinator.icns"
xcrun swiftc -swift-version 5 -parse-as-library -O -target "$(uname -m)-apple-macosx13.0" coordinator/*.swift -o "$app/Contents/MacOS/Orchard Coordinator"
codesign --verify "$app/Contents/MacOS/orchard-server"
codesign --force --sign - "$app"
codesign --verify --deep --strict "$app"
ditto -c -k --keepParent "$app" Orchard-Coordinator-Mac.zip
echo "Built $app and Orchard-Coordinator-Mac.zip"
