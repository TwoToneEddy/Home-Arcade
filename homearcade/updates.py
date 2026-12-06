"""Release checks and the narrow message exchange with the Compose host helper."""

import argparse
import json
import re
import time
from importlib.metadata import version
from pathlib import Path

import requests
from filelock import FileLock

from .common import read_json, write_json

REPO = "TwoToneEddy/Home-Arcade"
CURRENT = "v" + version("homearcade")


def number(tag):
    if not isinstance(tag, str) or not re.fullmatch(r"v\d{1,6}\.\d{1,6}\.\d{1,6}", tag):
        raise ValueError("Invalid release tag")
    return tuple(map(int, tag[1:].split(".")))


def release(state, refresh=False):
    cache = state / "github-release.json"
    saved = read_json(cache, {})
    if refresh or time.time() - saved.get("checked", 0) > 3600:
        try:
            response = requests.get(
                f"https://api.github.com/repos/{REPO}/releases/latest", timeout=5
            )
            response.raise_for_status()
            tag = response.json()["tag_name"]
            number(tag)
            saved = {"tag": tag, "checked": time.time()}
            write_json(cache, saved)
        except (requests.RequestException, KeyError, ValueError):
            return dict(saved, error="GitHub could not be reached. Try checking again.")
    return saved


def exchange(state, action, value=None):
    path = state / "update-job.json"
    with FileLock(str(path) + ".lock"):
        job = read_json(path, {})
        if action == "queue":
            if time.time() - job.get("heartbeat", 0) > 120:
                raise ValueError("The host updater is offline.")
            if job.get("phase") not in ("queued", "working"):
                job.update(
                    tag=value, phase="queued", message="Waiting for the host updater."
                )
        elif action == "poll":
            job["heartbeat"] = time.time()
        elif action in ("working", "done", "failed"):
            job.update(phase=action, message=value, heartbeat=time.time())
        else:
            return job
        write_json(path, job)
        return job


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["poll", "working", "done", "failed"])
    parser.add_argument("message", nargs="?")
    args = parser.parse_args()
    print(json.dumps(exchange(Path("/var/lib/homearcade"), args.action, args.message)))
