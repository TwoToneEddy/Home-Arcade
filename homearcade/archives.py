"""Inspect and extract portable game archives into newly allocated library folders."""

import hashlib
import os
import re
import shutil
import stat
import tarfile
import tempfile
import zipfile
from contextlib import contextmanager
from pathlib import Path

import rarfile

from .common import relative

EXTENSIONS = (".tar.gz", ".tar.bz2", ".tar.xz", ".tgz", ".tbz2", ".txz", ".zip", ".tar", ".rar")


def extension(name):
    return next((ext for ext in EXTENSIONS if name.lower().endswith(ext)), "")


def check_rar_header(info):
    if info.type == rarfile.RAR_BLOCK_MAIN and info.flags & rarfile.RAR_MAIN_VOLUME:
        raise ValueError("Choose a single-volume RAR archive.")


def open_archive(source, ext):
    if ext == ".rar":
        return rarfile.RarFile(source, errors="strict", info_callback=check_rar_header, part_only=True)
    if ext == ".zip":
        return zipfile.ZipFile(source)
    return tarfile.open(source, "r:*")


def members(archive):
    if isinstance(archive, zipfile.ZipFile):
        for info in archive.infolist():
            kind = stat.S_IFMT(info.external_attr >> 16)
            if kind not in (0, stat.S_IFDIR, stat.S_IFREG) or info.flag_bits & 1:
                raise ValueError("Encrypted archives and links are unsupported.")
            yield info.filename, info.is_dir(), info.file_size, info
    elif isinstance(archive, rarfile.RarFile):
        if archive.needs_password():
            raise ValueError("Password-protected RAR archives are unsupported.")
        for info in archive.infolist():
            if info.file_redir or info.is_symlink() or not (info.is_dir() or info.is_file()):
                raise ValueError("Archive contains a link or special entry.")
            if info.host_os == rarfile.RAR_OS_UNIX and stat.S_IFMT(info.mode or 0) not in (
                0, stat.S_IFDIR, stat.S_IFREG,
            ):
                raise ValueError("Archive contains a special entry.")
            yield info.filename, info.is_dir(), info.file_size, info
    else:
        for info in archive:
            if not (info.isdir() or info.isreg()) or info.issparse():
                raise ValueError(
                    "Archive contains a link, sparse file or special entry."
                )
            yield info.name, info.isdir(), info.size, info


def inspect_archive(source, dest=None, advance=None, manifest=None):
    ext = extension(source.name)
    if not ext:
        raise ValueError("Choose a ZIP, TAR or RAR archive.")
    seen = {}
    files = set()
    executables = []
    available = shutil.disk_usage(dest).free if dest else None
    try:
        with open_archive(source, ext) as archive:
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
                        if ext in (".zip", ".rar")
                        else archive.extractfile(member)
                    )
                    checksum = hashlib.sha256()
                    written = 0
                    with stream as src, target.open("xb") as out:
                        while block := src.read(1024**2):
                            written += out.write(block)
                            checksum.update(block)
                            if advance:
                                advance(len(block))
                    if written != size:
                        raise ValueError(f"Extracted size differs from archive entry: {name}")
                    if manifest is not None:
                        manifest[name] = [written, checksum.hexdigest()]
                elif advance:
                    advance(size)
    except rarfile.RarCannotExec as exc:
        raise ValueError("Install unrar on the server to extract compressed RAR archives.") from exc
    except (rarfile.Error, zipfile.BadZipFile, tarfile.TarError, EOFError, NotImplementedError) as exc:
        raise ValueError(f"Could not read archive: {exc}") from exc
    return sorted(executables, key=str.casefold)


@contextmanager
def library_folder(destination, source=None, advance=None):
    if source is None:
        yield None, lambda: None
        return
    if destination.exists() or destination.is_symlink():
        raise ValueError("The destination already exists. Choose a new library folder.")
    with tempfile.TemporaryDirectory(
        prefix=".homearcade-import-", dir=destination.parent
    ) as tmp:
        stage = Path(tmp) / "game"
        stage.mkdir()
        manifest = {}
        inspect_archive(source, stage, advance, manifest)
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
            yield manifest, commit
        except BaseException:
            if moved:
                shutil.rmtree(destination)
            raise


def uploaded_path(directory, token):
    if not re.fullmatch(
        r"[a-f0-9]{32}(?:\.tar\.(?:gz|xz|bz2)|\.(?:rar|zip|tar|tgz|tbz2|txz))", token
    ):
        raise ValueError("Invalid archive upload.")
    return directory / token
