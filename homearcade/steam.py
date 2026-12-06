import io
import os
import shlex
import subprocess
import sys
import zlib
from pathlib import Path

import psutil
import vdf
from filelock import FileLock
from PIL import Image, ImageDraw, ImageFont, ImageOps

from .common import atomic, inside, write_json
from .runtimes import host_environment

SLOTS = {
    "cover": ("p", (600, 900)),
    "banner": ("_hero", (1920, 620)),
    "logo": ("_logo", (640, 240)),
    "icon": ("_icon", (256, 256)),
}


def steam_root():
    if os.name == "nt":
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            return Path(winreg.QueryValueEx(k, "SteamPath")[0])
    return Path.home() / ".steam/steam"


def profile(config):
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


def ensure_closed():
    for proc in psutil.process_iter(["name"]):
        if (proc.info["name"] or "").lower() in {"steam", "steam.exe"}:
            raise ValueError("Exit Steam completely before changing installed games")


def run_exe(config, state, folder, name, args):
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


def artwork(game, slot, size, folder=None):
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


def launcher_command(action, gid):
    if getattr(sys, "frozen", False):
        return [os.environ.get("APPIMAGE") or sys.executable, action, gid]
    exe = Path(sys.executable)
    if os.name == "nt" and exe.with_name("pythonw.exe").exists():
        exe = exe.with_name("pythonw.exe")
    return [str(exe), "-m", "homearcade.client", action, gid]


def shortcut_fields(game, folder):
    gid = game["id"]
    if game.get("runtime", "windows") != "windows":
        exe, *args = launcher_command("play", gid)
        return {"exe": exe, "directory": str(folder), "options": " ".join(args)}
    exe = inside(folder, game["exe"])
    wrapper = launcher_command("steam-play", gid)
    quote = subprocess.list2cmdline if os.name == "nt" else shlex.join
    return {
        "exe": str(exe),
        "directory": str(exe.parent),
        "options": quote(wrapper) + " %command%",
    }


def write_grid(grid, appid, game, folder):
    grid.mkdir(exist_ok=True)
    for slot, (suffix, size) in SLOTS.items():
        image = artwork(game, slot, size, folder)
        image.thumbnail(size)
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        atomic(grid / f"{appid}{suffix}.png", buf.getvalue())
        if slot == "banner":
            buf = io.BytesIO()
            ImageOps.fit(image, (920, 430)).save(buf, format="PNG")
            atomic(grid / f"{appid}.png", buf.getvalue())

    placement = grid / f"{appid}.json"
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


def remove_grid(grid, appid):
    (grid / f"{appid}.json").unlink(missing_ok=True)
    for suffix in ["", *(s[0] for s in SLOTS.values())]:
        (grid / f"{appid}{suffix}.png").unlink(missing_ok=True)


def owns_shortcut(entry, gid):
    fields = {k.lower(): v for k, v in entry.items()}
    return (
        "homearcade-" + gid in fields.get("tags", {}).values()
        or fields.get("launchoptions", "").endswith(f" steam-play {gid} %command%")
    ) or (
        fields.get("launchoptions") == "play " + gid
        and Path(fields.get("exe", "").strip('"')).name
        in {"HomeArcade.AppImage", "HomeArcade-Decky.AppImage"}
    )


def managed_appid(config, gid):
    dest = profile(config) / "shortcuts.vdf"
    if dest.is_file():
        entries = vdf.binary_loads(dest.read_bytes(), mapper=dict)["shortcuts"]
        for entry in entries.values():
            if owns_shortcut(entry, gid):
                return entry["appid"] & 0xFFFFFFFF
    return None


def shortcut(config, game, folder, remove=False):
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
