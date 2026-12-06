"""JSON commands used by the Decky backend through the bundled Linux client."""

from pathlib import Path
from urllib.parse import urlsplit

import requests
from filelock import FileLock

from . import client, steam
from .common import discover, read_json, write_json


def catalog(c):
    cache = client.HOME / "catalog.json"
    online = False
    message = ""
    if c.config["key"]:
        try:
            games = c.api("GET", "/api/games").json()
            write_json(cache, games)
            online = True
        except (requests.RequestException, OSError) as error:
            message = str(error)
            games = read_json(cache, [])
    else:
        games = []
    result = {
        g["id"]: {
            "id": g["id"],
            "name": g["name"],
            "version": g["version"],
            "revision": g["revision"],
            "installed": False,
        }
        for g in games
    }
    for path in (client.HOME / "games").glob("*/installed.json"):
        local = read_json(path)
        g = local["game"]
        item = result.setdefault(
            g["id"],
            {
                "id": g["id"],
                "name": g["name"],
                "version": g["version"],
                "revision": g["revision"],
            },
        )
        item.update(
            installed=True,
            update=item["revision"] != g["revision"],
            pending=local.get("steam_pending", False),
            appid=local.get("steam_id") or steam.managed_appid(c.config, g["id"]),
        )
    removals = []
    for path in (client.HOME / "games").glob("*/steam-removal.json"):
        entry = read_json(path)
        if (
            not (path.parent / "installed.json").exists()
            and entry["account"] == c.config["account"]
        ):
            removals.append(dict(id=path.parent.name, **entry))
    return {
        "paired": bool(c.config["key"]),
        "server": c.config["server"],
        "online": online,
        "message": message,
        "games": sorted(result.values(), key=lambda g: g["name"].casefold()),
        "removals": removals,
    }


def dispatch(request):
    action = request["action"]
    c = client.Client()
    account = request["account"]
    if (
        not isinstance(account, str)
        or not account.isascii()
        or not account.isdigit()
        or not 0 < int(account) < 2**32
    ):
        raise ValueError("Sign in to Steam before opening Home Arcade.")
    if c.config["account"] and c.config["account"] != account:
        raise ValueError(
            "Switch to the Steam account selected in Home Arcade settings."
        )
    c.config["account"] = account
    if action == "discover":
        return discover()
    if action == "pair":
        url = request["server"].strip().rstrip("/")
        parsed = urlsplit(url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Enter the server's LAN URL.")
        c.config.update(server=url, key=request["key"].strip())
        c.api("GET", "/api/games")
        write_json(client.HOME / "settings.json", c.config)
        return True
    if action == "catalog":
        return catalog(c)
    gid = request["gid"]
    state = c.state(gid)
    if action in ("install", "update"):
        c.install(
            gid,
            live_steam=True,
            report=lambda msg: print("HOMEARCADE_PROGRESS " + msg, flush=True),
        )
        return True
    if action == "uninstall":
        c.uninstall(gid, live_steam=True)
        return True
    with FileLock(state / "operation.lock", timeout=0):
        c.recover(state)
        record = state / "installed.json"
        local = read_json(record)
        if action == "removed":
            pending = read_json(state / "steam-removal.json")
            if pending and not local and pending["account"] == account:
                if pending["appid"]:
                    steam.remove_grid(
                        steam.profile(c.config) / "grid", pending["appid"]
                    )
                (state / "steam-removal.json").unlink()
            return True
        if not local:
            raise ValueError("Install the game first.")
        if action == "shortcut":
            exe, *options = steam.launcher_command("play", gid)
            return {
                "name": local["game"]["name"],
                "exe": exe,
                "options": " ".join(options),
                "directory": local["path"],
                "appid": local.get("steam_id") or steam.managed_appid(c.config, gid),
            }
        if action == "attach":
            appid = request["appid"]
            if type(appid) is not int or not 0x80000000 <= appid <= 0xFFFFFFFF:
                raise ValueError("Steam returned an invalid shortcut ID.")
            grid = steam.profile(c.config) / "grid"
            # Remember the assigned ID even if artwork generation needs a retry.
            local.update(steam_id=appid, steam_pending=True)
            write_json(record, local)
            steam.write_grid(grid, appid, local["game"], Path(local["path"]))
            return str(grid / f"{appid}_icon.png")
        if action == "ready":
            if local.get("steam_id") != request["appid"]:
                raise ValueError("Steam shortcut changed. Refresh and retry.")
            local["steam_pending"] = False
            write_json(record, local)
            (state / "steam-removal.json").unlink(missing_ok=True)
            return True
    raise ValueError("Unknown Decky operation.")
