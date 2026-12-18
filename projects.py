"""One project format policy for the coordinator, agent and worker (Python 3.9+)."""

import gzip
import os
import re
import shutil
import stat
import struct
import tarfile
import unicodedata
import zipfile
import zlib
from contextlib import nullcontext
from pathlib import Path, PurePosixPath

RESOURCE_NAME = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}"
RESOURCE_LIMIT = 32


def check_resources(environment, dataset, requirements):
    if environment and requirements:
        raise ValueError(
            "Choose a prebuilt environment or a requirements file. Remove one of them."
        )
    for field, name in (("environment", environment), ("dataset", dataset)):
        if name and not re.fullmatch(RESOURCE_NAME, name):
            raise ValueError(
                f"Use a {field} name from the worker list, up to 64 ASCII letters, numbers, dots, underscores or dashes starting with a letter or number."
            )


INLINE = 128 * 1024**2
INLINE_ARCHIVE = 12 * 1024**2
DEFAULT_TIMEOUT = 3600
INLINE_HINT = (
    "Reduce the ZIP or tar.gz to 12 MiB or less (128 MiB expanded). "
    "With R2, use orchard-agent submit --project ARCHIVE for automatic multipart upload "
    "or upload-source followed by submit --source ID."
)
CHUNK = 256 * 1024
FORMAT = "Send a ZIP or gzip-compressed tar (.tar.gz or .tgz) with the project files at its root."


def timeout_warning(seconds, project):
    """Project submissions only. A staged source may have unknown size on the client."""
    if seconds is None:
        limit = f"the default {DEFAULT_TIMEOUT} seconds"
    elif seconds <= 300 and (project is None or project["bytes"] > INLINE_ARCHIVE):
        limit = "only 1 second" if seconds == 1 else f"only {seconds} seconds"
    else:
        return None
    return (
        f"This project has {limit} per attempt, including download and setup. "
        "For longer jobs, increase the timeout. For example, --timeout 14400 allows four hours."
    )


class InvalidProject(ValueError):
    def __init__(self, message, hint=FORMAT, code="invalid_archive"):
        super().__init__(message)
        self.hint, self.code = hint, code


def check_archive_size(size, storage):
    """Check compressed size before reading an archive or encoding the job body."""
    if storage["backend"] == "r2":
        if size > storage["file_limit"]:
            raise InvalidProject(
                f"Archive is {size:,} bytes. R2 allows {storage['file_limit']:,} bytes per file.",
                "Package fewer files or use a worker dataset.",
                "archive_too_large",
            )
    elif size > INLINE_ARCHIVE:
        raise InvalidProject(
            f"Archive is {size:,} bytes. Inline archive exceeds 12 MiB on this local-storage coordinator.",
            INLINE_HINT,
            "archive_too_large",
        )


def relative(name):
    p = PurePosixPath(name)
    if (
        p.is_absolute()
        or ".." in p.parts
        or "\\" in name
        or ":" in name
        or any(ord(ch) < 32 for ch in name)
        or len(p.parts) > 100
        or len(name.encode(errors="replace")) > 1024
        or any(len(part.encode(errors="replace")) > 255 for part in p.parts)
    ):
        raise InvalidProject(
            "Unsafe or unsupported archive path.",
            "Use short relative paths without '..', drive letters or backslashes.",
        )
    return str(p)


def input_names(key_file=None):
    """Snapshot both configured names and symlink targets once per selection."""

    def names(*paths):
        return {
            Path(name).name.casefold()
            for path in paths
            if path and str(path) != os.devnull
            for name in (path, os.path.realpath(path))
        }

    return (
        {"orchard.db"} | names(os.getenv("ORCHARD_DB")),
        names(
            key_file, os.getenv("ORCHARD_KEY_FILE"), os.getenv("ORCHARD_STORAGE_CONFIG")
        ),
    )


def check_input(name, key_file=None, *, policy=None):
    """Apply only to selected project inputs, never job results."""
    path = PurePosixPath(relative(name))
    leaf = path.name.casefold()
    databases, private = policy or input_names(key_file)
    if (
        any(part.startswith(".") for part in path.parts)
        or leaf in private
        or leaf.endswith((".key", ".pem", ".p12", ".pfx", ".coordinator.lock"))
        or re.fullmatch(r"id_(rsa|dsa|ecdsa|ed25519|ecdsa_sk|ed25519_sk|xmss)", leaf)
        or any(leaf == db or leaf.startswith((db + "-", db + ".")) for db in databases)
    ):
        raise InvalidProject(
            f"Refusing likely credentials, hidden files or coordinator state at {str(path)!r}.",
            "Remove this file from the archive or use --include to select only clean project files.",
            "sensitive_project_path",
        )


def checked_manifest(metadata):
    """Old records without a complete manifest must be inspected again."""
    if not isinstance(metadata, dict):
        return False
    paths = metadata.get("paths")
    if (
        not isinstance(paths, list)
        or not paths
        or len(paths) != metadata.get("files")
        or not all(isinstance(p, str) for p in paths)
    ):
        return False
    policy = input_names()
    for name in paths:
        check_input(name, policy=policy)
    return True


class Limited:
    """Bound gzip expansion including tar padding and extended headers."""

    def __init__(self, stream, limit, check):
        self.stream, self.left, self.check = stream, limit + 16 * 1024**2, check

    def read(self, size):
        self.check()
        data = self.stream.read(min(size, self.left + 1))
        self.left -= len(data)
        if self.left < 0:
            raise InvalidProject(
                "Tar stream exceeds its expansion budget.",
                "Reduce data or archive metadata.",
            )
        return data


def inspect_project(
    source,
    limit=INLINE,
    folder=None,
    check=lambda: None,
    required=(),
    *,
    include_paths=False,
    key_file=None,
    result_zip=False,
):
    """Read every regular file, including checksums, before accepting the archive."""
    policy = None if result_zip else input_names(key_file)
    names, seen = set(), {}
    count = total = 0
    free = (
        shutil.disk_usage(folder).free - 1024**3
        if folder and isinstance(source, Path)
        else None
    )

    def member(name, size, directory, mode, opener):
        nonlocal count, total
        check()
        count += 1
        total += size
        if count > 5000 or total > limit or size < 0:
            raise InvalidProject(
                f"Project exceeds 5,000 entries or {limit:,} expanded bytes.",
                "Package only the source and required dependencies.",
            )
        if free is not None and total > free:
            raise OSError(
                "Free scratch space on the worker. Expansion requires 1 GiB of headroom."
            )
        path = relative(name)
        if path == "." and directory:
            return
        if path == "." or (directory and size):
            raise InvalidProject(f"Invalid archive entry {name[:160]!r}.")
        if not result_zip:
            check_input(path, policy=policy)
        parts = path.split("/")
        for n in range(1, len(parts) + 1):
            part = "/".join(parts[:n])
            key = unicodedata.normalize("NFC", part).casefold()
            is_dir = directory or n < len(parts)
            if key in seen and (seen[key] != (part, is_dir) or not is_dir):
                raise InvalidProject(
                    f"Conflicting archive path {part!r}.",
                    "Remove duplicates and paths differing only by case.",
                )
            seen[key] = (part, is_dir)
        if folder:
            target = folder / path
            (target if directory else target.parent).mkdir(parents=True, exist_ok=True)
        if directory:
            return
        names.add(path)
        with opener() as src, target.open("xb") if folder else nullcontext() as dst:
            left = size
            while True:
                check()
                data = src.read(CHUNK)
                if not data:
                    break
                left -= len(data)
                if left < 0:
                    raise InvalidProject(f"Incorrect size for {path!r}.")
                if dst:
                    dst.write(data)
            if left:
                raise InvalidProject(f"Truncated file {path!r}.")
        if folder and mode & 0o111:
            target.chmod(0o700)

    with source.open("rb") if isinstance(source, Path) else nullcontext(source) as raw:
        magic = raw.read(4)
        raw.seek(0)
        try:
            if magic[:2] == b"PK":
                fmt = "zip"
                # Bound the directory before ZipFile materializes all members.
                end = zipfile._EndRecData(raw)
                if not end or end[4] > 5000 or end[5] > 16 * 1024**2:
                    raise InvalidProject(
                        "Invalid or oversized ZIP directory (maximum 5,000 entries)."
                    )
                with zipfile.ZipFile(raw) as archive:
                    for item in archive.infolist():
                        mode = item.external_attr >> 16
                        if (
                            item.flag_bits & 1
                            or item.orig_filename != item.filename
                            or stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR)
                            or item.compress_type
                            not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        ):
                            raise InvalidProject(
                                f"Unsupported ZIP entry {relative(item.filename)[:160]!r}.",
                                "Use unencrypted stored or deflated files without links.",
                            )
                        member(
                            item.filename,
                            item.file_size,
                            item.is_dir(),
                            mode,
                            lambda item=item: archive.open(item),
                        )
            elif not result_zip and magic[:2] == b"\x1f\x8b":
                fmt = "tar.gz"
                with gzip.GzipFile(fileobj=raw) as gz:
                    stream = Limited(gz, limit, check)
                    with tarfile.open(
                        fileobj=stream, mode="r|", errorlevel=2
                    ) as archive:
                        for item in archive:
                            if not (item.isdir() or item.isreg()) or item.issparse():
                                raise InvalidProject(
                                    f"Unsupported tar entry {relative(item.name)[:160]!r}.",
                                    "Use regular files and directories only. Remove links and special files.",
                                )
                            member(
                                item.name,
                                item.size,
                                item.isdir(),
                                item.mode,
                                lambda item=item: archive.extractfile(item),
                            )
                    while stream.read(CHUNK):
                        pass  # verify the gzip footer
            else:
                raise InvalidProject("Unrecognized project data.")
        except InvalidProject:
            raise
        except (
            struct.error,
            zipfile.BadZipFile,
            tarfile.TarError,
            gzip.BadGzipFile,
            EOFError,
            zlib.error,
            ValueError,
            NotImplementedError,
            OverflowError,
            RecursionError,
        ) as exc:
            raise InvalidProject(
                "Corrupt, truncated or unsupported project archive.",
                "Rebuild the archive from the original files and upload it again.",
            ) from exc
    if not names:
        raise InvalidProject("The archive contains no project files.")
    check_required(names, required)
    result = {"format": fmt, "files": len(names), "bytes": total}
    if include_paths:
        result["paths"] = sorted(names)
    return result


def check_required(names, required):
    missing = sorted({relative(p) for p in required} - names)
    if missing:
        raise InvalidProject(
            "Missing project files: " + ", ".join(missing[:10]),
            "Check the archive root and filename case. Add missing paths with --include.",
            "missing_files",
        )
