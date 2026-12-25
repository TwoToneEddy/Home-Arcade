"""Native launch methods for games distributed as source data rather than Windows apps."""

from __future__ import annotations

from collections.abc import Iterable
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import zipfile

import requests
from filelock import FileLock

from .common import digest, inside, relative
from .models import Game, Report

LONGSHOT = "https://git.magicbean.dev/MagicBeanDev/Longshot/releases/download/v4.0.0/longshot-builder-v4.0.0-"
LANTERN = "https://github.com/Awakenchan/LanternEngine/releases/download/v0.9.43/LanternEngine-v0.9.43-"
# Hashes from Longshot's release SHA256SUMS and GitHub's Lantern release asset digests.
ASSETS = {
    "longshot": {
        "windows": (
            LONGSHOT + "windows-x64.exe",
            "24645e9f4042b2c970f933a55752fd1adc5db5710a0fe7b1a602d991777f23ac",
        ),
        "linux": (
            LONGSHOT + "linux-x64",
            "71a5acf3ea699ad13ba95f805b5793211a6d16a3bcd61275ac0992786b867861",
        ),
    },
    "lantern": {
        "windows": (
            LANTERN + "win64.zip",
            "8d23c3ff3e43bd0778695313964ab06d59ca38b40a4c2613d56f329f631bb309",
        ),
        "linux": (
            LANTERN + "linux-x64.tar.gz",
            "3d9fb6a2833049c7a6fac0060e83606e932cf9267d711250df002f437bbed303",
        ),
    },
}
# These runtimes always save to a fixed place, so no detection is needed.
SAVE_RULES = {
    "longshot": "GAME/.homearcade/profile/saves/save",
    "lantern": "GAME/.homearcade/user/savedata",
}


# Bloodborne's save folder, and the file in it that the game can't start without.
LANTERN_SAVE = "SPRJ0005"
LANTERN_SLOTS = "userdata0010"


def lantern_save_id(sfo: bytes) -> str:
    """Return the ID that Lantern Engine files saves under, from the game's param.sfo.

    This can differ from the game's own ID. CUSA03173 saves under CUSA00207, for example.
    """
    try:
        magic, _, keys, values, count = struct.unpack_from("<4s4I", sfo)
        if magic != b"\0PSF":
            raise ValueError
        found = {}
        for i in range(count):
            key, _, size, _, value = struct.unpack_from("<HHIII", sfo, 20 + 16 * i)
            name = sfo[keys + key : sfo.index(b"\0", keys + key)].decode()
            if name in ("INSTALL_DIR_SAVEDATA", "TITLE_ID"):
                data = sfo[values + value : values + value + size]
                found[name] = data.split(b"\0")[0].decode("ascii")
    except (struct.error, ValueError) as error:
        raise ValueError("The game's sce_sys/param.sfo is damaged.") from error
    gid = found.get("INSTALL_DIR_SAVEDATA") or found.get("TITLE_ID") or ""
    if not re.fullmatch(r"[A-Z]{4}[0-9]{5}", gid):
        raise ValueError("The game's sce_sys/param.sfo has no save ID.")
    return gid


def lantern_saves(names: Iterable[str], save_id: str) -> dict[str, str]:
    """Pick the Bloodborne save files out of an uploaded folder.

    Returns the path of each one below "savedata", keyed by its uploaded name. The upload can be
    the save folder itself or any folder above it, but must hold only one set of saves.
    """
    paths = {name: PurePosixPath(name.replace("\\", "/")) for name in names}
    folders = {p.parent for p in paths.values() if p.name == LANTERN_SLOTS}
    if not folders:
        raise ValueError(
            f"No Bloodborne saves found. Choose the {LANTERN_SAVE} folder that holds {LANTERN_SLOTS}."
        )
    if len(folders) > 1:
        raise ValueError(
            "That folder holds more than one set of saves. Choose one of these: "
            + ", ".join(sorted(map(str, folders)))
        )
    folder = folders.pop()
    # Lantern Engine keeps the save's title and date in a second folder beside it.
    details = folder.with_name(folder.name + ".sce_sys") if folder.name else None
    target = f"1/{save_id}/{LANTERN_SAVE}"
    result = {}
    for name, path in paths.items():
        if path.parent == folder and re.fullmatch(
            r"(?:userdata|backup)[0-9]{4}|icon0\.png|(?:sce_)?param\.bin", path.name
        ):
            result[name] = f"{target}/{path.name}"
        elif path.parent == details:
            result[name] = f"{target}.sce_sys/{relative(path.name)}"
    return result


def game_input(kind: str, files: Iterable[str]) -> str:
    """Find the one supported input in the published files. An empty string means the root."""
    paths = [Path(name) for name in files]
    if any(p.parts[0].casefold() == ".homearcade" for p in paths):
        raise ValueError("The .homearcade folder is reserved for client runtime files")
    if kind == "longshot":
        matches = {p for p in paths if p.suffix.lower() in (".nup", ".nx")}
        parents = {parent for p in paths for parent in p.parents}
        matches.update(
            p.parent
            for p in parents
            if p.name == "romfs" and p.parent / "exefs" in parents
        )
        expected = "a .nup or .nx file, or one folder containing romfs and exefs"
    elif kind == "lantern":
        matches = {p.parent for p in paths if p.name == "eboot.bin"}
        expected = "one Bloodborne game folder containing eboot.bin"
    else:
        raise ValueError("Unknown launch method")
    if len(matches) != 1:
        raise ValueError(
            f"Select a game folder containing exactly one supported input: {expected}"
        )
    path = matches.pop()
    return "" if path == Path(".") else path.as_posix()


def artifact(cache: Path, url: str, sha: str, report: Report) -> Path:
    """Return a verified runtime download from the cache, fetching or resuming it if needed."""
    cache.mkdir(parents=True, exist_ok=True)
    path = cache / sha
    with FileLock(cache / (sha + ".lock")):
        if path.is_file() and digest(path) == sha:
            return path
        part = path.with_suffix(".part")
        report("Downloading the official runtime…")
        start = part.stat().st_size if part.exists() else 0
        with requests.get(
            url,
            stream=True,
            timeout=(10, 90),
            headers={"Range": f"bytes={start}-"} if start else {},
        ) as response:
            # 416 means there is nothing left to download after the bytes we already have.
            if response.status_code == 416:
                if digest(part) == sha:
                    part.replace(path)
                    return path
                part.unlink()
                raise ValueError("Runtime download changed. Retry installation.")
            response.raise_for_status()
            # A server may ignore the range and send the whole file, so only append to a 206.
            append = start and response.status_code == 206
            if append and not response.headers.get("Content-Range", "").startswith(
                f"bytes {start}-"
            ):
                raise ValueError("Invalid runtime download range")
            with part.open("ab" if append else "wb") as out:
                for block in response.iter_content(1024**2):
                    out.write(block)
        if digest(part) != sha:
            part.unlink()
            raise ValueError("Runtime checksum does not match the official release")
        part.replace(path)
    return path


def unpack_lantern(archive: Path, target: Path, system: str) -> None:
    """Extract a Lantern Engine release into target without its wrapper folder."""
    prefix = "BloodbornePC/" if system == "windows" else "LanternEngine/"

    def output(name: str) -> Path:
        """Map an archive entry to its destination. Windows archives use backslashes."""
        name = name.replace("\\", "/")
        if not name.startswith(prefix):
            raise ValueError("Unexpected Lantern Engine archive layout")
        dest = inside(target, name[len(prefix) :])
        dest.parent.mkdir(parents=True, exist_ok=True)
        return dest

    if system == "windows":
        with zipfile.ZipFile(archive) as z:
            for member in z.infolist():
                if not member.filename.endswith(("/", "\\")):
                    with (
                        z.open(member) as src,
                        output(member.filename).open("xb") as dst,
                    ):
                        shutil.copyfileobj(src, dst)
    else:
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar:
                if member.isdir():
                    continue
                if not member.isfile():
                    raise ValueError(
                        "Unexpected link or special file in Lantern Engine archive"
                    )
                dest = output(member.name)
                with tar.extractfile(member) as src, dest.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
                if member.mode & 0o111:
                    dest.chmod(0o755)


def host_environment() -> dict[str, str]:
    """Return the environment to use for programs outside our own bundle.

    The AppImage points LD_LIBRARY_PATH at its bundled libraries, which can break other
    programs. Restore the value from before it started.
    """
    env = os.environ.copy()
    if getattr(sys, "frozen", False) and os.name != "nt":
        if env.get("LD_LIBRARY_PATH_ORIG"):
            env["LD_LIBRARY_PATH"] = env["LD_LIBRARY_PATH_ORIG"]
        else:
            env.pop("LD_LIBRARY_PATH", None)
    return env


def native_system() -> str:
    """Return "windows" or "linux", or raise ValueError if the runtimes don't support it."""
    if platform.machine().lower() not in {"amd64", "x86_64"} or sys.platform not in {
        "linux",
        "win32",
    }:
        raise ValueError("This game runtime requires 64-bit Windows or x86-64 Linux")
    return "windows" if os.name == "nt" else "linux"


def install(game: Game, dest: Path, state: Path, cache: Path, report: Report) -> None:
    """Set up the runtime for an installed game, inside its .homearcade folder."""
    kind = game["runtime"]
    system = native_system()
    url, sha = ASSETS[kind][system]
    root = inside(dest, ".homearcade")
    root.mkdir(exist_ok=True)
    asset = artifact(cache, url, sha, report)
    if kind == "longshot":
        program = root / ("Longshot.exe" if system == "windows" else "Longshot")
        shutil.copyfile(asset, program)
        program.chmod(0o755)
        source = inside(dest, game["game_input"]) if game["game_input"] else dest
        report(
            "Building Longshot from your game files. The first build can take several minutes…"
        )
        log = state / "runtime-setup.log"
        with log.open("wb") as output:
            result = subprocess.run(
                [
                    str(program),
                    "build",
                    "--game",
                    str(source),
                    "--profile",
                    str(root / "profile"),
                    "--builds-dir",
                    str(root / "builds"),
                    "--output",
                    "text",
                    "--compile-shaders",
                    "most",
                ],
                cwd=root,
                env=host_environment(),
                stdout=output,
                stderr=subprocess.STDOUT,
            )
        if result.returncode:
            raise RuntimeError(
                f"Longshot setup exited with code {result.returncode}. Details: {log}"
            )
    else:
        # The outer game install transaction restores the old runtime on failure.
        engine = root / "lantern"
        if engine.exists():
            shutil.rmtree(engine)
        engine.mkdir()
        report("Installing Lantern Engine…")
        unpack_lantern(asset, engine, system)


def play(game: Game, dest: Path) -> int:
    """Run a game through its runtime, wait for it to exit and return its exit code."""
    system = native_system()
    root = inside(dest, ".homearcade")
    env = host_environment()
    if game["runtime"] == "longshot":
        program = root / ("Longshot.exe" if system == "windows" else "Longshot")
        cmd = [
            str(program),
            "--profile",
            str(root / "profile"),
            "--builds-dir",
            str(root / "builds"),
        ]
        if game["args"]:
            cmd += ["--", *game["args"]]
        cwd = root
    else:
        engine = root / "lantern"
        source = inside(dest, game["game_input"]) if game["game_input"] else dest
        env.update(
            BB_USER_DIR=str(root / "user"),
            BB_DATA_DIR=str(root),
            BB_GAME_DIR=str(source),
            BB_PREBUILT="1",
        )
        if system == "windows":
            cwd = engine / "engine"
            cmd = [str(cwd / "out/bb-start.exe"), "--game-dir", str(source)]
        else:
            cwd = engine
            cmd = [str(engine / "lantern.sh"), str(source)]
        cmd += game["args"]
    return subprocess.run(cmd, cwd=cwd, env=env).returncode
