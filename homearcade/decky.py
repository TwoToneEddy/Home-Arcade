"""Commands for the Decky plugin, run through the bundled Linux client.

The plugin's backend sends one JSON request and reads one JSON result. Steam stays open in
Gaming Mode, so the plugin's frontend edits shortcuts itself through Steam's own interface.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import socket
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests
from filelock import FileLock

from . import appupdate, client, steam
from .common import discover_hosts, read_json, write_json
from .sync import anchors, measure, rule_for, sync_status, sync_summary, with_rule


def catalog(c: client.Client) -> dict[str, Any]:
    """List published and installed games, falling back to the cached list when offline.

    "removals" lists shortcuts that the plugin still has to delete from Steam.
    """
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
            "hasCover": bool(g.get("art", {}).get("cover") or g.get("art", {}).get("banner")),
            "installed": False,
            "path": str(c.install_path(g["id"])),
        }
        for g in games
    }
    statuses = []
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
        status = sync_status(path.parent, Path(local["path"]), g)
        statuses.append(status)
        item.update(
            installed=True,
            sync=status,
            path=str(c.install_path(g["id"], local)),
            customSaves=bool(g["saves"]),
            update=item["revision"] != g["revision"],
            pending=local.get("steam_pending", False)
            or local.get("shortcut_format") != steam.SHORTCUT_FORMAT,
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
    plugin_update = None
    if online:
        try:
            plugin_update = appupdate.offered(c.config["server"], "decky")
        except (requests.RequestException, ValueError, AttributeError, TypeError):
            pass
    return {
        "version": appupdate.current(),
        "pluginUpdate": plugin_update,
        "paired": bool(c.config["key"]),
        "server": c.config["server"],
        "online": online,
        "message": message,
        "games": sorted(result.values(), key=lambda g: g["name"].casefold()),
        "removals": removals,
        "sync": sync_summary(statuses, online),
    }


def public_pair(pending: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return the parts of a pairing request that are safe to show, leaving out its key."""
    if pending:
        return {k: pending[k] for k in ("id", "server")}
    return None


def pair_device(action: str, request: dict[str, Any], c: client.Client, pending_file: Path) -> Any:
    """Start, check or cancel a request to pair this device.

    The device creates its own key and sends only a hash. The key starts working once someone
    approves the request on the server.
    """
    with FileLock(str(pending_file) + ".lock"):
        pending = read_json(pending_file)
        if pending and pending["expires"] <= time.time():
            pending_file.unlink(missing_ok=True)
            pending = None
        if action == "pair_cancel":
            if pending:
                try:
                    requests.post(
                        pending["server"] + "/pair/" + pending["id"] + "/status",
                        params={"cancel": "1"},
                        headers={"Authorization": "Bearer " + pending["key"]},
                        timeout=3,
                        allow_redirects=False,
                    )
                except requests.RequestException:
                    pass  # An unreachable host will expire the outstanding request.
            pending_file.unlink(missing_ok=True)
            return True
        if action == "pair_request":
            url = request["server"].strip().rstrip("/")
            parsed = urlsplit(url)
            if (
                parsed.scheme not in ("http", "https")
                or not parsed.hostname
                or parsed.username
                or parsed.query
                or parsed.fragment
                or parsed.path
            ):
                raise ValueError("Enter the server's LAN URL.")
            if pending and pending["server"] == url:
                return public_pair(pending)
            key = "deck_" + secrets.token_hex(32)
            response = requests.post(
                url + "/pair/request",
                json={
                    "device": socket.gethostname()[:80] or "Steam Deck",
                    "proof": hashlib.sha256(key.encode()).hexdigest(),
                },
                timeout=5,
                allow_redirects=False,
            )
            if response.status_code in (404, 403, 405):
                raise ValueError(
                    "Update the Home Arcade server to v0.1.6 or later to approve devices."
                )
            response.raise_for_status()
            data = response.json()
            pending = {
                "server": url,
                "key": key,
                "id": data["id"],
                "expires": time.time() + data["expires_in"],
            }
            write_json(pending_file, pending)
            return public_pair(pending)
        if not pending or pending["id"] != request["id"]:
            return "expired"
        response = requests.post(
            pending["server"] + "/pair/" + pending["id"] + "/status",
            headers={"Authorization": "Bearer " + pending["key"]},
            timeout=5,
            allow_redirects=False,
        )
        response.raise_for_status()
        status = response.json()["status"]
        if status == "approved":
            c.config.update(server=pending["server"], key=pending["key"])
            write_json(client.HOME / "settings.json", c.config)
        if status in {"approved", "expired", "denied"}:
            pending_file.unlink(missing_ok=True)
        return status


def download_plugin(c: client.Client) -> str:
    """Save the server's plugin ZIP to Downloads, so Decky can install the update."""
    if not c.config["key"]:
        raise ValueError("Pair with a Home Arcade server first.")
    target = Path.home() / "Downloads" / "HomeArcade-Decky.zip"
    target.parent.mkdir(parents=True, exist_ok=True)
    url = c.config["server"].rstrip("/") + "/clients/decky/download"
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        temp = Path(directory) / target.name
        with requests.get(url, stream=True, timeout=(5, 30)) as response:
            if response.status_code == 404:
                raise ValueError("The paired server has no Decky plugin ZIP installed.")
            response.raise_for_status()
            with temp.open("wb") as output:
                for chunk in response.iter_content(256 * 1024):
                    output.write(chunk)
        with zipfile.ZipFile(temp) as archive:
            for name in ("plugin.json", "dist/index.js", "bin/HomeArcade.AppImage"):
                archive.getinfo("Home Arcade/" + name)
            if archive.testzip():
                raise ValueError("The plugin ZIP was damaged during download. Try again.")
        temp.replace(target)
    return str(target)


def dispatch(request: dict[str, Any]) -> Any:
    """Run one request from the plugin and return its JSON-compatible result."""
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
    if action == "download_plugin":
        return download_plugin(c)
    if action == "discover_hosts":
        return discover_hosts()
    pending_file = client.HOME / f"deck-pair-{account}.json"
    if action == "catalog":
        result = catalog(c)
        pending = read_json(pending_file)
        result["pendingPair"] = (
            public_pair(pending)
            if pending and pending["expires"] > time.time()
            else None
        )
        return result
    if action in {"pair_request", "pair_status", "pair_cancel"}:
        pending_file.parent.mkdir(parents=True, exist_ok=True)
        return pair_device(action, request, c, pending_file)
    gid = request["gid"]
    state = c.state(gid)
    # The backend reads these prefixed lines from our output to show progress.
    if action in ("install", "update"):
        c.install(
            gid,
            live_steam=True,
            progress=lambda value: print(f"HOMEARCADE_PERCENT {value}", flush=True),
            report=lambda msg: print("HOMEARCADE_PROGRESS " + msg, flush=True),
        )
        return True
    if action == "uninstall":
        c.uninstall(gid, live_steam=True)
        return True
    if action == "sync":
        c.sync(gid)
        return True
    if action in {"save_start", "save_folder", "set_save_folder"}:
        local = read_json(state / "installed.json")
        if not local:
            raise ValueError("Install the game first.")
        dest = Path(local["path"])
        if action == "save_start":
            # Until the game has run, its Windows folders don't exist.
            folder = anchors(state, dest)["LOCALAPPDATA"]
            return str(folder if folder.is_dir() else dest)
        path = request["path"]
        if path is None:
            c.set_saves(gid, [])
            return True
        folder = Path(path)
        rule = rule_for(folder, state, dest)
        if action == "save_folder":
            count, size = measure(folder)
            return {"count": count, "size": size}
        # Keep the places already in use, as a game can save in more than one.
        c.set_saves(gid, with_rule(local["game"], state, dest, rule))
        return True
    with FileLock(state / "operation.lock", timeout=0):
        c.recover(state)
        record = state / "installed.json"
        local = read_json(record)
        # The plugin has deleted the shortcut from Steam, so clear up what is left.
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
            spec = steam.shortcut_fields(local["game"], Path(local["path"]))
            return {
                "name": local["game"]["name"],
                **spec,
                "windows": local["game"].get("runtime", "windows") == "windows",
                "appid": local.get("steam_id") or steam.managed_appid(c.config, gid),
            }
        # The plugin has created the shortcut, and is telling us the ID that Steam chose.
        if action == "attach":
            appid = request["appid"]
            if type(appid) is not int or not 0x80000000 <= appid <= 0xFFFFFFFF:
                raise ValueError("Steam returned an invalid shortcut ID.")
            grid = steam.profile(c.config) / "grid"
            # Remember the assigned ID even if artwork generation needs a retry.
            local.update(steam_id=appid, steam_pending=True)
            write_json(record, local)
            steam.write_grid(grid, appid, local["game"], Path(local["path"]))
            return {
                "icon": str(grid / f"{appid}_icon.png"),
                "position": (grid / f"{appid}.json").read_text(encoding="utf-8"),
            }
        if action == "grid_image":
            suffix = {
                "cover": "p",
                "banner": "_hero",
                "logo": "_logo",
                "header": "",
                "icon": "_icon",
            }[request["slot"]]
            appid = local["steam_id"]
            path = steam.profile(c.config) / "grid" / f"{appid}{suffix}.png"
            return base64.b64encode(path.read_bytes()).decode("ascii")
        # The shortcut and its artwork are in place, so the installation is complete.
        if action == "ready":
            if local.get("steam_id") != request["appid"]:
                raise ValueError("Steam shortcut changed. Refresh and retry.")
            local["steam_pending"] = False
            local["shortcut_format"] = steam.SHORTCUT_FORMAT
            write_json(record, local)
            (state / "steam-removal.json").unlink(missing_ok=True)
            return True
    raise ValueError("Unknown Decky operation.")
