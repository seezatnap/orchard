"""Build the self-contained, standard-library agent downloaded from Orchard."""

import io
import zipfile
from pathlib import Path


def bundle():
    stream = io.BytesIO()
    stream.write(b"#!/usr/bin/env python3\n")
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as z:
        for name in ("orchard_agent", "orchard", "projects", "transfers", "memory_watch"):
            path = Path(__file__).with_name(name + ".py")
            z.writestr(
                "__main__.py" if name == "orchard_agent" else path.name,
                path.read_bytes(),
            )
    return stream.getvalue()


if __name__ == "__main__":
    out = Path("orchard-agent.pyz")
    out.write_bytes(bundle())
    out.chmod(0o755)
