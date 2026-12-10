#!/usr/bin/env python3
"""Host-side release updater. Run 'enable' once from the release Compose directory.

A systemd timer then runs 'tick' every 30 seconds to look for a request from the web
interface. This file is downloaded and run by itself, so it uses only the standard library
and must keep working on Python 3.8.
"""

from __future__ import annotations

import argparse
import fcntl
import getpass
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

REPO = "TwoToneEddy/Home-Arcade"
IMAGE = f"ghcr.io/{REPO.lower()}:"
TAG = r"v[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}"
UPDATER_DIR = Path.home() / ".local/share/homearcade-updater"
COMPOSE = Path("compose.yaml")
CANDIDATE = Path(".homearcade-next.yaml")
# Exists only while switching versions, so that an interrupted update can be recovered.
JOURNAL = Path(".homearcade-update.json")


def atomic(path: Path, data: bytes) -> None:
    """Replace a file in one step, so an interruption can't leave it half written."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    tmp.replace(path)


def get(url: str) -> bytes:
    """Download a small file, reading at most 1 MiB."""
    with urllib.request.urlopen(url, timeout=20) as response:
        return response.read(1024 * 1024)


def latest() -> str:
    """Return the tag of the latest stable release."""
    tag = json.loads(get(f"https://api.github.com/repos/{REPO}/releases/latest"))[
        "tag_name"
    ]
    if not re.fullmatch(TAG, tag):
        raise ValueError("GitHub did not return a stable Home Arcade release.")
    return tag


def compose(*args: str, file: Path = COMPOSE) -> str:
    """Run a docker compose command and return its output."""
    return subprocess.check_output(
        ["docker", "compose", "-f", str(file), *args], text=True, timeout=900
    ).strip()


def installed(file: Path) -> str:
    """Return the release tag that a Compose file selects."""
    image = compose("config", "--images", file=file)
    if not re.fullmatch(re.escape(IMAGE) + TAG, image):
        raise ValueError(
            "Use a tagged Home Arcade release Compose file with its default image."
        )
    return image[len(IMAGE) :]


def report(action: str, message: str = "") -> dict[str, Any]:
    """Exchange a message with the running server (see homearcade/updates.py)."""
    return json.loads(
        compose(
            "exec",
            "-T",
            "server",
            "python",
            "-m",
            "homearcade.updates",
            action,
            message,
        )
    )


def start(file: Path) -> None:
    """Start the server from a Compose file and wait for it to become healthy."""
    compose("up", "-d", "--pull", "never", "--wait", "--wait-timeout", "120", file=file)


def newer(a: str, b: str) -> bool:
    """Return whether tag a is a later version than tag b."""
    return tuple(map(int, a[1:].split("."))) > tuple(map(int, b[1:].split(".")))


def apply(tag: str) -> None:
    """Download, verify and start a release, then make its Compose file the current one."""
    old = installed(COMPOSE)
    if tag == old:
        return
    if not newer(tag, old):
        raise ValueError("The running configuration already selects a newer release.")
    base = f"https://github.com/{REPO}/releases/download/{tag}"
    data = get(base + "/compose.yaml")
    expected = re.search(
        rb"^([0-9a-f]{64})  compose\.yaml$", get(base + "/SHA256SUMS"), re.M
    )
    if not expected or hashlib.sha256(data).hexdigest().encode() != expected[1]:
        raise ValueError("Release Compose file checksum did not match.")
    atomic(CANDIDATE, data)
    if installed(CANDIDATE) != tag:
        raise ValueError("The release Compose file did not select the expected image.")
    compose("pull", "server", file=CANDIDATE)
    atomic(JOURNAL, json.dumps({"tag": tag}).encode())
    # Keep the previous Compose file in place until the replacement is healthy.
    start(CANDIDATE)
    CANDIDATE.replace(COMPOSE)


def recover() -> tuple[str, str]:
    """Start whichever version compose.yaml selects, and return a phase and message.

    compose.yaml is only replaced after a healthy start, so if an update was interrupted it
    still selects the previous version.
    """
    target = json.loads(JOURNAL.read_bytes())["tag"]
    start(COMPOSE)
    if installed(COMPOSE) == target:
        return "done", f"Updated to {target}."
    return "failed", "The update did not finish. The previous server is running."


def tick() -> None:
    """Install a release if the web interface has asked for one."""
    if JOURNAL.exists():
        phase, message = recover()
        report(phase, message)
        JOURNAL.unlink()
        return
    job = report("poll")
    if job.get("phase") not in ("queued", "working"):
        return
    try:
        tag = latest()
        if job.get("tag") != tag:
            raise ValueError("The latest release changed. Check for updates again.")
        report("working", f"Installing {tag}.")
        apply(tag)
    except Exception as error:
        print(error, file=sys.stderr)
        if JOURNAL.exists():
            phase, message = recover()
            report(phase, message)
            JOURNAL.unlink()
        else:
            report(
                "failed",
                "Update failed before switching versions. Check the host updater log and retry.",
            )
        return
    report("done", f"Updated to {tag}.")
    JOURNAL.unlink(missing_ok=True)


def enable() -> None:
    """Install the systemd timer, and bring an older installation up to date."""
    if not COMPOSE.is_file() or not Path(".env").is_file():
        raise ValueError(
            "Run this in your existing Home Arcade release Compose directory."
        )
    if any(
        Path(name).exists()
        for name in ("compose.override.yaml", "compose.override.yml")
    ):
        raise ValueError(
            "This updater supports the release Compose installation. A Compose override was found."
        )
    installed(COMPOSE)
    subprocess.run(
        ["systemctl", "--user", "show-environment"],
        stdout=subprocess.DEVNULL,
        check=True,
    )
    atomic(UPDATER_DIR / "directory", os.fsencode(Path.cwd()))
    dest = UPDATER_DIR / "updater.py"
    atomic(dest, Path(__file__).resolve().read_bytes())
    units = Path.home() / ".config/systemd/user"
    units.mkdir(parents=True, exist_ok=True)
    atomic(
        units / "homearcade-update.service",
        b"""[Unit]
Description=Apply requested Home Arcade releases
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 "%h/.local/share/homearcade-updater/updater.py" tick
""",
    )
    atomic(
        units / "homearcade-update.timer",
        b"""[Unit]
Description=Check Home Arcade for pending update requests
[Timer]
OnStartupSec=10
OnUnitInactiveSec=30
AccuracySec=5
[Install]
WantedBy=timers.target
""",
    )
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    # Upgrade older installations once so the web UI can take over.
    if JOURNAL.exists():
        recover()
        JOURNAL.unlink()
    try:
        release = latest()
        if installed(COMPOSE) == release:
            compose("up", "-d", "--wait", "--wait-timeout", "120")
        else:
            apply(release)
    except Exception:
        if JOURNAL.exists():
            recover()
            JOURNAL.unlink()
        raise
    report("done", f"Host updater enabled. Running {installed(COMPOSE)}.")
    JOURNAL.unlink(missing_ok=True)
    subprocess.run(
        ["systemctl", "--user", "enable", "--now", "homearcade-update.timer"],
        check=True,
    )
    user = getpass.getuser()
    # User services normally stop at logout. Lingering keeps the timer running.
    linger = subprocess.run(
        ["loginctl", "show-user", user, "-p", "Linger", "--value"],
        capture_output=True,
        text=True,
    )
    if linger.stdout.strip() != "yes":
        result = subprocess.run(["loginctl", "enable-linger", user])
        if result.returncode:
            print(
                f"To keep the updater running after SSH logout, run: sudo loginctl enable-linger {user}"
            )
    print("Host updater enabled. Open Settings in Home Arcade.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["enable", "tick"])
    action = parser.parse_args().action
    UPDATER_DIR.mkdir(parents=True, exist_ok=True)
    with (UPDATER_DIR / "lock").open("a") as lock:
        # Only one updater may run at a time. A second one waits here.
        fcntl.flock(lock, fcntl.LOCK_EX)
        if action == "enable":
            enable()
        else:
            os.chdir(os.fsdecode((UPDATER_DIR / "directory").read_bytes()))
            tick()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
