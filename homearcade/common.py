"""Helpers shared by the server and clients: safe paths, atomic files and LAN discovery."""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import tempfile
import threading
import time
from ipaddress import ip_address
from pathlib import Path
from typing import Any

from .models import Progress

# Files up to this size are downloaded together in TAR batches, because a separate
# request for each one costs more time than the transfer itself.
SMALL_FILE_LIMIT = 64 * 1024
TAR_BATCH_FILES = 128

# UDP port for discovery. The web server itself uses a separate TCP port.
PORT = 48961
DISCOVERY = b"homearcade-discovery-v1"


def relative(value: Any) -> str:
    """Return value unchanged if it is a safe relative path, otherwise raise ValueError.

    Paths use forward slashes. Names that Windows cannot store are rejected on every
    platform, so a library published from Linux always installs on Windows.
    """
    if not isinstance(value, str):
        raise ValueError("Paths must be strings")
    parts = value.split("/")
    if any(
        part in ("", ".", "..")
        or part.endswith((" ", "."))
        or re.fullmatch(
            r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])",
            part.split(".")[0].rstrip().upper(),
        )
        or any(c in '<>:"\\|?*' or ord(c) < 32 for c in part)
        for part in parts
    ):
        raise ValueError(f"Invalid relative path {value!r}")
    return value


def inside(root: Path, name: str) -> Path:
    """Join name to root, refusing any result that escapes root, including through links."""
    target = root / relative(name)
    target.resolve().relative_to(root.resolve())
    return target


def digest(path: Path, advance: Progress | None = None) -> str:
    """Return a file's SHA-256. advance receives the size of each block as it is read."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
            if advance:
                advance(len(block))
    return h.hexdigest()


def atomic(path: Path, data: bytes) -> None:
    """Write a file so that readers see either the old content or all of the new content."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # The temporary file must share a directory with the target, because a rename is
    # only atomic within one filesystem.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            # Flush to disk before the rename, so a power cut cannot leave an empty file.
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def write_json(path: Path, obj: Any) -> None:
    atomic(path, json.dumps(obj, indent=2).encode())


def read_json(path: Path, default: Any = None) -> Any:
    """Load a JSON file, or return default if the file does not exist."""
    return json.loads(path.read_bytes()) if path.exists() else default


def advertise(port: int) -> None:
    """Answer discovery broadcasts from clients on a background thread."""
    def run() -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(("", PORT))
            while True:
                data, addr = sock.recvfrom(256)
                if data == DISCOVERY and ip_address(addr[0]).is_private:
                    sock.sendto(DISCOVERY + b" " + str(port).encode(), addr)

    threading.Thread(target=run, daemon=True).start()


def discover() -> str:
    """Broadcast on the LAN and return the URL of the first server that replies."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(2)
        sock.sendto(DISCOVERY, ("255.255.255.255", PORT))
        data, addr = sock.recvfrom(256)
        signature, port = data.rsplit(b" ", 1)
        if signature != DISCOVERY or not 0 < int(port) <= 65535:
            raise ValueError("Unexpected discovery response")
        return f"http://{addr[0]}:{int(port)}"


def discover_hosts() -> list[str]:
    """Collect all responding IPv4 LAN servers during one short broadcast window."""
    import psutil

    # Include each adapter's own broadcast address. With several adapters, the general
    # address may only go out on one of them.
    broadcasts = {"255.255.255.255"}
    for addresses in psutil.net_if_addrs().values():
        broadcasts.update(
            a.broadcast for a in addresses if a.family == socket.AF_INET and a.broadcast
        )
    hosts = set()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for address in broadcasts:
            try:
                sock.sendto(DISCOVERY, (address, PORT))
            except OSError:
                continue
        deadline = time.monotonic() + 1.5
        while (remaining := deadline - time.monotonic()) > 0:
            sock.settimeout(remaining)
            try:
                data, (address, _) = sock.recvfrom(256)
            except socket.timeout:
                break
            parts = data.split()
            if (
                len(parts) == 2
                and parts[0] == DISCOVERY
                and parts[1].isdigit()
                and 0 < int(parts[1]) <= 65535
                and ip_address(address).is_private
            ):
                hosts.add(f"http://{address}:{int(parts[1])}")
    return sorted(hosts)
