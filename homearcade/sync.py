"""Back up and restore save games.

Each save location is a rule such as "DOCUMENTS/My Games/Orbit". The first part is an
anchor that each device maps to a real folder, so one rule works on Windows and Proton.

The server keeps numbered snapshots of each game's saves, and its current one is the "head".
A client remembers the revision it last synced with (the "base"). If the head has moved on
since then, another device has saved, and the client's upload becomes a conflict copy.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .models import Game, SaveDirectories
from .runtimes import SAVE_RULES
from .common import atomic, inside, read_json, relative, write_json


def locations(game: Game, install: Path | None = None) -> list[str]:
    """Return the save rules for a game.

    Rules entered in the editor replace automatic detection completely.
    """
    if game["saves"]:
        return game["saves"]
    if game.get("runtime") in SAVE_RULES:
        return [SAVE_RULES[game["runtime"]]]
    title = game["name"]
    rules = ["GAME/Saves", "GAME/SaveGames"]
    try:
        relative(title)
        if "/" not in title:
            rules.extend(
                prefix + title
                for prefix in ("DOCUMENTS/My Games/", "SAVEDGAMES/", "LOCALAPPDATA/")
            )
            rules[-1] += "/Saved/SaveGames"
    except ValueError:
        pass
    # Some games keep saves in a Public Documents folder named after their Steam app ID.
    # Use the published ID, or look for the marker file that some games ship with.
    appid = str(game.get("steam_appid", ""))
    if not appid and install and game.get("exe"):
        for folder in (inside(install, game["exe"]).parent, install):
            marker = folder / "steam_appid.txt"
            if marker.is_file() and not marker.is_symlink():
                with marker.open("rb") as f:
                    value = f.read(32)
                if len(value) < 32 and re.fullmatch(rb"[1-9][0-9]{0,9}", value.strip()):
                    appid = value.strip().decode("ascii")
                    break
    if re.fullmatch(r"[1-9][0-9]{0,9}", appid):
        rules.append(f"PUBLICDOCUMENTS/Steam/RUNE/{appid}/remote")
    return rules


def proton_path(root: Path, sub: str) -> Path:
    """Resolve sub below root, matching existing names without regard to case."""
    # Wine opens Windows paths case-insensitively on a case-sensitive host.
    for part in relative(sub).split("/"):
        path = root / part
        if not path.exists() and root.is_dir():
            path = next((p for p in root.iterdir() if p.name.casefold() == part.casefold()), path)
        root = path
    return root


def anchors(state: Path, install: Path) -> dict[str, Path]:
    """Map each anchor name to its real folder on this device.

    On Linux these are folders inside the game's own Proton prefix.
    """
    user = (
        Path.home()
        if os.name == "nt"
        else state / "compatdata/pfx/drive_c/users/steamuser"
    )
    if os.name == "nt":
        public_docs = Path(os.environ.get("PUBLIC", user.parent / "Public")) / "Documents"
    else:
        public_docs = proton_path(user.parent, "Public/Documents")
    roots = {
        "PUBLICDOCUMENTS": public_docs,
        "GAME": install,
        "DOCUMENTS": user / "Documents",
        "SAVEDGAMES": user / "Saved Games",
        "APPDATA": Path(os.getenv("APPDATA", user / "AppData/Roaming"))
        if os.name == "nt"
        else user / "AppData/Roaming",
        "LOCALAPPDATA": Path(os.getenv("LOCALAPPDATA", user / "AppData/Local"))
        if os.name == "nt"
        else user / "AppData/Local",
    }

    if os.name == "nt":
        # Windows lets people move these folders, so prefer the registry to the defaults.
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as folders:
                value, _ = winreg.QueryValueEx(folders, "Common Documents")
                roots["PUBLICDOCUMENTS"] = Path(os.path.expandvars(value))
        except FileNotFoundError:
            pass
        shell_folders = (
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
        )
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, shell_folders) as folders:
                for anchor, key in [
                    ("DOCUMENTS", "Personal"),
                    ("SAVEDGAMES", "{4C5C32FF-BB9D-43B0-BF7D-1CF5F1BDDE0D}"),
                ]:
                    try:
                        value, _ = winreg.QueryValueEx(folders, key)
                        roots[anchor] = Path(os.path.expandvars(value))
                    except FileNotFoundError:
                        pass
        except FileNotFoundError:
            pass
    return roots


def directories(game: Game, state: Path, install: Path) -> SaveDirectories:
    """Map each of the game's save rules to its real directory, which may not exist yet."""
    roots = anchors(state, install)
    result = {}
    for rule in locations(game, install):
        anchor, sub = rule.split("/", 1)
        # Proton may link Documents to the host's Documents directory.
        root = roots[anchor].resolve()
        if anchor == "PUBLICDOCUMENTS" and os.name != "nt":
            sub = proton_path(root, sub).relative_to(root).as_posix()
        # inside() stops a rule or a link from pointing outside its anchor.
        result[rule] = inside(root, sub)
    return result


def capture(dirs: SaveDirectories, target: Path) -> dict[str, str]:
    """Zip every save file into target and return the checksum of each entry."""
    entries = {}
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for rule, root in dirs.items():
            for path in sorted(root.rglob("*")):
                if path.is_file() and not path.is_symlink():
                    rel = path.relative_to(root).as_posix()
                    inside(root, rel)
                    key = rule + "/" + rel
                    data = path.read_bytes()

                    entries[key] = hashlib.sha256(data).hexdigest()
                    z.writestr(key, data)
    return entries


def apply_snapshot(path: Path, dirs: SaveDirectories, old: dict[str, str]) -> None:
    """Make the local saves match a snapshot.

    old lists the files from the last sync. Those missing from the snapshot were deleted on
    another device, so they are deleted here. Any other extra local files are left alone.
    """
    with zipfile.ZipFile(path) as z:
        keys = set(z.namelist())
        for rule, root in dirs.items():
            prefix = rule + "/"
            for key in sorted(keys):
                if key.startswith(prefix):
                    atomic(inside(root, key[len(prefix) :]), z.read(key))
            for key in old.keys() - keys:
                if key.startswith(prefix):
                    inside(root, key[len(prefix) :]).unlink(missing_ok=True)


def synchronize(api: Callable[..., Any], state: Path, install: Path, game: Game) -> None:
    """Upload local save changes, then fetch the server's current snapshot if it is newer.

    Uploading first means local progress always reaches the server before a download can
    overwrite it. If the network fails, the upload stays queued on disk for the next attempt.
    """
    dirs = directories(game, state, install)
    # sync.json holds the base revision and the checksums of the files last synced.
    journal = state / "sync.json"
    sync = read_json(journal, {"base": 0, "files": {}})
    current = state / "current.zip"
    files = capture(dirs, current)
    if files != sync["files"]:
        # Persist before networking. Multiple offline sessions retain individual copies.
        queue = state / "pending"
        queue.mkdir(exist_ok=True)

        current.replace(queue / f"{time.time_ns()}.zip")
        sync["files"] = files
        write_json(journal, sync)
    current.unlink(missing_ok=True)
    prefix = f"/api/{game['id']}"
    # Names are timestamps, so this uploads the oldest queued snapshot first.
    for item in sorted((state / "pending").glob("*.zip")):
        with item.open("rb") as body:
            uploaded = api(
                "POST", prefix + "/snapshot", params={"parent": sync["base"]}, data=body
            ).json()
        if not uploaded["conflict"]:
            sync["base"] = uploaded["id"]
        else:
            print(
                f"Conflicting local save retained on server as revision {uploaded['id']}",
                flush=True,
            )
        write_json(journal, sync)
        # Remove the upload only after its result is saved. If this is interrupted, the
        # server recognizes the repeated upload and returns the original result.
        item.unlink()
    head = api("GET", prefix + "/head").json()
    if head and head != sync["base"]:
        remote = state / "remote.zip"
        with (
            api("GET", prefix + f"/snapshot/{head}", stream=True) as response,
            remote.open("wb") as out,
        ):
            for chunk in response.iter_content(1024**2):
                out.write(chunk)
        apply_snapshot(remote, dirs, sync["files"])
        sync["files"] = capture(dirs, current)
        current.unlink()
        sync["base"] = head
        write_json(journal, sync)
        remote.unlink()
