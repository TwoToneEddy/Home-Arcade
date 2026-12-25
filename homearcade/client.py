"""Install, update, play and uninstall games on a client device.

The desktop app, the Decky plugin and the Steam shortcuts all use the Client class here.

Files for each game live in ~/.homearcade/games/<game id>/:
  installed.json   what is installed, where, and the checksum of each file
  installing.json  present only during an install, so a crash can be undone
  download/        verified or partial downloads, kept until an install succeeds
  sync.json        save sync state (see sync.py)
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests
from filelock import FileLock, Timeout

from . import runtimes, steam
from .common import SMALL_FILE_LIMIT, TAR_BATCH_FILES, digest, discover, inside, read_json, write_json
from .models import Config, Progress, Report
from .sync import MAX_UNPACKED, check_rule, directories, measure, record_launch, synchronize

# One file to fetch: manifest name, destination, size and SHA-256.
Download = tuple[str, Path, int, str]

# SHA-256 -> every (name, destination, size) with that content, so it is fetched only once.
DownloadGroups = dict[str, list[tuple[str, Path, int]]]

# Everything the client remembers lives here. Games themselves are installed elsewhere.
HOME = Path(os.getenv("HOMEARCADE_HOME", Path.home() / ".homearcade")).absolute()


def settings() -> Config:
    """Return the saved settings, or defaults for a client that is not paired yet."""
    try:
        root = steam.steam_root()
    except OSError:
        root = Path.home() / "Steam"
    return read_json(
        HOME / "settings.json",
        {
            "server": "",
            "key": "",
            "install": str(Path.home() / "Games"),
            "steam": str(root),
            "account": "",
            "proton": "",
        },
    )


def unchanged(path: Path, size: int, checksum: str, stamp: int | None) -> bool:
    """Return whether an installed file still has its published content."""
    info = path.stat()
    if info.st_size != size:
        return False
    # The content was verified when this timestamp was recorded, so an untouched
    # file needs no second read. Anything else is checked by content.
    return info.st_mtime_ns == stamp or digest(path) == checksum


def retain_uninstall_files(dest: Path, local: dict[str, Any], save_dirs: Iterable[Path]) -> None:
    """Delete the published files of a game, but keep anything the player may want.

    Changed files, new files and save directories stay in a recovery folder beside the
    original installation.
    """
    # Rename on the same filesystem. Even if cleanup is interrupted, all
    # remaining files are recoverable and the original install path is free.
    recovery = Path(tempfile.mkdtemp(prefix=dest.name + ".uninstalled-", dir=dest.parent))
    retained = recovery / "files"
    dest.rename(retained)
    parents: set[Path] = set()
    stamps = local.get("mtimes", {})
    for name, (size, checksum) in local.get("files", {}).items():
        path = retained / name
        if not path.is_relative_to(retained) or path.resolve() != path:
            continue
        if any((dest / name).is_relative_to(directory) for directory in save_dirs):
            continue
        if path.is_file() and unchanged(path, size, checksum, stamps.get(name)):
            path.unlink()
            parents.update(path.relative_to(retained).parents)
    # Only remove empty directories. Files created by the game, including
    # unknown save formats, stay in the recovery folder.
    for parent in sorted(parents, key=lambda p: len(p.parts), reverse=True):
        directory = retained / parent
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
    if retained.exists() and not any(retained.iterdir()):
        retained.rmdir()
    if not retained.exists():
        recovery.rmdir()


class Client:
    """Performs operations on games. Create one per operation so that it uses current settings."""

    def __init__(self) -> None:
        self.config = settings()

    def api(
        self,
        method: str,
        path: str,
        *,
        session: requests.Session | None = None,
        **kwargs: Any,
    ) -> requests.Response:
        """Send an authenticated request to the server and raise an exception if it fails.

        Pass a session when making many requests. Without one, each request opens a new
        connection, and Windows can run out of local ports (WinError 10048).
        """
        url = self.config["server"].rstrip("/")
        if not url:
            url = self.config["server"] = discover()
        send = session.request if session is not None else requests.request
        response = send(
            method,
            url + path,
            headers={
                "Authorization": "Bearer " + self.config["key"],
                **kwargs.pop("headers", {}),
            },
            # Seconds allowed to connect, and then to wait for more data.
            timeout=(3, 60),
            allow_redirects=False,
            **kwargs,
        )
        response.raise_for_status()
        if response.is_redirect:
            raise ValueError("Unexpected server redirect")
        return response

    def state(self, gid: str) -> Path:
        """Return the folder for this game's local records, creating it if needed."""
        if not re.fullmatch("[a-f0-9]{32}", gid):
            raise ValueError("Invalid game identifier")
        state = HOME / "games" / gid
        state.mkdir(parents=True, exist_ok=True)
        return state

    def recover(self, state: Path) -> None:
        """Undo an install that was interrupted, or finish tidying up one that completed.

        An install builds the new version in ".staging", then moves the old one to ".previous"
        and the new one into place. It counts as complete once installed.json is written.
        """
        journal = state / "installing.json"
        tx = read_json(journal)
        if not tx:
            return
        dest = Path(tx["path"])
        backup = dest.with_name(dest.name + ".previous")
        stage = dest.with_name(dest.name + ".staging")
        committed = (
            read_json(state / "installed.json", {}).get("transaction")
            == tx["transaction"]
        )
        # Put the old version back. Without one, remove the incomplete new version.
        if not committed:
            if backup.exists():
                if dest.exists():
                    shutil.rmtree(dest)
                backup.replace(dest)
            elif not tx["existing"] and dest.exists() and not stage.exists():
                shutil.rmtree(dest)
        for p in (backup, stage):
            if p.exists():
                shutil.rmtree(p)
        journal.unlink()

    def download(
        self,
        gid: str,
        name: str,
        size: int,
        sha: str,
        cache: Path,
        progress: Progress | None = None,
        *,
        session: requests.Session | None = None,
    ) -> Path:
        """Download one file into the cache, resuming a partial copy, and verify its checksum.

        progress receives the total number of bytes held so far.
        """
        part = cache / (sha + ".part")
        start = part.stat().st_size if part.exists() else 0
        if start > size:
            part.unlink()
            start = 0
        checksum = hashlib.sha256()
        received = 0
        if start < size or not part.exists():
            headers = {"Range": f"bytes={start}-"} if start else {}
            with self.api(
                "GET", f"/api/{gid}/files/{quote(name)}", headers=headers, stream=True, session=session
            ) as r:
                # Only append if the server honoured the range. Otherwise it sent the whole file.
                append = start and r.status_code == 206
                if append and not r.headers.get("Content-Range", "").startswith(
                    f"bytes {start}-"
                ):
                    raise ValueError("Server returned an unexpected download range")
                if append:
                    # The checksum covers the whole file, so include the part we already had.
                    with part.open("rb") as prefix:
                        for block in iter(lambda: prefix.read(1024**2), b""):
                            checksum.update(block)
                    received = start
                if progress:
                    progress(received)
                with part.open("ab" if append else "wb") as f:
                    for block in r.iter_content(1024**2):
                        f.write(block)
                        checksum.update(block)
                        received += len(block)
                        if progress:
                            progress(min(received, size))
            valid = received == size and checksum.hexdigest() == sha
        else:
            valid = digest(part) == sha
        if not valid:
            part.unlink()
            raise ValueError(
                f"Integrity check failed for {name}. Verify the source and publish again."
            )
        return part

    def download_batch(
        self,
        gid: str,
        revision: str,
        hashes: list[str],
        groups: DownloadGroups,
        cache: Path,
        session: requests.Session,
    ) -> Iterator[tuple[str, Path]]:
        """Download many small files in one request, yielding each checksum and cached file."""
        names = [groups[sha][0][0] for sha in hashes]
        with self.api("POST", f"/api/{gid}/small-files", session=session, stream=True,
                      json={"revision": revision, "names": names}) as response:
            with tarfile.open(fileobj=response.raw, mode="r|") as archive:
                for sha in hashes:
                    name, _, size = groups[sha][0]
                    member = archive.next()
                    if not member or not member.isfile() or member.name != name or member.size != size:
                        raise ValueError(f"Unexpected archive entry for {name}")
                    with archive.extractfile(member) as source:
                        data = source.read(size)
                    if len(data) != size or hashlib.sha256(data).hexdigest() != sha:
                        raise ValueError(f"Integrity check failed for {name}. Verify the source and publish again.")
                    part = cache / (sha + ".part")
                    part.write_bytes(data)
                    yield sha, part

    def transfer_files(
        self,
        gid: str,
        downloads: list[Download],
        cache: Path,
        report: Report,
        progress: Progress | None,
        batch_revision: str | None,
    ) -> None:
        """Download files with several workers and place them in the staging folder.

        batch_revision is the game revision if the server supports small-file batches, or None.
        progress receives a percentage, then -1 when the download is complete.
        """
        if not downloads:
            return
        # Each checksum has a single cache writer, even for duplicate assets.
        groups: DownloadGroups = {}
        for name, path, size, sha in downloads:
            groups.setdefault(sha, []).append((name, path, size))
        small: list[str] = []
        work: list[list[str]] = []
        for sha, items in groups.items():
            if batch_revision and items[0][2] <= SMALL_FILE_LIMIT and not (cache / (sha + ".part")).exists():
                small.append(sha)
            else:
                work.append([sha])
        # Batching is only worthwhile with enough small files.
        if len(small) >= 16:
            work.extend(small[i:i + TAR_BATCH_FILES] for i in range(0, len(small), TAR_BATCH_FILES))
        else:
            work.extend([sha] for sha in small)
        jobs = iter(work)
        lock = Lock()
        stopped = Event()
        # Downloads that were hard-linked into place, whose cache entries can go at the end.
        linked: set[str] = set()
        total = sum(item[2] for item in downloads)
        completed = 0
        count = 0
        last_percent = 0
        if progress and total:
            progress(0)

        def advance(delta: int) -> None:
            """Add to the bytes completed and report the percentage when it changes."""
            nonlocal completed, last_percent
            with lock:
                completed += delta
                percent = completed * 100 // total if total else 0
                if progress and percent != last_percent:
                    progress(percent)
                    last_percent = percent

        def stage(sha: str, part: Path) -> None:
            """Place a cached download at every path that needs this content."""
            nonlocal count
            for index, (name, path, size) in enumerate(groups[sha]):
                path.parent.mkdir(parents=True, exist_ok=True)
                if index == 0 and not path.exists():
                    # A hard link avoids writing the data twice. Not every filesystem supports them.
                    # Further copies are real ones, so editing one duplicate can't change another.
                    try:
                        os.link(part, path)
                    except OSError:
                        shutil.copyfile(part, path)
                    else:
                        with lock:
                            linked.add(sha)
                else:
                    shutil.copyfile(part, path)
                if index:
                    advance(size)
                with lock:
                    count += 1
                    if count == 1 or count % 32 == 0 or count == len(downloads):
                        report(f"{count}/{len(downloads)}  {name}")

        def single(sha: str, session: requests.Session) -> None:
            """Download and stage one file that is not part of a batch."""
            name, _, size = groups[sha][0]
            received = 0

            def update(value: int) -> None:
                nonlocal received
                advance(value - received)
                received = value

            part = self.download(gid, name, size, sha, cache, update, session=session)
            update(size)
            stage(sha, part)

        def worker() -> None:
            """Take jobs until none are left, reusing one connection for all of them."""
            try:
                with requests.Session() as session:
                    while not stopped.is_set():
                        with lock:
                            batch = next(jobs, None)
                        if batch is None:
                            return
                        if len(batch) == 1:
                            single(batch[0], session)
                        else:
                            for sha, part in self.download_batch(gid, batch_revision, batch, groups, cache, session):
                                advance(groups[sha][0][2])
                                stage(sha, part)
            except BaseException:
                # Let the other workers finish their current job, then stop.
                stopped.set()
                raise

        workers = min(8, len(work))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(worker) for _ in range(workers)]
            for future in futures:
                # Raises the worker's exception here, if it had one.
                future.result()
        if progress and total:
            progress(-1)
        for sha in linked:
            (cache / (sha + ".part")).unlink()

    def install_path(self, gid: str, installed: dict[str, Any] | None = None) -> Path:
        """Return where a game is installed, or where a new install would go."""
        if installed and installed.get("path"):
            return Path(installed["path"])
        return Path(self.config["install"]).expanduser().resolve() / gid

    def install(
        self,
        gid: str,
        full: bool = False,
        report: Report = print,
        *,
        live_steam: bool = False,
        progress: Progress | None = None,
    ) -> None:
        """Install or update a game. A failure leaves any existing version as it was.

        full downloads every file again instead of only those that changed. live_steam is for
        Decky, which adds the shortcut itself while Steam is running.
        """
        import uuid

        state = self.state(gid)
        with FileLock(state / "operation.lock", timeout=0):
            self.recover(state)
            if not live_steam:
                steam.ensure_closed()
            steam.profile(self.config)
            manifest = self.api("GET", f"/api/{gid}/manifest").json()
            game, files = manifest["game"], manifest["files"]
            old = read_json(state / "installed.json", {})
            dest = self.install_path(gid, old)
            stage = dest.with_name(dest.name + ".staging")
            backup = dest.with_name(dest.name + ".previous")
            if stage.exists() or backup.exists() or (not old and dest.exists()):
                raise ValueError(
                    "Installation directory already exists and is unmanaged"
                )
            dest.parent.mkdir(parents=True, exist_ok=True)
            cache = state / "download"
            cache.mkdir(exist_ok=True)
            tx = {
                "transaction": uuid.uuid4().hex,
                "path": str(dest),
                "existing": dest.exists(),
            }
            write_json(state / "installing.json", tx)
            try:
                # Never overwrite or delete saves that live inside the game folder.
                protected: tuple[Path, ...] = ()
                if old and dest.exists():
                    synchronize(self.api, state, dest, old["game"])
                    protected = tuple(
                        d
                        for d in directories(old["game"], state, dest).values()
                        if d.is_relative_to(dest)
                    )
                if dest.exists():
                    shutil.copytree(dest, stage, symlinks=True)
                else:
                    stage.mkdir()
                # Remove files dropped from the new version, unless the player changed them.
                for name in old.get("files", {}).keys() - files.keys():
                    path = inside(stage, name)
                    if any((dest / name).is_relative_to(d) for d in protected):
                        continue
                    if path.is_file() and digest(path) == old["files"][name][1]:
                        path.unlink()
                report("Checking game files…")
                downloads: list[Download] = []
                verified: list[tuple[str, Path]] = []
                for name, (size, sha) in files.items():
                    if type(size) is not int or size < 0 or not re.fullmatch(r"[a-f0-9]{64}", sha):
                        raise ValueError(f"Invalid manifest entry: {name}")
                    path = inside(stage, name)
                    if path.is_file() and any(
                        (dest / name).is_relative_to(d) for d in protected
                    ):
                        continue
                    verified.append((name, path))
                    if not full and path.is_file() and path.stat().st_size == size and digest(path) == sha:
                        continue
                    downloads.append((name, path, size, sha))

                batch_revision = game["revision"] if manifest.get("small_file_tar") else None
                self.transfer_files(gid, downloads, cache, report, progress, batch_revision)
                report("Finishing installation…")
                # Record these before a runtime or prerequisite can alter files.
                mtimes = {name: path.stat().st_mtime_ns for name, path in verified}
                if dest.exists():
                    # Until installed.json is written, recover() can restore the old version.
                    dest.replace(backup)
                stage.replace(dest)
                if game.get("runtime", "windows") != "windows":
                    runtimes.install(
                        game, dest, state, HOME / "runtime-cache", report, self.api,
                        handheld=live_steam,
                    )
                for p in game["prerequisites"]:
                    report("Installing " + p["exe"])
                    code = steam.run_exe(
                        self.config, state, dest, p["exe"], p.get("args", [])
                    )
                    # 3010 is the Windows installer code for success with a restart required.
                    if code not in (0, 3010):
                        raise RuntimeError(f"Prerequisite exited with code {code}")
                record = dict(**tx, game=game, files=files, mtimes=mtimes)
                if live_steam:
                    record["steam_pending"] = True
                    if old.get("steam_id"):
                        record["steam_id"] = old["steam_id"]
                else:
                    steam.shortcut(self.config, game, dest)
                    record["shortcut_format"] = steam.SHORTCUT_FORMAT
                write_json(state / "installed.json", record)
            # Restores the old version after a failure, or removes its backup after a success.
            finally:
                self.recover(state)
            shutil.rmtree(cache)

    def sync(self, gid: str) -> None:
        """Sync a game's saves now, if it is installed."""
        state = self.state(gid)
        with FileLock(state / "operation.lock", timeout=0):
            self.recover(state)
            local = read_json(state / "installed.json")
            if local:
                self.sync_installed(state, local)

    def sync_installed(self, state: Path, local: dict[str, Any]) -> None:
        """Sync an installed game, then pick up any change to its save rules from the server.

        Save rules apply without publishing a new version. The caller holds the operation lock.
        """
        game, dest = local["game"], Path(local["path"])
        synchronize(self.api, state, dest, game)
        try:
            rules = self.api("GET", f"/api/{game['id']}/saves").json()
        except requests.HTTPError as error:
            # The server is older than this feature, or the game has left its library.
            if error.response is not None and error.response.status_code == 404:
                return
            raise
        if rules != game["saves"]:
            game["saves"] = [check_rule(rule) for rule in rules]
            write_json(state / "installed.json", local)
            synchronize(self.api, state, dest, game)

    def set_saves(self, gid: str, rules: list[str]) -> None:
        """Change a game's save rules for every device, then sync. No rules means automatic."""
        state = self.state(gid)
        with FileLock(state / "operation.lock", timeout=0):
            self.recover(state)
            local = read_json(state / "installed.json")
            if not local:
                raise ValueError("Install the game first.")
            for root in directories(
                {**local["game"], "saves": rules}, state, Path(local["path"])
            ).values():
                if measure(root)[1] > MAX_UNPACKED:
                    raise ValueError(f"{root} is too large to sync. Choose a smaller save folder.")
            try:
                self.api("POST", f"/api/{gid}/saves", json=rules)
            except requests.HTTPError as error:
                if error.response is not None and error.response.status_code in (404, 405):
                    raise ValueError(
                        "Update the Home Arcade server to choose save folders from here."
                    ) from error
                raise
            self.sync_installed(state, local)

    def uninstall(self, gid: str, *, live_steam: bool = False) -> None:
        """Sync saves, then remove a game and its shortcut.

        If the sync fails, nothing is removed. live_steam leaves a record for Decky, which
        removes the shortcut itself while Steam is running.
        """
        state = self.state(gid)
        with FileLock(state / "operation.lock", timeout=0):
            self.recover(state)
            local = read_json(state / "installed.json")
            if local:
                dest = Path(local["path"])
                # A retry after the directory was moved must not sync a missing
                # GAME tree as a fresh deletion.
                if dest.exists():
                    save_dirs = directories(local["game"], state, dest).values()
                    synchronize(self.api, state, dest, local["game"])
                if live_steam:
                    appid = steam.managed_appid(self.config, gid) or local.get(
                        "steam_id"
                    )
                    write_json(
                        state / "steam-removal.json",
                        {
                            "name": local["game"]["name"],
                            "appid": appid,
                            "account": self.config["account"],
                        },
                    )
                else:
                    steam.shortcut(self.config, local["game"], dest, remove=True)
                if dest.exists():
                    retain_uninstall_files(dest, local, save_dirs)
                # A reinstall must hydrate the last server snapshot again.
                (state / "sync.json").unlink(missing_ok=True)
                (state / "installed.json").unlink()

    def repair_shortcut(self, gid: str) -> None:
        """Recreate the Steam shortcut and artwork for an installed game."""
        state = self.state(gid)
        with FileLock(state / "operation.lock", timeout=0):
            self.recover(state)
            local = read_json(state / "installed.json")
            if not local:
                raise ValueError("Install the game first.")
            steam.shortcut(self.config, local["game"], Path(local["path"]))
            local.update(shortcut_format=steam.SHORTCUT_FORMAT, steam_pending=False)
            write_json(state / "installed.json", local)

    def play(self, gid: str, steam_command: list[str] | None = None) -> int:
        """Run a game, syncing saves before and after. Returns the game's exit code.

        steam_command is the command line that Steam supplied for our shortcut, if any. An
        offline server never stops the game from starting.
        """
        state = self.state(gid)
        with FileLock(state / "operation.lock", timeout=0):
            self.recover(state)
            local = read_json(state / "installed.json")
            if not local:
                raise ValueError("Game is not installed")
            game, dest = local["game"], Path(local["path"])

            def attempt() -> bool:
                """Try to sync saves, and return whether it worked."""
                try:
                    self.sync_installed(state, local)
                    return True
                except (requests.RequestException, OSError, ValueError) as e:
                    print(f"Save sync deferred: {e}", file=sys.stderr)
                    return False

            record_launch(state)
            attempt()
            try:
                if game.get("runtime", "windows") != "windows":
                    return runtimes.play(game, dest)
                if steam_command:
                    exe = inside(dest, game["exe"])
                    if (
                        os.name == "nt"
                        or Path(steam_command[0]).resolve() != exe.resolve()
                    ):
                        env = runtimes.host_environment()
                        if os.name != "nt":
                            prefix = state / "compatdata"
                            prefix.mkdir(exist_ok=True)
                            env["STEAM_COMPAT_DATA_PATH"] = str(prefix)
                        return subprocess.run(
                            [*steam_command, *game["args"]], cwd=exe.parent, env=env
                        ).returncode
                return steam.run_exe(
                    self.config, state, dest, game["exe"], game["args"]
                )
            finally:
                # The game has already closed, so keep trying in a separate process.
                if not attempt():
                    options = (
                        {"creationflags": subprocess.CREATE_NO_WINDOW}
                        if os.name == "nt"
                        else {"start_new_session": True}
                    )
                    subprocess.Popen(
                        steam.launcher_command("retry", gid),
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        **options,
                    )


def retry(gid: str) -> None:
    """Retry a failed save sync every 30 seconds until it works.

    Runs in a background process, started when a game exits without reaching the server.
    """
    client = Client()
    try:
        with FileLock(client.state(gid) / "worker.lock", timeout=0):
            while True:
                try:
                    Client().sync(gid)
                    return
                except (requests.RequestException, OSError, Timeout):
                    time.sleep(30)
    except Timeout:
        pass


def main() -> None:
    """Entry point for the desktop app, Steam shortcuts and the Decky backend."""
    # Handle this before argparse, which would try to parse the game's own arguments.
    if sys.argv[1:2] == ["steam-play"] and len(sys.argv) >= 4:
        raise SystemExit(Client().play(sys.argv[2], sys.argv[3:]))
    parser = argparse.ArgumentParser()
    parser.add_argument("command", nargs="?", choices=["play", "retry", "decky"])
    parser.add_argument("game", nargs="?")
    args = parser.parse_args()
    if args.command == "decky":
        import json

        from .decky import dispatch

        result = dispatch(json.load(sys.stdin))
        print("HOMEARCADE_RESULT " + json.dumps(result), flush=True)
        return
    if args.command and not args.game:
        parser.error("Supply a game ID")
    if args.command == "play":
        raise SystemExit(Client().play(args.game))
    if args.command == "retry":
        retry(args.game)
    else:
        from .desktop import desktop

        desktop()


if __name__ == "__main__":
    main()
