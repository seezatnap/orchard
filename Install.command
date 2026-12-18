#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
if ! xcode-select -p >/dev/null 2>&1; then
  echo 'Finish installing Apple Command Line Tools, then run this installer again.'
  xcode-select --install
  exit
fi
/usr/bin/python3 -c 'import sys; assert sys.version_info >= (3,9)'
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
app="$dir/Orchard.app"
mkdir -p "$app/Contents/"{MacOS,Resources} "$dir/Orchard.iconset"
export CLANG_MODULE_CACHE_PATH="$dir/modules"
xcrun swift coordinator/tools/icon.swift "$dir/Orchard.iconset" worker "$app/Contents/Resources"
iconutil -c icns "$dir/Orchard.iconset" -o "$app/Contents/Resources/Orchard.icns"
cp worker.py upgrade.py restricted.py memory_watch.py projects.py orchard.py transfers.py telemetry.py journal.py "$app/Contents/Resources/"
cat > "$app/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>CFBundleExecutable</key><string>Orchard</string>
<key>CFBundleName</key><string>Orchard</string>
<key>CFBundleIdentifier</key><string>dev.orchard.runner</string>
<key>CFBundleIconFile</key><string>Orchard</string>
<key>CFBundleVersion</key><string>33</string>
<key>CFBundleShortVersionString</key><string>0.6.26</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>LSMinimumSystemVersion</key><string>13.0</string>
</dict></plist>
EOF
xcrun swiftc -swift-version 5 -parse-as-library -O -target "$(uname -m)-apple-macosx13.0" Orchard.swift -o "$app/Contents/MacOS/Orchard"
codesign --force --sign - "$app"
codesign --verify --deep --strict "$app"
if [[ "${1:-}" == "--package" ]]; then
  ditto -c -k --keepParent "$app" Orchard-Mac.zip
  exit 0
fi
mkdir -p "$HOME/Applications"
dest="$HOME/Applications/Orchard.app"
if [[ -e "$dest" ]]; then
  echo 'Move the existing ~/Applications/Orchard.app aside before reinstalling.'
  exit 1
fi
mv "$app" "$dest"
open "$dest"
