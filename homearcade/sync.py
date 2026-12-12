"""Back up and restore save games.

Each save location is a rule such as "DOCUMENTS/My Games/Orbit". The first part is an
anchor that each device maps to a real folder, so one rule works on Windows and Proton.

The server keeps numbered snapshots of each game's saves, and its current one is the "head".
A client remembers the revision it last synced with (the "base"). If the head has moved on
since then, another device has saved, and the client's upload becomes a conflict copy.

Each game's sync.json on the client holds:
  base      revision last synced with
  files     checksum of each save file at that point
  rules     save rules in use at that point
  stamp     fingerprint of the save files' sizes and times, to notice later changes cheaply
  time      when the last successful sync finished
  error     why the latest sync failed, until one succeeds
  conflict  set when this device's save was kept as a conflict copy, until a newer save syncs
  launched  when the game was last started through Home Arcade
"""

from __future__ import annotations

import hashlib
import os
import re
import time
import zipfile
from collections.abc import Callable, Collection
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import requests

from .models import Game, SaveDirectories, SyncStatus
from .runtimes import SAVE_RULES
from .common import atomic, inside, read_json, relative, write_json


# The anchors a save rule can start with, from which each device finds the real folder.
ANCHORS = (
    "GAME",
    "DOCUMENTS",
    "PUBLICDOCUMENTS",
    "SAVEDGAMES",
    "LOCALAPPDATA",
    "LOCALLOW",
    "APPDATA",
    "PROGRAMDATA",
)
# The server's limit for one snapshot.
MAX_UNPACKED = 2 * 1024**3
# Files that suit only the device they were made on, so they are never synced: graphics and
# control settings (a PC and a Steam Deck need different ones), and Syncthing's own files.
DEVICE_ONLY = re.compile(r"settings|gfx|graphics|input|keybind|rebind", re.IGNORECASE)
SYNCTHING = {".stfolder", ".stversions", ".stignore"}


def device_only(key: str) -> bool:
    """Whether a save file, given by its path below a save rule, stays on its own device."""
    parts = key.split("/")
    name = parts[-1]
    return bool(
        SYNCTHING.intersection(p.casefold() for p in parts)
        or ".sync-conflict-" in name
        or DEVICE_ONLY.search(name.split(".")[0])
    )


def save_files(root: Path) -> list[tuple[str, Path]]:
    """Return each save file in a folder that should be synced, with its path below root."""
    return [
        (rel, path)
        for path in sorted(root.rglob("*"))
        if path.is_file()
        and not path.is_symlink()
        and not device_only(rel := path.relative_to(root).as_posix())
    ]


def check_rule(rule: Any) -> str:
    """Return a save rule unchanged if it is valid, otherwise raise ValueError."""
    anchor, _, sub = rule.partition("/") if isinstance(rule, str) else ("", "", "")
    if anchor not in ANCHORS:
        raise ValueError("Unknown save location")
    relative(sub)
    return rule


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
    # Unreal Engine games save under their project name, which is often also the exe's name.
    # For example, "Cronos: The New Dawn" starts Cronos.exe and saves in LOCALAPPDATA/Cronos.
    project = Path(game.get("exe") or "").stem
    project = re.sub(r"-Win(?:64|GDK)(?:-Shipping)?$", "", project, flags=re.IGNORECASE)
    if project and project.casefold() != title.casefold():
        rules.append(f"LOCALAPPDATA/{project}/Saved/SaveGames")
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
        "LOCALLOW": user / "AppData/LocalLow",
        "PROGRAMDATA": Path(os.getenv("PROGRAMDATA", "C:/ProgramData"))
        if os.name == "nt"
        else user.parent.parent / "ProgramData",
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
        if anchor != "GAME" and os.name != "nt":
            sub = proton_path(root, sub).relative_to(root).as_posix()
        # inside() stops a rule or a link from pointing outside its anchor.
        result[rule] = inside(root, sub)
    return result


def rule_for(folder: Path, state: Path, install: Path) -> str:
    """Turn a folder on this device into a save rule that works on every device.

    Raises ValueError if the folder is outside the places that every device has.
    """
    folder = folder.resolve()
    matches = []
    for anchor, root in anchors(state, install).items():
        root = root.resolve()
        if folder == root:
            raise ValueError(
                "That folder is shared by many programs. Choose the game's own folder inside it."
            )
        if folder.is_relative_to(root):
            matches.append((len(root.parts), anchor, folder.relative_to(root).as_posix()))
    if not matches:
        raise ValueError(
            "Other devices can't find that folder. Choose one inside the game's folder, Documents, "
            "Saved Games, AppData, Public Documents or ProgramData."
        )
    # The game may itself be installed inside Documents, so prefer the closest anchor.
    _, anchor, sub = max(matches)
    return check_rule(f"{anchor}/{sub}")


def with_rule(game: Game, state: Path, install: Path, rule: str) -> list[str]:
    """Return a game's current save rules with one more added.

    Entered rules replace automatic detection, so this keeps the detected folders in use.
    """
    rules = game["saves"] or [
        found for found, root in directories(game, state, install).items() if measure(root)[0]
    ]
    return rules if rule in rules else [*rules, rule]


def measure(root: Path) -> tuple[int, int]:
    """Return the number of save files in a folder and their total size."""
    sizes = [path.stat().st_size for _, path in save_files(root)]
    return len(sizes), sum(sizes)


def fingerprint(dirs: SaveDirectories) -> str:
    """Summarize the names, sizes and times of the save files without reading their content."""
    h = hashlib.sha256()
    for rule, root in dirs.items():
        for rel, path in save_files(root):
            info = path.stat()
            name = f"{rule}/{rel}"
            h.update(f"{name}\0{info.st_size}\0{info.st_mtime_ns}\0".encode(errors="replace"))
    return h.hexdigest()


def capture(dirs: SaveDirectories, target: Path) -> dict[str, str]:
    """Zip every save file into target and return the checksum of each entry."""
    entries = {}
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for rule, root in dirs.items():
            for rel, path in save_files(root):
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

    A snapshot with nothing at all for a save rule probably came from a device that does not
    know about that rule, so it deletes nothing there.

    Settings and other device-only files are never written or deleted, even when a snapshot
    from an older version holds them.
    """
    with zipfile.ZipFile(path) as z:
        keys = {key for key in z.namelist() if not device_only(key)}
        for rule, root in dirs.items():
            prefix = rule + "/"
            for key in sorted(keys):
                if key.startswith(prefix):
                    atomic(inside(root, key[len(prefix) :]), z.read(key))
            if not any(key.startswith(prefix) for key in keys):
                continue
            for key in old.keys() - keys:
                if key.startswith(prefix) and not device_only(key[len(prefix) :]):
                    inside(root, key[len(prefix) :]).unlink(missing_ok=True)


def synchronize(api: Callable[..., Any], state: Path, install: Path, game: Game) -> None:
    """Upload local save changes, then fetch the server's current snapshot if it is newer.

    Uploading first means local progress always reaches the server before a download can
    overwrite it. If the network fails, the upload stays queued on disk for the next attempt.

    The outcome is recorded for sync_status(), and any exception is passed on to the caller.
    """
    try:
        exchange(api, state, install, game)
    except Exception as error:
        waiting = isinstance(
            error,
            (
                requests.ConnectionError,
                requests.Timeout,
                requests.exceptions.ChunkedEncodingError,
                TimeoutError,  # No server answered discovery.
            ),
        )
        # Recording the failure must not hide the failure itself.
        with suppress(OSError, ValueError):
            sync = read_json(state / "sync.json", {"base": 0, "files": {}})
            sync["error"] = {"waiting": waiting, "message": str(error) or type(error).__name__}
            write_json(state / "sync.json", sync)
        raise


def exchange(api: Callable[..., Any], state: Path, install: Path, game: Game) -> None:
    """Do the work of synchronize()."""
    dirs = directories(game, state, install)
    # sync.json holds the base revision and the checksums of the files last synced.
    journal = state / "sync.json"
    sync = read_json(journal, {"base": 0, "files": {}})
    current = state / "current.zip"
    # Taken before reading, so a save written during the sync still shows up as a change.
    stamp = fingerprint(dirs)
    files = capture(dirs, current)
    rules = list(dirs)
    # Files under a rule that is no longer used have not been deleted, only left out.
    known = {
        key: value
        for key, value in sync["files"].items()
        if any(key.startswith(rule + "/") for rule in rules)
        and not device_only(key)
    }
    if files == known:
        sync["files"] = files
    else:
        # Persist before networking. Multiple offline sessions retain individual copies.
        queue = state / "pending"
        queue.mkdir(exist_ok=True)

        current.replace(queue / f"{time.time_ns()}.zip")
        sync["files"] = files
        write_json(journal, sync)
    current.unlink(missing_ok=True)
    prefix = f"/api/{game['id']}"
    if sync["base"] and sync.get("rules") != rules:
        # The save rules have changed. The base revision may hold saves for the new ones, which
        # this device skipped when it fetched it. If so, start again as a new device would:
        # different local saves become a conflict copy and the server's saves are fetched.
        with TemporaryDirectory(dir=state) as temp:
            seen = Path(temp) / "base.zip"
            fetch(api, f"{prefix}/snapshot/{sync['base']}", seen)
            if any(
                key not in known and any(key.startswith(rule + "/") for rule in rules)
                for key in contents(seen)
            ):
                sync["base"] = 0
    sync["rules"] = rules
    write_json(journal, sync)
    # Names are timestamps, so this uploads the oldest queued snapshot first.
    for item in sorted((state / "pending").glob("*.zip")):
        with item.open("rb") as body:
            uploaded = api(
                "POST", prefix + "/snapshot", params={"parent": sync["base"]}, data=body
            ).json()
        if not uploaded["conflict"]:
            sync["base"] = uploaded["id"]
            sync.pop("conflict", None)
        else:
            sync["conflict"] = {"revision": uploaded["id"]}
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
        fetch(api, f"{prefix}/snapshot/{head}", remote)
        conflict = sync.pop("conflict", None)
        # A conflict without a head is new. After a reinstall, the "conflicting" upload is often
        # the same save that the server already has, which needs no attention.
        if conflict and "head" not in conflict and contents(remote) != sync["files"]:
            sync["conflict"] = {**conflict, "head": head}
        apply_snapshot(remote, dirs, sync["files"])
        stamp = fingerprint(dirs)
        sync["files"] = capture(dirs, current)
        current.unlink()
        sync["base"] = head
        write_json(journal, sync)
        remote.unlink()
    sync.pop("error", None)
    sync.update(stamp=stamp, time=time.time())
    write_json(journal, sync)


def fetch(api: Callable[..., Any], url: str, target: Path) -> None:
    """Download a snapshot to a file."""
    with api("GET", url, stream=True) as response, target.open("wb") as out:
        for chunk in response.iter_content(1024**2):
            out.write(chunk)


def contents(path: Path) -> dict[str, str]:
    """Return the checksum of each file in a snapshot, in the same form as capture()."""
    with zipfile.ZipFile(path) as z:
        return {
            name: hashlib.sha256(z.read(name)).hexdigest()
            for name in z.namelist()
            if not device_only(name)
        }


def record_launch(state: Path) -> None:
    """Note that the game was started through Home Arcade. Never stops it from starting."""
    with suppress(OSError, ValueError):
        sync = read_json(state / "sync.json", {"base": 0, "files": {}})
        sync["launched"] = time.time()
        write_json(state / "sync.json", sync)


def ago(then: float) -> str:
    """Describe how long ago a time was, such as "5 min ago"."""
    minutes = max(0, int(time.time() - then)) // 60
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 24 * 60:
        return f"{minutes // 60} hr ago"
    days = minutes // (24 * 60)
    return "1 day ago" if days == 1 else f"{days} days ago"


def sync_status(state: Path, install: Path, game: Game) -> SyncStatus:
    """Describe whether a game's saves are backed up, using only files on this device.

    Green means that the last sync worked, found saves, and nothing has changed since.
    """
    try:
        sync = read_json(state / "sync.json", {})
        dirs = directories(game, state, install)
        queued = any((state / "pending").glob("*.zip"))
    except (OSError, ValueError) as error:
        return {"level": "red", "text": f"Sync failed · {error}"}
    failure = sync.get("error")
    if failure and not failure["waiting"]:
        return {"level": "red", "text": f"Sync failed · {failure['message']}"}
    if queued:
        return {"level": "amber", "text": "Waiting to upload to the server"}
    if failure:
        return {"level": "amber", "text": "Waiting for the server"}
    if "conflict" in sync:
        return {
            "level": "amber",
            "text": "Conflict · another device saved first. This device's copy is in Save history on the server",
        }
    if "time" not in sync:
        return {"level": "amber", "text": "Not synced yet"}
    try:
        changed = fingerprint(dirs) != sync["stamp"]
    except OSError:
        # The game is probably replacing its save files right now.
        changed = True
    # Shows whether the Steam shortcut really goes through Home Arcade on this device.
    launched = (
        f"last launched through Home Arcade {ago(sync['launched'])}"
        if "launched" in sync
        else "no launch through Home Arcade recorded"
    )
    if changed:
        return {"level": "amber", "text": f"Changed since the last sync · {launched}"}
    if not sync["files"]:
        return {"level": "amber", "text": f"No saves found · {launched}"}
    return {"level": "green", "text": f"Synced {ago(sync['time'])} · {launched}"}


def sync_summary(statuses: Collection[SyncStatus], online: bool) -> SyncStatus:
    """Combine the status of every installed game into one overall indicator."""
    for level, text in (("red", "Save sync failed"), ("amber", "Saves not synced")):
        count = sum(status["level"] == level for status in statuses)
        if count:
            return {"level": level, "text": f"{text} · {count} game{'s' if count > 1 else ''}"}
    if not online:
        return {"level": "amber", "text": "Server offline"}
    if not statuses:
        return {"level": "off", "text": "No saves to sync"}
    return {"level": "green", "text": "Saves synced"}
