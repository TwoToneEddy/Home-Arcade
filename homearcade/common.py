import hashlib
import json
import os
import re
import socket
import tempfile
import threading
from ipaddress import ip_address
from pathlib import Path

PORT = 48961
DISCOVERY = b"homearcade-discovery-v1"


def relative(value):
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


def inside(root, name):
    target = root / relative(name)
    target.resolve().relative_to(root.resolve())
    return target


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def write_json(path, obj):
    atomic(path, json.dumps(obj, indent=2).encode())


def read_json(path, default=None):
    return json.loads(path.read_bytes()) if path.exists() else default


def advertise(port):
    def run():
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(("", PORT))
            while True:
                data, addr = sock.recvfrom(256)
                if data == DISCOVERY and ip_address(addr[0]).is_private:
                    sock.sendto(DISCOVERY + b" " + str(port).encode(), addr)

    threading.Thread(target=run, daemon=True).start()


def discover():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(2)
        sock.sendto(DISCOVERY, ("255.255.255.255", PORT))
        data, addr = sock.recvfrom(256)
        signature, port = data.rsplit(b" ", 1)
        if signature != DISCOVERY or not 0 < int(port) <= 65535:
            raise ValueError("Unexpected discovery response")
        return f"http://{addr[0]}:{int(port)}"
