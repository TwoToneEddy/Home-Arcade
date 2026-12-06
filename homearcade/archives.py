"""Inspect and extract portable game archives into newly allocated library folders."""

import os
import re
import shutil
import stat
import tarfile
import tempfile
import zipfile
from contextlib import contextmanager
from pathlib import Path

from .common import relative

EXTENSIONS = (".tar.gz", ".tar.bz2", ".tar.xz", ".tgz", ".tbz2", ".txz", ".zip", ".tar")


def extension(name):
    return next((ext for ext in EXTENSIONS if name.lower().endswith(ext)), "")


def members(archive):
    if isinstance(archive, zipfile.ZipFile):
        for info in archive.infolist():
            kind = stat.S_IFMT(info.external_attr >> 16)
            if kind not in (0, stat.S_IFDIR, stat.S_IFREG) or info.flag_bits & 1:
                raise ValueError("Encrypted archives and links are unsupported.")
            yield info.filename, info.is_dir(), info.file_size, info
    else:
        for info in archive:
            if not (info.isdir() or info.isreg()) or info.issparse():
                raise ValueError(
                    "Archive contains a link, sparse file or special entry."
                )
            yield info.name, info.isdir(), info.size, info


def inspect_archive(source, dest=None):
    ext = extension(source.name)
    if not ext:
        raise ValueError("Choose a ZIP or TAR archive.")
    seen = {}
    files = set()
    executables = []
    available = shutil.disk_usage(dest).free if dest else None
    opener = zipfile.ZipFile if ext == ".zip" else tarfile.open
    try:
        with opener(source, "r" if ext == ".zip" else "r:*") as archive:
            for index, (raw, directory, size, member) in enumerate(members(archive)):
                if index >= 500000:
                    raise ValueError("Archive contains too many entries.")
                raw = raw.replace("\\", "/")
                while raw.startswith("./"):
                    raw = raw[2:]
                if directory and raw in ("", "."):
                    continue
                name = relative(raw.rstrip("/") if directory else raw)
                path = Path(name)
                for part in (*reversed(path.parents), path):
                    if part == Path("."):
                        continue
                    spelling = part.as_posix()
                    identity = spelling.casefold()
                    entry = (spelling, directory or part != path)
                    old = seen.setdefault(identity, entry)
                    if old != entry:
                        raise ValueError(f"Conflicting archive path: {name}")
                if directory:
                    if dest:
                        (dest / path).mkdir(parents=True, exist_ok=True)
                    continue
                if name in files:
                    raise ValueError(f"Duplicate archive member: {name}")
                files.add(name)
                if path.suffix.lower() == ".exe":
                    executables.append(name)
                if dest:
                    available -= size
                    if available < 0:
                        raise ValueError(
                            "The library has insufficient free space for this archive."
                        )
                    target = dest / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    stream = (
                        archive.open(member)
                        if ext == ".zip"
                        else archive.extractfile(member)
                    )
                    with stream as src, target.open("xb") as out:
                        shutil.copyfileobj(src, out, length=1024**2)
    except (zipfile.BadZipFile, tarfile.TarError, EOFError, NotImplementedError) as exc:
        raise ValueError(f"Could not read archive: {exc}") from exc
    return sorted(executables, key=str.casefold)


@contextmanager
def library_folder(destination, source=None):
    if source is None:
        yield destination, lambda: None
        return
    if destination.exists() or destination.is_symlink():
        raise ValueError("The destination already exists. Choose a new library folder.")
    with tempfile.TemporaryDirectory(
        prefix=".homearcade-import-", dir=destination.parent
    ) as tmp:
        stage = Path(tmp) / "game"
        stage.mkdir()
        inspect_archive(source, stage)
        moved = False

        def commit():
            nonlocal moved
            # Reserve the final name exclusively even when two imports finish together.
            if os.name == "nt":
                stage.rename(
                    destination
                )  # Windows rename refuses an existing destination.
                moved = True
                return
            destination.mkdir()
            try:
                os.replace(stage, destination)
            except BaseException:
                destination.rmdir()
                raise
            moved = True

        try:
            yield stage, commit
        except BaseException:
            if moved:
                shutil.rmtree(destination)
            raise


def uploaded_path(directory, token):
    if not re.fullmatch(
        r"[a-f0-9]{32}(?:\.tar\.(?:gz|xz|bz2)|\.(?:zip|tar|tgz|tbz2|txz))", token
    ):
        raise ValueError("Invalid archive upload.")
    return directory / token
