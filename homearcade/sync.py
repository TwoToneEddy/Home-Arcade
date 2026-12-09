import hashlib
import os
import re
import time
import zipfile
from pathlib import Path

from .runtimes import SAVE_RULES
from .common import atomic, inside, read_json, relative, write_json


def locations(game, install=None):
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


def proton_path(root, sub):
    # Wine opens Windows paths case-insensitively on a case-sensitive host.
    for part in relative(sub).split("/"):
        path = root / part
        if not path.exists() and root.is_dir():
            path = next((p for p in root.iterdir() if p.name.casefold() == part.casefold()), path)
        root = path
    return root


def anchors(state, install):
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


def directories(game, state, install):
    roots = anchors(state, install)
    result = {}
    for rule in locations(game, install):
        anchor, sub = rule.split("/", 1)
        # Proton may link Documents to the host's Documents directory.
        root = roots[anchor].resolve()
        if anchor == "PUBLICDOCUMENTS" and os.name != "nt":
            sub = proton_path(root, sub).relative_to(root).as_posix()
        result[rule] = inside(root, sub)
    return result


def capture(dirs, target):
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


def apply_snapshot(path, dirs, old):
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


def synchronize(api, state, install, game):
    dirs = directories(game, state, install)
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
