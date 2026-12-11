"""Steam integration: library shortcuts, artwork and launching games, through Proton on Linux."""

from __future__ import annotations

import io
import os
import shlex
import subprocess
import sys
import zlib
from pathlib import Path
from typing import Any

import psutil
import vdf
from filelock import FileLock
from PIL import Image, ImageDraw, ImageFont, ImageOps

from .common import atomic, inside, write_json
from .models import Config, Game
from .runtimes import host_environment

# Artwork slot -> Steam's filename suffix and the largest size to store.
SLOTS = {
    "cover": ("p", (600, 900)),
    "banner": ("_hero", (1920, 620)),
    "logo": ("_logo", (640, 240)),
    "icon": ("_icon", (256, 256)),
}


# Recorded with each install, so that shortcuts made by an earlier version can be replaced.
# Format 3 makes Windows shortcuts start Home Arcade rather than the game.
SHORTCUT_FORMAT = 3 if os.name == "nt" else 2


def steam_root() -> Path:
    """Return the Steam folder for this user."""
    if os.name == "nt":
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            return Path(winreg.QueryValueEx(k, "SteamPath")[0])
    return Path.home() / ".steam/steam"


def profile(config: Config) -> Path:
    """Return the config folder of the Steam account to manage.

    Without an account in the settings, this only succeeds if the device has exactly one.
    """
    root = Path(config["steam"])
    if config.get("account"):
        p = root / "userdata" / config["account"] / "config"
        if not p.is_dir():
            raise ValueError("Steam profile folder does not exist")
        return p
    profiles = list((root / "userdata").glob("[0-9]*/config"))
    if len(profiles) != 1:
        raise ValueError("Select your Steam userdata account number in Settings")
    return profiles[0]


def ensure_closed() -> None:
    """Raise ValueError if Steam is running.

    Steam rewrites shortcuts.vdf from memory when it exits, which would undo our changes.
    """
    for proc in psutil.process_iter(["name"]):
        if (proc.info["name"] or "").lower() in {"steam", "steam.exe"}:
            raise ValueError("Exit Steam completely before changing installed games")


def run_exe(config: Config, state: Path, folder: Path, name: str, args: list[str]) -> int:
    """Run a Windows program from a game folder, wait for it and return its exit code.

    On Linux it runs through Proton, using a prefix that belongs to this game alone.
    """
    exe = inside(folder, name)
    cmd = [str(exe), *args]
    env = host_environment()
    if os.name != "nt":
        root = Path(config["steam"])
        candidates = sorted(
            (root / "steamapps/common").glob("Proton*/proton"), reverse=True
        )
        experimental = root / "steamapps/common/Proton - Experimental/proton"
        default = (
            experimental if experimental in candidates else next(iter(candidates), None)
        )
        proton = Path(config["proton"]) if config.get("proton") else default
        if not proton or not proton.is_file():
            raise ValueError(
                "Install Proton in Steam or select its proton script in Settings"
            )
        prefix = state / "compatdata"
        prefix.mkdir(exist_ok=True)
        env.update(
            STEAM_COMPAT_DATA_PATH=str(prefix),
            STEAM_COMPAT_CLIENT_INSTALL_PATH=str(root),
        )
        cmd = [str(proton), "waitforexitandrun", *cmd]
        manifest = proton.parent / "toolmanifest.vdf"
        if manifest.exists():
            with manifest.open(encoding="utf-8") as f:
                runtime_id = vdf.load(f)["manifest"].get("require_tool_appid")
            # Newer Proton versions must run inside a matching Steam Linux Runtime container.
            # It can be installed in any of the user's Steam libraries.
            if runtime_id:
                libraries = [root / "steamapps", proton.parent.parent.parent]
                library_config = root / "steamapps/libraryfolders.vdf"
                if library_config.exists():
                    with library_config.open(encoding="utf-8") as f:
                        for entry in vdf.load(f)["libraryfolders"].values():
                            if isinstance(entry, dict):
                                libraries.append(Path(entry["path"]) / "steamapps")
                for library in libraries:
                    descriptor = library / f"appmanifest_{runtime_id}.acf"
                    if descriptor.exists():
                        with descriptor.open(encoding="utf-8") as f:
                            runtime_name = vdf.load(f)["AppState"]["installdir"]
                        entrypoint = (
                            library / "common" / runtime_name / "_v2-entry-point"
                        )
                        if entrypoint.exists():
                            cmd = [
                                str(entrypoint),
                                "--verb=waitforexitandrun",
                                "--",
                                *cmd,
                            ]
                            break
                else:
                    raise ValueError(
                        f"Install Steam Linux Runtime {runtime_id} for {proton.parent.name}"
                    )
    try:
        return subprocess.run(cmd, check=False, cwd=exe.parent, env=env).returncode
    except OSError as error:
        # 740 is ERROR_ELEVATION_REQUIRED: the program needs administrator rights.
        if os.name != "nt" or getattr(error, "winerror", None) != 740:
            raise
        # Let Windows show its normal elevation prompt for installers that require it.
        env["HOMEARCADE_PROGRAM"] = str(exe)
        env["HOMEARCADE_ARGUMENTS"] = subprocess.list2cmdline(args)
        script = (
            "$ErrorActionPreference='Stop'; "
            "$opts=@{FilePath=$env:HOMEARCADE_PROGRAM; Verb='RunAs'; Wait=$true; PassThru=$true}; "
            "if ($env:HOMEARCADE_ARGUMENTS) {$opts.ArgumentList=$env:HOMEARCADE_ARGUMENTS}; "
            "$process=Start-Process @opts; exit $process.ExitCode"
        )
        return subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", script],
            check=False,
            cwd=exe.parent,
            env=env,
        ).returncode


def artwork(
    game: Game,
    slot: str,
    size: tuple[int, int],
    folder: Path | None = None,
) -> Image.Image:
    """Load the published image for a slot, or draw a placeholder with the game's name."""
    if folder and slot in game["art"]:
        with Image.open(inside(folder, game["art"][slot])) as im:
            return im.convert("RGBA")
    im = Image.new("RGBA", size, (29, 55, 71, 255) if slot != "logo" else (0, 0, 0, 0))
    draw = ImageDraw.Draw(im)
    title = game["name"]
    font = ImageFont.load_default(
        size=max(12, min(size[1] // 5, size[0] // max(2, len(title))))
    )
    draw.text(
        (size[0] // 2, size[1] // 2), title, anchor="mm", font=font, fill="#acf1d3"
    )
    return im


def launcher_command(action: str, gid: str) -> list[str]:
    """Return the command that starts this client again to perform an action on a game."""
    if getattr(sys, "frozen", False):
        return [os.environ.get("APPIMAGE") or sys.executable, action, gid]
    exe = Path(sys.executable)
    # pythonw.exe runs without opening a console window.
    if os.name == "nt" and exe.with_name("pythonw.exe").exists():
        exe = exe.with_name("pythonw.exe")
    return [str(exe), "-m", "homearcade.client", action, gid]


def shortcut_fields(game: Game, folder: Path) -> dict[str, str]:
    """Return the target, start folder and launch options for a game's Steam shortcut.

    On Windows the shortcut starts Home Arcade, which syncs saves and starts the game. Steam
    there passes a shortcut's launch options straight to its target, so it can't be wrapped.

    On Linux, Windows games target their own executable so that Steam applies Proton. The
    launch options then wrap it in our "steam-play" command.
    """
    gid = game["id"]
    native = game.get("runtime", "windows") != "windows"
    if native or os.name == "nt":
        directory = folder if native else inside(folder, game["exe"]).parent
        exe, *args = launcher_command("play", gid)
        return {"exe": exe, "directory": str(directory), "options": " ".join(args)}
    exe = inside(folder, game["exe"])
    return {
        "exe": str(exe),
        "directory": str(exe.parent),
        "options": shlex.join(launcher_command("steam-play", gid)) + " %command%",
    }


def write_grid(grid: Path, appid: int, game: Game, folder: Path) -> None:
    """Write a shortcut's artwork into Steam's grid folder, which names files by app ID."""
    grid.mkdir(exist_ok=True)
    for slot, (suffix, size) in SLOTS.items():
        image = artwork(game, slot, size, folder)
        image.thumbnail(size)
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        atomic(grid / f"{appid}{suffix}.png", buf.getvalue())
        # Steam also has a landscape tile, which we crop from the banner.
        if slot == "banner":
            buf = io.BytesIO()
            ImageOps.fit(image, (920, 430)).save(buf, format="PNG")
            atomic(grid / f"{appid}.png", buf.getvalue())

    placement = grid / f"{appid}.json"
    # Keep the logo position if the user has already moved it in Steam.
    if not placement.exists():
        write_json(
            placement,
            {
                "nVersion": 1,
                "logoPosition": {
                    "pinnedPosition": "BottomLeft",
                    "nWidthPct": 50,
                    "nHeightPct": 50,
                },
            },
        )


def remove_grid(grid: Path, appid: int) -> None:
    """Delete the artwork that write_grid created."""
    (grid / f"{appid}.json").unlink(missing_ok=True)
    for suffix in ["", *(s[0] for s in SLOTS.values())]:
        (grid / f"{appid}{suffix}.png").unlink(missing_ok=True)


def owns_shortcut(entry: dict[str, Any], gid: str) -> bool:
    """Return whether a Steam shortcut was created by Home Arcade for this game.

    Besides our own tag, this recognizes our launch options, including those written by
    earlier versions.
    """
    fields = {k.lower(): v for k, v in entry.items()}
    options = fields.get("launchoptions", "")
    return (
        "homearcade-" + gid in fields.get("tags", {}).values()
        or options.endswith(f" steam-play {gid} %command%")
        or options == f"-m homearcade.client play {gid}"
    ) or (
        options == "play " + gid
        and Path(fields.get("exe", "").strip('"')).name
        in {"HomeArcade.AppImage", "HomeArcade-Decky.AppImage"}
    )


def managed_appid(config: Config, gid: str) -> int | None:
    """Return the app ID of this game's Steam shortcut, if it has one."""
    dest = profile(config) / "shortcuts.vdf"
    if dest.is_file():
        entries = vdf.binary_loads(dest.read_bytes(), mapper=dict)["shortcuts"]
        for entry in entries.values():
            if owns_shortcut(entry, gid):
                return entry["appid"] & 0xFFFFFFFF
    return None


def shortcut(config: Config, game: Game, folder: Path, remove: bool = False) -> None:
    """Create, replace or remove a game's Steam shortcut and artwork.

    Steam must be closed. Other shortcuts are kept, and the old file is saved as a backup.
    """
    ensure_closed()
    directory = profile(config)
    dest = directory / "shortcuts.vdf"
    tag = "homearcade-" + game["id"]
    with FileLock(str(dest) + ".homearcade.lock"):
        data = (
            vdf.binary_loads(dest.read_bytes(), mapper=dict)
            if dest.exists()
            else {"shortcuts": {}}
        )
        entries = list(data["shortcuts"].values())
        owned = [s for s in entries if owns_shortcut(s, game["id"])]
        entries = [s for s in entries if s not in owned]
        # Reuse the ID of an existing shortcut, as its artwork files are named after it.
        # Steam expects the top bit to be set for shortcuts.
        appid = (
            (owned[0]["appid"] & 0xFFFFFFFF)
            if owned
            else (zlib.crc32(tag.encode()) | 0x80000000)
        )
        if any(s.get("appid", 0) & 0xFFFFFFFF == appid for s in entries):
            raise ValueError("Steam shortcut ID already in use")
        grid = directory / "grid"
        grid.mkdir(exist_ok=True)
        if not remove:
            write_grid(grid, appid, game, folder)
            spec = shortcut_fields(game, folder)
            entries.append(
                {
                    # The file stores this unsigned 32-bit ID as a signed number.
                    "appid": appid - 2**32,
                    "AppName": game["name"],
                    "Exe": f'"{spec["exe"]}"',
                    "StartDir": f'"{spec["directory"]}"',
                    "icon": str(grid / f"{appid}_icon.png"),
                    "LaunchOptions": spec["options"],
                    "IsHidden": 0,
                    "AllowDesktopConfig": 1,
                    "AllowOverlay": 1,
                    "OpenVR": 0,
                    "tags": {"0": tag},
                }
            )
        data["shortcuts"] = {str(i): v for i, v in enumerate(entries)}
        if dest.exists():
            atomic(dest.with_suffix(".vdf.bak"), dest.read_bytes())
        atomic(dest, vdf.binary_dumps(data))
        if remove:
            remove_grid(grid, appid)
