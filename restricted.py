"""Experimental offline macOS runner for trusted CPU jobs, Python 3.9+."""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

LAUNCHER = "/usr/bin/sandbox-exec"
# Only parameter values from the local worker enter the profile. Submitted
# commands remain argv elements. No general access to /Users, /tmp or /Volumes.
PROFILE = """
(version 1)
(deny default)
(import "dyld-support.sb")
(allow process-fork process-exec* sysctl-read)
(allow file-read* file-map-executable
    (subpath "/bin") (subpath "/usr/bin") (subpath "/usr/lib")
    (subpath "/usr/libexec") (subpath "/usr/share")
    (subpath "/System/Library") (subpath "/Library/Developer/CommandLineTools")
    (subpath "/Applications/Xcode.app")
    (literal "/dev/null") (literal "/dev/random") (literal "/dev/urandom"))
(allow file-read-metadata
    (path-ancestors (param "SCRATCH"))
    (literal "/Applications") (literal "/Library") (literal "/Library/Developer")
    (literal "/") (literal "/usr") (literal "/private") (literal "/private/var"))
(allow file-write-data (literal "/dev/null"))
(allow file-read* file-write* file-map-executable (subpath (param "SCRATCH")))
"""
DATA = """
(allow file-read-metadata (path-ancestors (param "DATA")))
(allow file-read* (subpath (param "DATA")))
"""


def configure(scratch, env):
    for name in ("home", "tmp"):
        (scratch / name).mkdir(mode=0o700)
    tools = Path("/Library/Developer/CommandLineTools")
    if (tools / "usr/bin/python3").is_file():
        bins = [tools / "usr/bin"]
        sdk = tools / "SDKs/MacOSX.sdk"
    else:
        tools = Path("/Applications/Xcode.app/Contents/Developer")
        bins = [
            tools / "Toolchains/XcodeDefault.xctoolchain/usr/bin",
            tools / "usr/bin",
        ]
        sdk = tools / "Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk"
    env.update(
        HOME=str(scratch / "home"),
        TMPDIR=str(scratch / "tmp"),
        PATH=os.pathsep.join([*map(str, bins), "/usr/bin", "/bin"]),
        DEVELOPER_DIR=str(tools),
        SDKROOT=str(sdk),
        ORCHARD_RESTRICTED="1",
        PIP_NO_INDEX="1",
        PYTHONNOUSERSITE="1",
    )


def wrap(argv, scratch, dataset=None):
    args = [LAUNCHER, "-D", "SCRATCH=" + str(scratch)]
    if dataset:
        args += ["-D", "DATA=" + dataset]
    return [*args, "-p", PROFILE + (DATA if dataset else ""), *argv]


def preflight():
    if sys.platform != "darwin" or not os.access(LAUNCHER, os.X_OK):
        raise ValueError("Restricted mode requires macOS with sandbox-exec.")
    with tempfile.TemporaryDirectory(prefix="orchard-check-") as folder:
        parent = Path(folder).resolve()
        scratch = parent / "scratch"
        scratch.mkdir()
        (parent / "outside").write_text("private")
        env = {}
        configure(scratch, env)
        # Confirm that child processes can use scratch but can't read a file
        # that would ordinarily be accessible to this account.
        command = (
            'echo ok > "$HOME/check" && /bin/cat "$HOME/check" && ! /bin/cat ../outside'
        )
        probe = subprocess.run(
            wrap(["/bin/bash", "-c", command], scratch),
            cwd=scratch,
            env=env,
            check=False,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=8,
        )
        if probe.returncode or probe.stdout != b"ok\n":
            raise ValueError(
                "Restricted mode failed its read/write check. Verify sandbox-exec and macOS compatibility."
            )
