"""Build a self-contained standard-library Linux worker and systemd installer."""

import shutil
import tarfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
MODULES = (
    "worker",
    "upgrade",
    "orchard",
    "projects",
    "telemetry",
    "restricted",
    "journal",
    "memory_watch",
    "transfers",
)


def build(out):
    out.mkdir(exist_ok=True, parents=True)
    with zipfile.ZipFile(out / "worker.pyz", "w", zipfile.ZIP_DEFLATED) as z:
        z.write(HERE / "runner.py", "__main__.py")
        for name in MODULES:
            z.write(ROOT / (name + ".py"), name + ".py")
    for name in ("orchard-worker.service", "install.sh"):
        shutil.copyfile(HERE / name, out / name)
    with tarfile.open(out / "Orchard-Linux.tar.gz", "w:gz") as tar:
        for name in ("worker.pyz", "orchard-worker.service", "install.sh"):
            tar.add(out / name, arcname="orchard-linux/" + name)


if __name__ == "__main__":
    build(ROOT / "build" / "linux")
