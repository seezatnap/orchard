#!/usr/bin/env python3
"""Fetch a specific public Orchard release. Installation is always explicit."""

import argparse
import hashlib
import json
import os
import platform
import plistlib
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

REPO = "seezatnap/orchard"
FILES = {
    "coordinator": "Orchard-Coordinator-Mac.zip",
    "mac": "Orchard-Mac.zip",
    "linux": "worker.pyz",
    "agent": "orchard-agent.pyz",
}
MACS = {
    "coordinator": ("Orchard Coordinator.app", "dev.orchard.coordinator"),
    "mac": ("Orchard.app", "dev.orchard.runner"),
}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def version(value):
    require(
        re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value), "Use a version like 0.6.19."
    )
    return tuple(map(int, value.split(".")))


def asset_info(data, tag, name):
    require(
        data["tag_name"] == tag and not data["draft"] and not data["prerelease"],
        "Expected a published, stable release.",
    )
    matches = [a for a in data["assets"] if a["name"] == name]
    require(len(matches) == 1, f"Missing or ambiguous release asset {name}.")
    asset = matches[0]
    digest = asset.get("digest") or ""
    require(
        re.fullmatch(r"sha256:[0-9a-f]{64}", digest), "Missing GitHub SHA-256 digest."
    )
    require(0 < asset["size"] <= 512 * 1024**2, "Unexpected asset size.")
    return digest[7:], asset["size"]


def download(component, release, directory, pin=None, *, quiet=False):
    version(release)
    name = FILES[component]
    tag = "v" + release
    api = f"https://api.github.com/repos/{REPO}/releases/tags/{tag}"
    with urllib.request.urlopen(api, timeout=30) as r:
        expected, size = asset_info(json.load(r), tag, name)
    require(
        not pin or expected == pin.lower(), "Release differs from the pinned checksum."
    )
    path = directory / name
    url = f"https://github.com/{REPO}/releases/download/{tag}/{name}"
    digest = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=90) as r, path.open("xb") as f:
        require(r.geturl().startswith("https://"), "Insecure download redirect.")
        while chunk := r.read(1024**2):
            require(
                f.tell() + len(chunk) <= size, "Download exceeded the release size."
            )
            digest.update(chunk)
            f.write(chunk)
        require(
            f.tell() == size and digest.hexdigest() == expected,
            "Corrupt or incomplete download.",
        )
    if not quiet:
        print(f"Verified {name} {tag}  {expected}", flush=True)
    return path


def replace(current, new, backup, *, quiet=False):
    require(not os.path.lexists(backup), f"Backup already exists at {backup}")
    current.rename(backup)
    try:
        new.rename(current)
    except OSError:
        backup.rename(current)
        raise
    if not quiet:
        print(f"Previous installation saved at {backup}", flush=True)


def stage_mac(component, release, archive, current):
    name, _ = MACS[component]
    require(
        sys.platform == "darwin" and platform.machine() == "arm64",
        "Requires Apple silicon.",
    )
    require(current.name == name and current.is_dir(), f"Choose the installed {name}.")
    subprocess.run(
        ["/usr/bin/ditto", "-xk", archive, archive.parent / "stage"], check=True
    )
    new = archive.parent / "stage" / name
    verify_mac(component, release, current, new)
    return new


def verify_mac(component, release, current, new):
    name, identifier = MACS[component]
    for app in (current, new):
        require(app.name == name and not app.is_symlink(), "Unexpected app path.")
        meta = plistlib.loads((app / "Contents/Info.plist").read_bytes())
        require(meta["CFBundleIdentifier"] == identifier, "Wrong app identifier.")
        installed = meta["CFBundleShortVersionString"]
        if app == current:
            require(
                version(installed) < version(release),
                f"Installed version is {installed}.",
            )
        else:
            require(installed == release, "Unexpected app version.")
            if component == "coordinator":
                require(
                    meta.get("CFBundleExecutable") == "Orchard Coordinator"
                    and all(
                        os.access(app / "Contents/MacOS" / exe, os.X_OK)
                        for exe in ("Orchard Coordinator", "orchard-server")
                    ),
                    "Missing coordinator executable.",
                )
            subprocess.run(
                ["/usr/bin/codesign", "--verify", "--deep", "--strict", new], check=True
            )


def install_mac(component, release, archive, current, backup):
    new = stage_mac(component, release, archive, current)
    processes = (
        ["Orchard Coordinator", "orchard-server"]
        if component == "coordinator"
        else ["Orchard"]
    )
    waiting = False
    while True:
        states = [
            subprocess.run(
                ["/usr/bin/pgrep", "-x", name], check=False, stdout=subprocess.DEVNULL
            ).returncode
            for name in processes
        ]
        require(
            all(code in (0, 1) for code in states),
            "Could not determine whether Orchard is running.",
        )
        if all(states):
            break
        if not waiting:
            print(
                "Staged. Waiting for you to drain work and quit the app. Ctrl-C cancels this update.",
                flush=True,
            )
            waiting = True
        time.sleep(2)
    replace(current, new, backup)
    subprocess.run(["/usr/bin/open", current], check=True)
    print("Check Keychain prompts and confirm the connection in Fleet.")


def systemctl(*args):
    return subprocess.check_output(["/usr/bin/systemctl", *args], text=True).strip()


def install_linux(new, current, backup):
    unit = "orchard-worker.service"
    require(
        sys.platform == "linux" and os.geteuid() == 0,
        "Run as root on a systemd worker.",
    )
    require(
        current.is_file() and current.stat().st_uid == 0,
        "Expected a root-owned Linux installation.",
    )
    require(not os.path.lexists(backup), f"Backup already exists at {backup}")
    with zipfile.ZipFile(current) as z:
        require(
            b"SIGUSR1, draining" in z.read("__main__.py"),
            "Existing worker lacks graceful drain.",
        )
    if new.read_bytes() == current.read_bytes():
        print("Already installed.")
        return

    def state(prop):
        return systemctl("show", unit, "-p", prop, "--value")

    require(
        state("ActiveState") == "active" and str(current) in state("ExecStart"),
        "Expected an active Orchard systemd worker.",
    )
    print("Draining jobs and uploads. Waiting for a clean exit…", flush=True)
    systemctl("kill", "--kill-whom=main", "--signal=SIGUSR1", unit)
    while state("ActiveState") in ("active", "deactivating"):
        time.sleep(2)
    require(
        state("ActiveState") == "inactive" and state("Result") == "success",
        "Drain failed. Original executable remains installed.",
    )
    new.chmod(0o644)
    replace(current, new, backup)
    systemctl("start", unit)
    time.sleep(4)
    require(
        state("ActiveState") == "active" and state("NRestarts") == "0",
        "Check journalctl -u orchard-worker before restoring the backup.",
    )
    print("Service started. Confirm a fresh heartbeat in Fleet.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("component", choices=FILES)
    parser.add_argument("version")
    parser.add_argument(
        "--sha256", help="Also require this independently supplied digest"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Install over an existing copy, retaining a backup",
    )
    parser.add_argument("--path", type=Path, help="Installed Mac app or agent path")
    args = parser.parse_args()
    version(args.version)
    kind = args.component
    if kind in MACS:
        current = args.path or Path.home() / "Applications/Orchard" / MACS[kind][0]
        if not args.path and not current.exists():
            current = Path.home() / "Applications" / MACS[kind][0]
    elif kind == "linux":
        require(not args.path, "Linux uses /opt/orchard/worker.pyz.")
        current = Path("/opt/orchard/worker.pyz")
    else:
        current = args.path or Path(FILES[kind])
    current = current.expanduser().absolute()
    root = current.parent if args.apply else Path.cwd()
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        new = download(kind, args.version, Path(tmp), args.sha256)
        if kind in ("agent", "linux"):
            with zipfile.ZipFile(new) as z:
                require(
                    "__main__.py" in z.namelist() and not z.testzip(),
                    "Invalid Python bundle.",
                )
        if not args.apply:
            dest = root / new.name
            os.link(new, dest)
            print(f"Downloaded {dest}. Installed software is unchanged.")
            return
        require(
            current.exists() and not current.is_symlink(),
            "Choose a real existing installation.",
        )
        backup = current.with_name(current.name + ".before-" + args.version)
        if kind in MACS:
            install_mac(kind, args.version, new, current, backup)
        elif kind == "linux":
            install_linux(new, current, backup)
        else:
            require(
                current.is_file() and current.name == FILES[kind],
                "Choose orchard-agent.pyz.",
            )
            new.chmod(0o755)
            replace(current, new, backup)


if __name__ == "__main__":
    try:
        main()
    except (
        ValueError,
        KeyError,
        OSError,
        subprocess.CalledProcessError,
        zipfile.BadZipFile,
    ) as exc:
        sys.exit(f"Orchard upgrade failed — {exc}")
