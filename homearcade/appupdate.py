"""Update the desktop app and Decky plugin from the paired server.

The server's image includes the clients built with it, so the server's version is the version
of the clients it offers. /clients/version.json gives that version and a checksum for each.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
from importlib.metadata import distributions
from pathlib import Path
from typing import Any

import requests


def current() -> str:
    """Return this app's version, such as "0.1.27", or "" if it is unknown."""
    # Installers before v0.1.29 copied over the old files without removing them, so a Windows
    # install can hold an old package record beside the current one. The newest is the real one.
    found = [number(d.version) for d in distributions(name="homearcade")]
    best = max(filter(None, found), default=None)
    return ".".join(map(str, best)) if best else ""


def number(text: Any) -> tuple[int, ...] | None:
    """Turn "0.1.27" into (0, 1, 27), or return None for anything else."""
    if isinstance(text, str) and re.fullmatch(r"\d{1,6}\.\d{1,6}\.\d{1,6}", text):
        return tuple(map(int, text.split(".")))
    return None


def platform() -> str:
    """The name the server gives this device's installer."""
    return "windows" if os.name == "nt" else "bazzite"


def offered(server: str, kind: str) -> dict[str, str] | None:
    """Return {"version", "sha256"} if the server offers a newer client of this kind.

    kind is "windows", "bazzite" or "decky". Returns None if there is nothing newer, or if
    this app's version is unknown, as with a copy run from source.
    """
    info = requests.get(server.rstrip("/") + "/clients/version.json", timeout=(3, 10)).json()
    mine, theirs = number(current()), number(info.get("version"))
    digest = info.get("sha256", {}).get(kind)
    if mine and theirs and theirs > mine and isinstance(digest, str):
        return {"version": info["version"], "sha256": digest}
    return None


def download(server: str, kind: str, digest: str, target: Path) -> None:
    """Download an installer to target, checking it against the published checksum."""
    h = hashlib.sha256()
    url = f"{server.rstrip('/')}/clients/{kind}/download"
    with requests.get(url, stream=True, timeout=(5, 30)) as response:
        response.raise_for_status()
        with target.open("wb") as out:
            for chunk in response.iter_content(1024**2):
                h.update(chunk)
                out.write(chunk)
    if h.hexdigest() != digest:
        target.unlink()
        raise ValueError("The update was damaged during download. Try again.")


def start_update(server: str, update: dict[str, str]) -> None:
    """Download the newer desktop app and start its installer. The caller must then quit.

    On Windows the installer waits a few seconds first, so this app has closed and its files
    can be replaced. On Linux, the new AppImage copies itself over the installed one.
    """
    folder = Path(tempfile.mkdtemp(prefix="homearcade-update-"))
    if os.name == "nt":
        setup = folder / "HomeArcade-Setup.exe"
        download(server, "windows", update["sha256"], setup)
        # ping is the usual way to wait in cmd without a console to read from.
        subprocess.Popen(
            f'cmd /c ping -n 4 127.0.0.1 >nul & start "" "{setup}"',
            creationflags=subprocess.CREATE_NO_WINDOW,
            close_fds=True,
        )
    else:
        app = folder / "HomeArcade.AppImage"
        download(server, "bazzite", update["sha256"], app)
        app.chmod(0o755)
        from .runtimes import host_environment

        env = host_environment()
        for name in ("APPIMAGE", "APPDIR", "ARGV0", "OWD"):
            env.pop(name, None)
        subprocess.Popen(
            ["sh", "-c", 'sleep 2; exec "$0"', str(app)],
            env=env,
            start_new_session=True,
            close_fds=True,
        )
