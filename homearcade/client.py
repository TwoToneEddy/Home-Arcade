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
from urllib.parse import quote

import requests
from filelock import FileLock, Timeout

from . import runtimes, steam
from .common import SMALL_FILE_LIMIT, TAR_BATCH_FILES, digest, discover, inside, read_json, write_json
from .sync import directories, synchronize

HOME = Path(os.getenv("HOMEARCADE_HOME", Path.home() / ".homearcade")).absolute()


def settings():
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


def unchanged(path, size, checksum, stamp):
    info = path.stat()
    if info.st_size != size:
        return False
    # The content was verified when this timestamp was recorded, so an untouched
    # file needs no second read. Anything else is checked by content.
    return info.st_mtime_ns == stamp or digest(path) == checksum


def retain_uninstall_files(dest, local, save_dirs):
    # Rename on the same filesystem. Even if cleanup is interrupted, all
    # remaining files are recoverable and the original install path is free.
    recovery = Path(tempfile.mkdtemp(prefix=dest.name + ".uninstalled-", dir=dest.parent))
    retained = recovery / "files"
    dest.rename(retained)
    parents = set()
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
    def __init__(self):
        self.config = settings()

    def api(self, method, path, *, session=None, **kwargs):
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
            timeout=(3, 60),
            allow_redirects=False,
            **kwargs,
        )
        response.raise_for_status()
        if response.is_redirect:
            raise ValueError("Unexpected server redirect")
        return response

    def state(self, gid):
        if not re.fullmatch("[a-f0-9]{32}", gid):
            raise ValueError("Invalid game identifier")
        state = HOME / "games" / gid
        state.mkdir(parents=True, exist_ok=True)
        return state

    def recover(self, state):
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

    def download(self, gid, name, size, sha, cache, progress=None, *, session=None):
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
                append = start and r.status_code == 206
                if append and not r.headers.get("Content-Range", "").startswith(
                    f"bytes {start}-"
                ):
                    raise ValueError("Server returned an unexpected download range")
                if append:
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

    def download_batch(self, gid, revision, hashes, groups, cache, session):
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

    def transfer_files(self, gid, downloads, cache, report, progress, batch_revision):
        if not downloads:
            return
        # Each checksum has a single cache writer, even for duplicate assets.
        groups = {}
        for name, path, size, sha in downloads:
            groups.setdefault(sha, []).append((name, path, size))
        small = []
        work = []
        for sha, items in groups.items():
            if batch_revision and items[0][2] <= SMALL_FILE_LIMIT and not (cache / (sha + ".part")).exists():
                small.append(sha)
            else:
                work.append([sha])
        if len(small) >= 16:
            work.extend(small[i:i + TAR_BATCH_FILES] for i in range(0, len(small), TAR_BATCH_FILES))
        else:
            work.extend([sha] for sha in small)
        jobs = iter(work)
        lock = Lock()
        stopped = Event()
        linked = set()
        total = sum(item[2] for item in downloads)
        completed = 0
        count = 0
        last_percent = 0
        if progress and total:
            progress(0)

        def advance(delta):
            nonlocal completed, last_percent
            with lock:
                completed += delta
                percent = completed * 100 // total if total else 0
                if progress and percent != last_percent:
                    progress(percent)
                    last_percent = percent

        def stage(sha, part):
            nonlocal count
            for index, (name, path, size) in enumerate(groups[sha]):
                path.parent.mkdir(parents=True, exist_ok=True)
                if index == 0 and not path.exists():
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

        def single(sha, session):
            name, _, size = groups[sha][0]
            received = 0

            def update(value):
                nonlocal received
                advance(value - received)
                received = value

            part = self.download(gid, name, size, sha, cache, update, session=session)
            update(size)
            stage(sha, part)

        def worker():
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
                stopped.set()
                raise

        workers = min(8, len(work))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(worker) for _ in range(workers)]
            for future in futures:
                future.result()
        if progress and total:
            progress(-1)
        for sha in linked:
            (cache / (sha + ".part")).unlink()

    def install_path(self, gid, installed=None):
        if installed and installed.get("path"):
            return Path(installed["path"])
        return Path(self.config["install"]).expanduser().resolve() / gid

    def install(self, gid, full=False, report=print, *, live_steam=False, progress=None):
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
                protected = ()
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
                for name in old.get("files", {}).keys() - files.keys():
                    path = inside(stage, name)
                    if any((dest / name).is_relative_to(d) for d in protected):
                        continue
                    if path.is_file() and digest(path) == old["files"][name][1]:
                        path.unlink()
                report("Checking game files…")
                downloads = []
                verified = []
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
                    dest.replace(backup)
                stage.replace(dest)
                if game.get("runtime", "windows") != "windows":
                    runtimes.install(game, dest, state, HOME / "runtime-cache", report)
                for p in game["prerequisites"]:
                    report("Installing " + p["exe"])
                    code = steam.run_exe(
                        self.config, state, dest, p["exe"], p.get("args", [])
                    )
                    if code not in (0, 3010):
                        raise RuntimeError(f"Prerequisite exited with code {code}")
                record = dict(**tx, game=game, files=files, mtimes=mtimes)
                if live_steam:
                    record["steam_pending"] = True
                    if old.get("steam_id"):
                        record["steam_id"] = old["steam_id"]
                else:
                    steam.shortcut(self.config, game, dest)
                    record["shortcut_format"] = 2
                write_json(state / "installed.json", record)
            finally:
                self.recover(state)
            shutil.rmtree(cache)

    def sync(self, gid):
        state = self.state(gid)
        with FileLock(state / "operation.lock", timeout=0):
            self.recover(state)
            local = read_json(state / "installed.json")
            if local:
                synchronize(self.api, state, Path(local["path"]), local["game"])

    def uninstall(self, gid, *, live_steam=False):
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

    def repair_shortcut(self, gid):
        state = self.state(gid)
        with FileLock(state / "operation.lock", timeout=0):
            self.recover(state)
            local = read_json(state / "installed.json")
            if not local:
                raise ValueError("Install the game first.")
            steam.shortcut(self.config, local["game"], Path(local["path"]))
            local.update(shortcut_format=2, steam_pending=False)
            write_json(state / "installed.json", local)

    def play(self, gid, steam_command=None):
        state = self.state(gid)
        with FileLock(state / "operation.lock", timeout=0):
            self.recover(state)
            local = read_json(state / "installed.json")
            if not local:
                raise ValueError("Game is not installed")
            game, dest = local["game"], Path(local["path"])

            def attempt():
                try:
                    synchronize(self.api, state, dest, game)
                    return True
                except (requests.RequestException, OSError) as e:
                    print(f"Save sync deferred: {e}", file=sys.stderr)
                    return False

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


def retry(gid):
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


def main():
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
