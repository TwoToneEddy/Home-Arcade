import base64
import hashlib
import io
import json
import os
import struct
import tarfile
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import requests
import vdf
from PIL import Image
from werkzeug.serving import make_server

from homearcade import client, runtimes
from homearcade.common import digest, read_json
from homearcade.server import create_app
from homearcade.sync import synchronize


class LibraryWorkflow(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "library" / "Example"
        self.source.mkdir(parents=True)
        (self.source / "Game.exe").write_bytes(b"sample executable")
        (self.source / "sound.dat").write_bytes(b"sound")
        app = create_app([self.source.parent], self.root / "server", "test-key")
        self.admin = app.test_client()
        self.admin.get("/edit/")
        with self.admin.session_transaction() as session:
            self.csrf = session["csrf"]
        self.form = {
            "csrf": self.csrf,
            "name": "Example",
            "version": "1",
            "root": "0",
            "folder": "Example",
            "exe": "Game.exe",
            "description": "",
            "args": "[]",
            "prerequisites": "[]",
            "saves": "GAME/Saves",
        }
        self.assertEqual(self.admin.post("/edit/", data=self.form).status_code, 302)
        self.http = make_server("127.0.0.1", 0, app, threaded=True)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.home = self.root / "client"
        self.enter = patch.object(client, "HOME", self.home)
        self.enter.start()
        self.addCleanup(self.enter.stop)
        self.c = client.Client()
        self.c.config.update(
            key="test-key",
            server=f"http://127.0.0.1:{self.http.server_port}",
            install=str(self.root / "installed"),
            steam=str(self.root / "steam"),
            account="10",
        )
        self.profile = self.root / "steam/userdata/10/config"
        self.profile.mkdir(parents=True)
        self.gid = self.c.api("GET", "/api/games").json()[0]["id"]
        self.state = self.c.state(self.gid)
        self.dest = self.root / "installed" / self.gid
        guard = patch("homearcade.steam.ensure_closed")
        guard.start()
        self.addCleanup(guard.stop)

    def install(self, full=False):
        self.c.install(self.gid, full, report=lambda msg: None)

    def test_decky_cover_thumbnail(self):
        from homearcade.decky import catalog

        self.assertFalse(catalog(self.c)["games"][0]["hasCover"])
        Image.new("RGB", (600, 900), "navy").save(self.source / "box.png")
        response = self.admin.post(f"/edit/{self.gid}", data=dict(self.form, cover="box.png"))
        self.assertEqual(response.status_code, 302)
        game, = catalog(self.c)["games"]
        self.assertTrue(game["hasCover"])
        response = self.admin.get(f"/artwork/{game['id']}?size=thumb&v={game['revision']}")
        self.assertEqual(response.mimetype, "image/webp")
        with Image.open(io.BytesIO(response.data)) as image:
            self.assertEqual(image.size, (120, 180))
        response.close()

    def test_library_storage(self):
        from homearcade.server import storage

        sizes = {"total": 4 * 10**12, "used": 10**12, "free": 10**12}
        with patch("homearcade.server.shutil.disk_usage") as usage:
            usage.return_value = type("Usage", (), sizes)
            # Two folders on one disk share an entry, and reserved space counts as used.
            (disk,) = storage([self.source, self.source.parent])
            page = self.admin.get("/").get_data(as_text=True)
            usage.return_value.free = 10**11
            self.assertEqual(storage([self.source])[0]["level"], "full")
            usage.side_effect = OSError
            self.assertEqual(self.admin.get("/").status_code, 200)
        self.assertEqual(disk["folders"], [str(self.source), str(self.source.parent)])
        self.assertEqual((disk["used"], disk["percent"], disk["level"]), ("3.0 TB", 75.0, ""))
        self.assertIn("1.0 TB free", page)
        self.assertIn("3.0 TB used of 4.0 TB", page)
        self.assertIn("width:75.0%", page)

    def test_export_published_catalog(self):
        response = self.admin.get("/settings/catalog.json")
        self.assertEqual(response.mimetype, "application/json")
        self.assertIn("homearcade-catalog.json", response.headers["Content-Disposition"])
        self.assertNotIn(b"test-key", response.data)
        exported = response.get_json()
        self.assertEqual(exported["schema_version"], 1)
        game, = exported["games"]
        root = Path(exported["library_roots"][game["root"]])
        self.assertTrue((root / game["folder"]).samefile(self.source))
        manifest = self.c.api("GET", f"/api/{self.gid}/manifest").json()
        self.assertEqual(game.pop("files"), manifest["files"])
        self.assertEqual(game, manifest["game"])
        self.assertEqual(self.admin.post("/remove/" + self.gid, data={"csrf": self.csrf}).status_code, 302)
        self.assertEqual(self.admin.get("/settings/catalog.json").get_json()["games"], [])

    def test_install_patch_full_and_rollback(self):
        # Resume a partial transfer, preserve a pre-existing unrelated Steam entry.
        source = self.source / "Game.exe"
        cache = self.state / "download"
        cache.mkdir()
        (cache / (digest(source) + ".part")).write_bytes(source.read_bytes()[:5])
        dest = self.profile / "shortcuts.vdf"
        dest.write_bytes(
            vdf.binary_dumps({"shortcuts": {"0": {"AppName": "Existing"}}})
        )
        with patch.object(self.c, "api", wraps=self.c.api) as api:
            self.install()
            self.assertTrue(
                any(
                    c.kwargs.get("headers", {}).get("Range") == "bytes=5-"
                    for c in api.call_args_list
                )
            )
        self.assertEqual((self.dest / "Game.exe").read_bytes(), source.read_bytes())
        self.assertEqual(len(vdf.binary_loads(dest.read_bytes())["shortcuts"]), 2)
        self.assertEqual(len(list((self.profile / "grid").glob("*.png"))), 5)
        source.write_bytes(b"second version")
        self.form["version"] = "2"
        self.assertEqual(
            self.admin.post("/edit/" + self.gid, data=self.form).status_code, 302
        )
        with patch.object(self.c, "download", wraps=self.c.download) as downloads:
            self.install()
            self.assertEqual(
                [c.args[1] for c in downloads.call_args_list], ["Game.exe"]
            )
        with patch.object(self.c, "download", wraps=self.c.download) as downloads:
            self.install(full=True)
            self.assertEqual(downloads.call_count, 2)
        source.write_bytes(b"unpublished edits")
        with self.assertRaisesRegex(ValueError, "Integrity"):
            self.install(full=True)
        self.assertEqual((self.dest / "Game.exe").read_bytes(), b"second version")

    def test_install_duplicate_content_and_copy_fallback(self):
        import errno
        import os

        data = (self.source / "Game.exe").read_bytes()
        (self.source / "Twin.dat").write_bytes(data)
        self.assertEqual(self.admin.post("/edit/" + self.gid, data=self.form).status_code, 302)
        link = os.link
        copied = []

        def link_or_cross_device(part, destination):
            if destination.name == "sound.dat":
                copied.append(destination.name)
                raise OSError(errno.EXDEV, "Different filesystems")
            return link(part, destination)

        with patch("homearcade.client.os.link", link_or_cross_device):
            self.install()
        self.assertEqual(copied, ["sound.dat"])
        (self.dest / "Twin.dat").write_bytes(b"changed")
        self.assertEqual((self.dest / "Game.exe").read_bytes(), data)
        self.assertEqual((self.dest / "sound.dat").read_bytes(), b"sound")

    def test_small_file_batches_verify_and_retry(self):
        for i in range(180):
            (self.source / f"{i}.dat").write_bytes(str(i).encode())
        self.admin.post("/edit/" + self.gid, data=self.form)
        (self.source / "99.dat").write_bytes(b"XX")
        with self.assertRaisesRegex(ValueError, "Integrity"):
            self.install()
        self.assertFalse(self.dest.exists())
        (self.source / "99.dat").write_bytes(b"99")
        self.install()
        for i in range(180):
            self.assertEqual((self.dest / f"{i}.dat").read_bytes(), str(i).encode())

    def test_public_documents_discovery_and_snapshot(self):
        from homearcade.sync import anchors, capture, directories, locations

        rule = "PUBLICDOCUMENTS/Steam/RUNE/2713000/remote"
        game = dict(name="Resonance", saves=[], exe="bin/Game.exe", steam_appid=2713000)
        self.assertIn(rule, locations(game))
        game.pop("steam_appid")
        (self.source / "bin").mkdir()
        (self.source / "bin/steam_appid.txt").write_text("2713000\n")
        self.assertIn(rule, locations(game, self.source))
        roots = anchors(self.state, self.source)
        public = self.root / "Public" / "Documents"
        roots["PUBLICDOCUMENTS"] = public
        save = public / "steam" / "rune" / "2713000" / "remote"
        save.mkdir(parents=True)
        (save / "slot").write_bytes(b"progress")
        with patch("homearcade.sync.anchors", return_value=roots):
            dirs = directories(game, self.state, self.source)
            entries = capture(dirs, self.root / "snapshot.zip")
        self.assertIn(rule + "/slot", entries)
        game["saves"] = ["GAME/custom"]
        self.assertEqual(locations(game, self.source), ["GAME/custom"])

    def test_device_settings_stay_on_their_device(self):
        import zipfile
        from homearcade.sync import apply_snapshot, capture, device_only

        for key in (
            "GFXSettings.Cronos-Win64-Shipping.xml",
            "1/EnhancedInputUserSettings.sav",
            "1/InputRebinding.sav",
            "remote/settings",
            "remote/inputprofile",
            ".stfolder/x.txt",
            "1/UcaSave.sync-conflict-20261211-192350-Q5AGHMV.sav",
        ):
            self.assertTrue(device_only("LOCALAPPDATA/Cronos/" + key), key)
        for key in ("1/SaveGameData_0.sav", "1/PlayerProfile.sav", "remote/slot00"):
            self.assertFalse(device_only("LOCALAPPDATA/Cronos/" + key), key)
        root = self.root / "saves"
        (root / "1").mkdir(parents=True)
        (root / "1/Save.sav").write_bytes(b"progress")
        (root / "GFXSettings.xml").write_bytes(b"deck")
        dirs = {"GAME/saves": root}
        entries = capture(dirs, self.root / "snapshot.zip")
        self.assertEqual(list(entries), ["GAME/saves/1/Save.sav"])
        # An older version's snapshot holds another device's settings: they are not applied,
        # and the local ones are not deleted.
        old = self.root / "old.zip"
        with zipfile.ZipFile(old, "w") as z:
            z.writestr("GAME/saves/1/Save.sav", b"newer")
            z.writestr("GAME/saves/GFXSettings.xml", b"pc")
        apply_snapshot(old, dirs, {**entries, "GAME/saves/Input.sav": "x"})
        self.assertEqual((root / "1/Save.sav").read_bytes(), b"newer")
        self.assertEqual((root / "GFXSettings.xml").read_bytes(), b"deck")

    def test_corrupt_partial_install_retries_cleanly(self):
        cache = self.state / "download"
        cache.mkdir()
        part = cache / (digest(self.source / "Game.exe") + ".part")
        part.write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError, "Integrity"):
            self.install()
        self.assertFalse(part.exists())
        self.assertFalse(self.dest.exists())
        self.install()
        self.assertEqual((self.dest / "Game.exe").read_bytes(), b"sample executable")

    def test_download_progress_during_resumed_patch(self):
        self.install()
        source = self.source / "Game.exe"
        block = b"x" * 1024**2
        source.write_bytes(block * 4)
        self.assertEqual(self.admin.post("/edit/" + self.gid, data=self.form).status_code, 302)
        cache = self.state / "download"
        cache.mkdir()
        (cache / (digest(source) + ".part")).write_bytes(block)
        progress = []
        self.c.install(self.gid, progress=progress.append)
        self.assertEqual(progress, [0, 25, 50, 75, 100, -1])

    def test_offline_conflict_restore_and_uninstall(self):
        self.install()
        save = self.dest / "Saves/slot.sav"
        save.parent.mkdir()
        save.write_bytes(b"start")
        self.c.sync(self.gid)
        base = read_json(self.state / "sync.json")["base"]
        save.write_bytes(b"offline")
        with (
            patch.object(self.c, "api", side_effect=requests.ConnectionError),
            self.assertRaises(requests.ConnectionError),
        ):
            self.c.sync(self.gid)
        prefix = f"/api/{self.gid}"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("GAME/Saves/slot.sav", b"other device")
        self.c.api(
            "POST", prefix + "/snapshot", params={"parent": base}, data=buf.getvalue()
        )
        self.c.sync(self.gid)
        self.assertEqual(save.read_bytes(), b"other device")
        history = self.admin.get("/edit/" + self.gid)
        self.assertIn(b"Conflict copy", history.data)
        self.admin.post(f"/restore/{self.gid}/3", data={"csrf": self.csrf})
        self.c.sync(self.gid)
        self.assertEqual(save.read_bytes(), b"offline")
        self.c.uninstall(self.gid)
        self.assertFalse(self.dest.exists())
        self.assertEqual(
            vdf.binary_loads((self.profile / "shortcuts.vdf").read_bytes())[
                "shortcuts"
            ],
            {},
        )
        self.install()
        self.c.sync(self.gid)
        self.assertEqual(save.read_bytes(), b"offline")

    def test_upload_bloodborne_saves(self):
        # The game's own ID differs from the one it saves under.
        keys = b"INSTALL_DIR_SAVEDATA\0TITLE_ID\0"
        values = b"CUSA00207\0\0\0CUSA03173\0\0\0"
        sfo = struct.pack("<4s4I", b"\0PSF", 0x101, 52, 52 + len(keys), 2)
        sfo += struct.pack("<HHIII", 0, 0x204, 10, 12, 0)
        sfo += struct.pack("<HHIII", 21, 0x204, 10, 12, 12) + keys + values
        game = self.source.parent / "CUSA03173"
        (game / "sce_sys").mkdir(parents=True)
        (game / "eboot.bin").write_bytes(b"game")
        (game / "sce_sys/param.sfo").write_bytes(sfo)
        form = {**self.form, "name": "Bloodborne", "folder": "CUSA03173", "exe": "",
                "saves": "", "runtime": "lantern"}
        self.assertEqual(self.admin.post("/edit/", data=form).status_code, 302)
        g = next(g for g in self.c.api("GET", "/api/games").json() if g["name"] == "Bloodborne")
        state, dest = self.root / "state", self.root / "bloodborne"
        state.mkdir()

        def upload(gid=g["id"], csrf=self.csrf, **files):
            return self.admin.post(
                f"/history/{gid}/upload",
                data={"csrf": csrf, "saves": [
                    (io.BytesIO(data), name) for name, data in files.items()
                ]},
                follow_redirects=True,
            )

        def head():
            return self.c.api("GET", f"/api/{g['id']}/head").json()

        # Nothing is stored when the saves are missing, incomplete or ambiguous.
        base = "savedata/1/CUSA00207/SPRJ0005"
        self.assertIn(b"No Bloodborne saves found", upload(**{base + "/userdata0000": b"x"}).data)
        two = {base + "/userdata0010": b"x", "savedata/2/CUSA00207/SPRJ0005/userdata0010": b"y"}
        self.assertIn(b"more than one set", upload(**two).data)
        self.assertEqual(head(), 0)
        self.assertEqual(upload(gid=self.gid, **{base + "/userdata0010": b"x"}).status_code, 404)
        self.assertEqual(upload(csrf="wrong", **{base + "/userdata0010": b"x"}).status_code, 403)

        # This device already has a different save, which must survive as a conflict copy.
        target = dest / ".homearcade/user/savedata/1/CUSA00207"
        (target / "SPRJ0005").mkdir(parents=True)
        (target / "SPRJ0005/userdata0010").write_bytes(b"new game")
        page = upload(**{
            base + "/userdata0000": b"hunter",
            base + "/userdata0010": b"slots",
            base + ".sce_sys/param.bin": b"details",
            "savedata/other.log": b"ignored",
        })
        self.assertIn(b"Added 3 save files", page.data)
        first = head()
        synchronize(self.c.api, state, dest, g)
        self.assertEqual((target / "SPRJ0005/userdata0000").read_bytes(), b"hunter")
        self.assertEqual((target / "SPRJ0005/userdata0010").read_bytes(), b"slots")
        self.assertEqual((target / "SPRJ0005.sce_sys/param.bin").read_bytes(), b"details")
        self.assertEqual(head(), first)
        self.assertIn(b"Conflict copy", self.admin.get("/edit/" + g["id"]).data)

        # The save folder alone works too, and replaces the save on a device that has synced.
        upload(**{"SPRJ0005/userdata0010": b"later"})
        synchronize(self.c.api, state, dest, g)
        self.assertEqual((target / "SPRJ0005/userdata0010").read_bytes(), b"later")
        self.assertIn(f"Restore #{first}".encode(), self.admin.get("/edit/" + g["id"]).data)

    def test_server_keeps_runtime_copies(self):
        store = self.http.app.extensions["runtimes"]
        content = b"runtime release" * 1000
        sha = hashlib.sha256(content).hexdigest()
        url = "https://example.invalid/runtime"
        cache = self.root / "runtime-cache"

        def official(*args, **kwargs):
            response = requests.Response()
            response.status_code = 200
            response.raw = io.BytesIO(content)
            return response

        def fetch():
            return runtimes.artifact(cache, url, sha, lambda _: None, self.c.api)

        lantern = {"runtime": "lantern", "engine": {"version": "1.0.0", "assets": {"linux": [url, sha]}}}
        # Nothing is fetched for a library with no such games.
        with patch.object(runtimes.requests, "get", side_effect=AssertionError):
            store.fill()
        self.assertFalse(store.complete(lantern))
        # A client falls back to the official download if the server has no copy.
        with patch.object(runtimes.requests, "get", side_effect=official) as get:
            self.assertEqual(fetch().read_bytes(), content)
            get.assert_called_once()
        store.games = lambda: [lantern]
        with patch.object(runtimes, "latest_lantern", side_effect=requests.ConnectionError):
            with patch.object(runtimes.requests, "get", side_effect=requests.ConnectionError):
                store.fill()
            self.assertFalse(store.complete(lantern))
            with patch.object(runtimes.requests, "get", side_effect=official):
                store.fill()
            self.assertTrue(store.complete(lantern))
        # The server's copy is enough once the official one has gone, including to resume.
        with patch.object(runtimes.requests, "get", side_effect=AssertionError):
            (cache / sha).unlink()
            self.assertEqual(fetch().read_bytes(), content)
            (cache / sha).unlink()
            (cache / (sha + ".part")).write_bytes(content[:100])
            self.assertEqual(fetch().read_bytes(), content)
        # A damaged copy is refused, and the official download is used instead.
        (store.folder / sha).write_bytes(b"damaged")
        (cache / sha).unlink()
        with patch.object(runtimes.requests, "get", side_effect=official):
            self.assertEqual(fetch().read_bytes(), content)
        other = self.http.app.test_client()
        self.assertEqual(other.get("/api/runtimes/" + sha).status_code, 401)

    def test_artwork_for_a_game_that_is_not_on_steam(self):
        def png(size):
            buf = io.BytesIO()
            Image.new("RGB", size, "navy").save(buf, "PNG")
            return buf.getvalue()

        (self.source / "sce_sys").mkdir()
        (self.source / "eboot.bin").write_bytes(b"game")
        (self.source / "sce_sys/pic1.png").write_bytes(png((192, 108)))
        (self.source / "sce_sys/icon0.png").write_bytes(png((51, 51)))
        name = "0" * 32
        page = (
            "<title>Tom &amp; Co - SteamGridDB</title>"
            f'<meta content="https://cdn2.steamgriddb.com/thumb/{name}.jpg">'
        )

        def get(url, **kwargs):
            response = requests.Response()
            body = {
                "https://www.steamgriddb.com/game/77": page.encode(),
                "https://store.steampowered.com/api/storesearch/": b'{"items": []}',
                # The full cover is a JPEG here, so the PNG address must be tried and skipped.
                f"https://cdn2.steamgriddb.com/grid/{name}.jpg": png((60, 90)),
            }.get(url)
            response.status_code = 200 if body else 404
            response.raw = io.BytesIO(body or b"")
            return response

        with patch("homearcade.metadata.requests.get", side_effect=get):
            found = self.admin.get(
                "/editor/search", query_string={"q": "https://www.steamgriddb.com/game/77"}
            ).json
            self.assertEqual(found, [{"grid": 77, "name": "Tom & Co"}])
            imported = self.admin.post("/editor/import/grid/77", data={"csrf": self.csrf}).json
        self.assertEqual(imported["name"], "Tom & Co")
        self.assertEqual(list(imported["art"]), ["cover"])
        self.form.update(runtime="lantern", exe="", saves="", selection=imported["selection"])
        self.assertEqual(self.admin.post("/edit/" + self.gid, data=self.form).status_code, 302)
        g = self.c.api("GET", "/api/games").json()[0]
        self.assertNotIn("steam_appid", g)
        self.assertEqual(g["art"]["banner"], "sce_sys/pic1.png")
        self.assertEqual(g["art"]["icon"], "sce_sys/icon0.png")
        self.assertTrue(g["art"]["cover"].endswith(imported["art"]["cover"]))
        self.assertEqual(self.admin.get("/artwork/" + self.gid).status_code, 200)
        self.assertIn(b"Artwork from SteamGridDB", self.admin.get("/edit/" + self.gid).data)

    def test_choose_lantern_version(self):
        (self.source / "eboot.bin").write_bytes(b"game")
        self.form.update(runtime="lantern", exe="", saves="")
        page = "/edit/" + self.gid
        self.assertEqual(self.admin.post(page, data=self.form).status_code, 302)
        store = self.http.app.extensions["runtimes"]

        def release(version, entry="lantern.sh"):
            """Build a release in both formats and a stand-in for GitHub that serves it."""
            files = {}
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr("BloodbornePC\\engine\\out\\bb-start.exe", version)
            files["win64.zip"] = buf.getvalue()
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                info = tarfile.TarInfo("LanternEngine/" + entry)
                info.size, info.mode = len(version), 0o755
                tar.addfile(info, io.BytesIO(version.encode()))
            files["linux-x64.tar.gz"] = buf.getvalue()
            base = f"{runtimes.LANTERN_RELEASES}v{version}/LanternEngine-v{version}-"
            listing = {"tag_name": "v" + version, "assets": [
                {"name": f"LanternEngine-v{version}-{suffix}", "browser_download_url": base + suffix,
                 "digest": "sha256:" + hashlib.sha256(data).hexdigest()}
                for suffix, data in files.items()
            ]}

            def get(url, **kwargs):
                response = requests.Response()
                response.status_code = 200
                response.raw = io.BytesIO(
                    json.dumps(listing).encode() if "api.github.com" in url
                    else files[url.removeprefix(base)]
                )
                return response
            return patch.object(runtimes.requests, "get", side_effect=get)

        def choose(version):
            return self.admin.post("/engine/" + self.gid, data={"csrf": self.csrf, "version": version},
                                   follow_redirects=True)

        def installed():
            return (self.dest / ".homearcade/lantern/lantern.sh").read_text()

        self.assertEqual(choose("0.10.0").status_code, 400)
        with release("0.10.0"):
            store.latest = runtimes.latest_lantern()
            self.assertIn(b"0.10.0 is available", self.admin.get(page).data)
            self.assertIn(b"Now using Lantern Engine 0.10.0", choose("0.10.0").data)
        self.assertNotIn(b"is available", self.admin.get(page).data)
        with (
            patch.object(runtimes, "native_system", return_value="linux"),
            patch.object(runtimes.requests, "get", side_effect=AssertionError),
        ):
            self.install()
            self.assertEqual(installed(), "0.10.0")
            save = self.dest / ".homearcade/user/savedata/1/slot"
            save.parent.mkdir(parents=True)
            save.write_bytes(b"hunter")
            with release("0.11.0"):
                store.latest = runtimes.latest_lantern()
                choose("0.11.0")
            self.install()
            self.assertEqual(installed(), "0.11.0")
            # Publishing again keeps the version, and going back needs no download.
            self.admin.post(page, data=self.form)
            self.assertIn(b"Version 0.11.0", self.admin.get(page).data)
            choose("0.10.0")
            self.install()
            self.assertEqual(installed(), "0.10.0")
            self.assertEqual(save.read_bytes(), b"hunter")
        # A release that Home Arcade could not start is refused, and the game is left alone.
        with release("0.12.0", entry="renamed.sh"):
            store.latest = runtimes.latest_lantern()
            self.assertIn(b"packaged differently", choose("0.12.0").data)
        self.assertIn(b"Version 0.10.0", self.admin.get(page).data)

    def test_lantern_resolution_on_decky(self):
        archive = self.root / "lantern.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            for name, data in {
                "lantern.sh": b"",
                "engine/lantern.default.ini": b"upscaler=fsr\noutput_res=1920x1080\nfullscreen=1\n",
            }.items():
                info = tarfile.TarInfo("LanternEngine/" + name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        settings = self.dest / ".homearcade/lantern.ini"
        self.dest.mkdir(parents=True)

        def install(handheld):
            with (
                patch.object(runtimes, "native_system", return_value="linux"),
                patch.object(runtimes, "artifact", return_value=archive),
            ):
                runtimes.install({"runtime": "lantern"}, self.dest, self.state, self.root,
                                 lambda message: None, handheld=handheld)

        install(False)
        self.assertFalse(settings.exists())
        install(True)
        self.assertEqual(settings.read_text(), "upscaler=fsr\noutput_res=1920x1200\nfullscreen=1\n")
        # An update keeps what the player chose.
        settings.write_text("output_res=1280x720\n")
        install(True)
        self.assertEqual(settings.read_text(), "output_res=1280x720\n")

    def test_choose_save_folder(self):
        from homearcade.sync import anchors, locations, rule_for

        game = {"name": "Cronos: The New Dawn", "saves": [], "exe": "bin/Cronos-Win64-Shipping.exe"}
        self.assertIn("LOCALAPPDATA/Cronos/Saved/SaveGames", locations(game))

        self.install()
        installed = self.state / "installed.json"
        revision = read_json(installed)["game"]["revision"]
        roots = anchors(self.state, self.dest)
        # On Windows the real LOCALAPPDATA contains this test's temporary folder.
        roots = {name: path if name == "GAME" else self.root / name for name, path in roots.items()}
        chosen = roots["LOCALLOW"] / "Studio/Game"
        with patch("homearcade.sync.anchors", return_value=roots):
            self.assertEqual(rule_for(chosen, self.state, self.dest), "LOCALLOW/Studio/Game")
            self.assertEqual(rule_for(self.dest / "Data", self.state, self.dest), "GAME/Data")
            with self.assertRaisesRegex(ValueError, "shared by many"):
                rule_for(roots["LOCALLOW"], self.state, self.dest)
            with self.assertRaisesRegex(ValueError, "Other devices"):
                rule_for(self.root, self.state, self.dest)
        for bad in (["NOWHERE/x"], ["GAME/../x"], ["GAME"], [5], "GAME/x"):
            with self.assertRaises(requests.HTTPError):
                self.c.api("POST", f"/api/{self.gid}/saves", json=bad)

        # Another device synced under the old rules, and has its own file in the new folder.
        first, second = self.dest / "Progress/slot", self.dest / "Saves/old"
        for path in (first, second):
            path.parent.mkdir()
        first.write_bytes(b"first device")
        second.write_bytes(b"under the old rule")
        self.c.sync(self.gid)
        before = (self.state / "sync.json").read_bytes()
        self.c.set_saves(self.gid, ["GAME/Saves", "GAME/Progress"])
        game = read_json(installed)["game"]
        self.assertEqual(game["saves"], ["GAME/Saves", "GAME/Progress"])
        # No update is offered, as the game files are the same.
        self.assertEqual(game["revision"], revision)
        self.assertEqual(self.c.api("GET", "/api/games").json()[0]["revision"], revision)
        head = self.c.api("GET", f"/api/{self.gid}/head").json()

        def as_second_device(content):
            local = read_json(installed)
            local["game"]["saves"] = ["GAME/Saves"]
            client.write_json(installed, local)
            (self.state / "sync.json").write_bytes(before)
            first.unlink(missing_ok=True)
            if content:
                first.write_bytes(content)
            self.c.sync(self.gid)
            self.assertEqual(first.read_bytes(), b"first device")
            self.assertEqual(second.read_bytes(), b"under the old rule")
            self.assertEqual(self.c.api("GET", f"/api/{self.gid}/head").json(), head)
            return "conflict" in read_json(self.state / "sync.json")

        self.assertFalse(as_second_device(None))
        self.assertTrue(as_second_device(b"second device"))

        # A snapshot from a client that doesn't know the rule must not delete its saves.
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("GAME/Saves/old", b"newer")
        self.c.api("POST", f"/api/{self.gid}/snapshot", params={"parent": head}, data=buf.getvalue())
        self.c.sync(self.gid)
        self.assertEqual(first.read_bytes(), b"first device")
        self.assertEqual(second.read_bytes(), b"newer")

        # Narrowing the rules leaves files on this device and uploads nothing.
        head = self.c.api("GET", f"/api/{self.gid}/head").json()
        self.c.set_saves(self.gid, ["GAME/Progress"])
        self.assertTrue(second.exists())
        self.assertEqual(self.c.api("GET", f"/api/{self.gid}/head").json(), head)

    def test_sync_status(self):
        from homearcade.sync import record_launch, sync_status, sync_summary

        self.install()
        game = read_json(self.state / "installed.json")["game"]

        def check(level, text):
            status = sync_status(self.state, self.dest, game)
            self.assertEqual(status["level"], level, status)
            self.assertIn(text, status["text"])
            return status

        def other_device(content):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr("GAME/Saves/slot", content)
            head = self.c.api("GET", f"/api/{self.gid}/head").json()
            self.c.api("POST", f"/api/{self.gid}/snapshot", params={"parent": head}, data=buf.getvalue())

        check("amber", "Not synced yet")
        self.c.sync(self.gid)
        check("amber", "no launch through Home Arcade recorded")
        record_launch(self.state)
        check("amber", "last launched through Home Arcade just now")
        save = self.dest / "Saves/slot"
        save.parent.mkdir()
        save.write_bytes(b"one")
        check("amber", "Changed")
        self.c.sync(self.gid)
        green = check("green", "Synced just now")
        self.assertEqual(sync_summary([green], True)["level"], "green")
        self.assertEqual(sync_summary([green], False)["level"], "amber")
        self.assertEqual(sync_summary([], True)["level"], "off")

        save.write_bytes(b"offline")
        with patch.object(self.c, "api", side_effect=requests.ConnectionError):
            with self.assertRaises(requests.ConnectionError):
                self.c.sync(self.gid)
        check("amber", "Waiting to upload")
        self.c.sync(self.gid)
        check("green", "Synced")
        with patch.object(self.c, "api", side_effect=requests.HTTPError("403 Forbidden")):
            with self.assertRaises(requests.HTTPError):
                self.c.sync(self.gid)
        self.assertEqual(sync_summary([green, check("red", "403 Forbidden")], True)["level"], "red")

        other_device(b"elsewhere")
        save.write_bytes(b"local progress")
        self.c.sync(self.gid)
        self.assertEqual(save.read_bytes(), b"elsewhere")
        check("amber", "Conflict")
        # Another sync with nothing new must not hide the conflict.
        self.c.sync(self.gid)
        check("amber", "Conflict")
        save.write_bytes(b"played on")
        self.c.sync(self.gid)
        check("green", "Synced")

        # A reinstall uploads the surviving save again, which is not a real conflict.
        (self.state / "sync.json").unlink()
        self.c.sync(self.gid)
        check("green", "Synced")
        (self.state / "sync.json").write_text("damaged")
        check("red", "Sync failed")

    def test_uninstall_only_hashes_files_changed_since_install(self):
        self.install()
        # Same size, so only the timestamp and checksum reveal the change.
        (self.dest / "sound.dat").write_bytes(b"SOUND")
        os.utime(self.dest / "sound.dat", ns=(1, 1))
        hashed = []

        def track(path):
            hashed.append(path.name)
            return digest(path)

        with patch.object(client, "digest", side_effect=track):
            self.c.uninstall(self.gid)
        self.assertEqual(hashed, ["sound.dat"])
        retained, = self.dest.parent.glob(self.gid + ".uninstalled-*/files")
        self.assertEqual([p.name for p in retained.iterdir()], ["sound.dat"])

    def test_uninstall_verifies_installs_without_timestamps(self):
        self.install()
        record = read_json(self.state / "installed.json")
        del record["mtimes"]
        client.write_json(self.state / "installed.json", record)
        (self.dest / "sound.dat").write_bytes(b"SOUND")
        self.c.uninstall(self.gid)
        retained, = self.dest.parent.glob(self.gid + ".uninstalled-*/files")
        self.assertEqual([p.name for p in retained.iterdir()], ["sound.dat"])

    def test_uninstall_retains_unrecognized_saves_and_reconciles_profile_on_reinstall(self):
        from homearcade.sync import directories

        self.form["saves"] = "LOCALAPPDATA/TestGame"
        self.admin.post("/edit/" + self.gid, data=self.form)
        with patch.dict("os.environ", LOCALAPPDATA=str(self.root / "profile")):
            self.install()
            game = read_json(self.state / "installed.json")["game"]
            profile = directories(game, self.state, self.dest)["LOCALAPPDATA/TestGame"]
            profile.mkdir(parents=True)
            slot = profile / "slot"
            slot.write_bytes(b"first session")
            self.c.sync(self.gid)
            base = read_json(self.state / "sync.json")["base"]
            (self.dest / "unrecognized.slot").write_bytes(b"untracked")
            (self.dest / "sound.dat").write_bytes(b"modified")
            with patch.object(self.c, "api", side_effect=requests.ConnectionError):
                with self.assertRaises(requests.ConnectionError):
                    self.c.uninstall(self.gid)
            self.assertTrue(self.dest.exists())
            self.c.uninstall(self.gid)
            retained, = self.dest.parent.glob(self.gid + ".uninstalled-*/files")
            self.assertEqual((retained / "unrecognized.slot").read_bytes(), b"untracked")
            self.assertEqual((retained / "sound.dat").read_bytes(), b"modified")
            self.assertFalse((retained / "Game.exe").exists())
            self.assertEqual(slot.read_bytes(), b"first session")

            slot.write_bytes(b"local progress while uninstalled")
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr("LOCALAPPDATA/TestGame/slot", b"newer server progress")
            self.c.api("POST", f"/api/{self.gid}/snapshot", params={"parent": base}, data=buf.getvalue())
            self.install()
            self.c.sync(self.gid)
            self.assertEqual(slot.read_bytes(), b"newer server progress")
            self.assertIn(b"Conflict copy", self.admin.get("/edit/" + self.gid).data)
            with self.admin.get(f"/history/{self.gid}/3") as response:
                with zipfile.ZipFile(io.BytesIO(response.data)) as z:
                    self.assertEqual(z.read("LOCALAPPDATA/TestGame/slot"), b"local progress while uninstalled")

    def test_editor_resolves_steam_app_links(self):
        for link in (
            "https://steamdb.info/app/3265700/info/",
            "store.steampowered.com/app/3265700/Vampire_Crawlers/",
            "https://www.steamgriddb.com/steam/3265700",
        ):
            with self.subTest(link=link):
                self.assertEqual(
                    self.admin.get("/editor/search", query_string={"q": link}).json,
                    [{"id": 3265700}],
                )
        self.assertEqual(
            self.admin.get(
                "/editor/search", query_string={"q": "https://steamdb.info/charts/"}
            ).status_code,
            400,
        )

    def test_editor_browses_library_and_publishes_cached_art(self):
        browse = "/editor/files"
        self.assertEqual(
            self.admin.get(browse + "?root=0").json,
            [{"name": "Example", "directory": True}],
        )
        self.assertEqual(
            self.admin.get(browse + "?root=0&path=Example").json,
            [{"name": "Game.exe", "directory": False}],
        )
        for query in ("root=-1", "root=0&path=../server"):
            self.assertEqual(self.admin.get(browse + "?" + query).status_code, 400)
        self.assertEqual(self.admin.post("/editor/import/620").status_code, 403)
        cache = self.root / "server/steam-artwork"
        cache.mkdir()
        image = b"cached fixture"
        filename = hashlib.sha256(image).hexdigest() + ".png"
        (cache / filename).write_bytes(image)
        selection = "a" * 64
        (cache / (selection + ".json")).write_text(
            json.dumps({"id": 620, "art": {"cover": filename}})
        )
        self.form.update(selection=selection)
        edit = "/edit/" + self.gid
        self.assertEqual(self.admin.post(edit, data=self.form).status_code, 302)
        manifest = self.c.api("GET", f"/api/{self.gid}/manifest").json()
        path = manifest["game"]["art"]["cover"]
        self.assertEqual(manifest["files"][path], [len(image), filename[:-4]])
        self.assertEqual(
            self.c.api("GET", f"/api/{self.gid}/files/{path}").content, image
        )
        self.assertFalse((self.source / path).exists())
        self.assertEqual(self.admin.get(edit).status_code, 200)
        self.form.update(selection="")
        self.assertEqual(self.admin.post(edit, data=self.form).status_code, 302)
        self.assertNotIn(
            path, self.c.api("GET", f"/api/{self.gid}/manifest").json()["files"]
        )

    def test_boundaries(self):
        self.assertEqual(self.admin.get("/api/games").status_code, 401)
        self.assertEqual(self.admin.post("/remove/" + self.gid).status_code, 403)
        self.assertEqual(
            self.admin.post(
                "/edit/", data={**self.form, "folder": "../server"}
            ).status_code,
            400,
        )

    def test_launch_sync_and_installer_failure(self):
        self.install()
        game = self.c.api("GET", "/api/games").json()[0]
        save = self.dest / "Saves/slot"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("GAME/Saves/slot", b"remote progress")
        route = f"/api/{self.gid}/snapshot"
        upload = self.c.api(
            "POST", route, params={"parent": 0}, data=buf.getvalue()
        ).json()
        self.assertEqual(
            upload,
            self.c.api("POST", route, params={"parent": 0}, data=buf.getvalue()).json(),
        )

        def simulated_game(config, state, folder, exe, args):
            self.assertEqual(save.read_bytes(), b"remote progress")
            save.write_bytes(b"next checkpoint")
            return 0

        with patch("homearcade.steam.run_exe", side_effect=simulated_game):
            self.assertEqual(self.c.play(self.gid), 0)
        head = self.c.api("GET", f"/api/{self.gid}/head").json()
        archive = self.admin.get(f"/history/{self.gid}/{head}")
        with zipfile.ZipFile(io.BytesIO(archive.data)) as z:
            self.assertEqual(z.read("GAME/Saves/slot"), b"next checkpoint")
        archive.close()
        self.form["prerequisites"] = '[{"exe":"Game.exe","args":["/install"]}]'
        self.admin.post("/edit/" + self.gid, data=self.form)
        with (
            patch("homearcade.steam.run_exe", return_value=1) as run,
            self.assertRaisesRegex(RuntimeError, "Prerequisite"),
        ):
            self.install()
        self.assertEqual(run.call_args.args[-1], ["/install"])
        self.assertEqual(
            read_json(self.state / "installed.json")["game"]["revision"],
            game["revision"],
        )
        self.assertEqual(save.read_bytes(), b"next checkpoint")

    def test_steam_launch_command_preserves_arguments_working_directory_and_saves(self):
        import sys

        sub = self.source / "Nested Folder"
        sub.mkdir()
        (sub / "Game.exe").write_bytes(b"fixture")
        self.form.update(exe="Nested Folder/Game.exe", args=json.dumps(["two words"]))
        self.assertEqual(
            self.admin.post("/edit/" + self.gid, data=self.form).status_code, 302
        )
        self.install()
        program = (
            "import sys; from pathlib import Path; assert Path('Game.exe').is_file(); "
            "p=Path('../Saves/slot'); p.parent.mkdir(exist_ok=True); p.write_text(sys.argv[1])"
        )
        self.assertEqual(self.c.play(self.gid, [sys.executable, "-c", program]), 0)
        self.assertEqual((self.dest / "Saves/slot").read_text(), "two words")
        head = self.c.api("GET", f"/api/{self.gid}/head").json()
        snapshot = self.c.api("GET", f"/api/{self.gid}/snapshot/{head}")
        with zipfile.ZipFile(io.BytesIO(snapshot.content)) as save:
            self.assertEqual(save.read("GAME/Saves/slot"), b"two words")

    def test_publish_archives_from_upload_and_server(self):
        for ext in ("zip", "tar.gz", "rar", "RAR"):
            name = "Upload.RAR" if ext == "RAR" else "Bundle." + ext
            path = self.source.parent / name
            program = "Nested Game/bin/My Game.exe"
            if ext.lower() == "rar":
                path.write_bytes((Path(__file__).parent / "fixtures/bundle.rar").read_bytes())
                listing = self.admin.get("/editor/files", query_string={"root": 0, "source": "archives"})
                self.assertIn({"name": name, "directory": False}, listing.json)
            if ext == "zip":
                with zipfile.ZipFile(path, "w") as archive:
                    archive.writestr(program, b"game")
            if ext in ("zip", "RAR"):
                content = path.read_bytes()
                token = ""
                for offset in range(0, len(content), 64):
                    response = self.admin.post(
                        "/editor/archive/upload",
                        data={
                            "csrf": self.csrf,
                            "offset": str(offset),
                            "token": token,
                            "filename": name,
                            "chunk": (
                                io.BytesIO(content[offset : offset + 64]),
                                "part",
                            ),
                        },
                    )
                    self.assertEqual(response.status_code, 200)
                    token = response.json["token"]
                selected = "upload:" + token
            elif ext == "rar":
                selected = "server:" + name
            else:
                with tarfile.open(path, "w:gz") as archive:
                    member = tarfile.TarInfo("./" + program)
                    member.size = 4
                    archive.addfile(member, io.BytesIO(b"game"))
                selected = "server:" + name
            self.assertEqual(
                self.admin.get(
                    "/editor/archive", query_string={"source": selected}
                ).json,
                {"executables": [program], "size": 4, "can_delete": selected.startswith("server:")},
            )
            form = dict(
                self.form, archive=selected, folder="Imported " + ("upload-rar" if ext == "RAR" else ext), exe=program
            )
            if ext == "tar.gz":
                form["delete_source"] = "on"
            dest = self.source.parent / form["folder"]
            self.assertEqual(
                self.admin.post(
                    "/edit/", data=dict(form, exe="missing.exe")
                ).status_code,
                400,
            )
            self.assertFalse(dest.exists())
            self.assertTrue(path.exists())
            self.assertEqual(self.admin.post("/edit/", data=form).status_code, 302)
            self.assertEqual((dest / program).read_bytes(), b"game")
            self.assertEqual(path.exists(), ext != "tar.gz")
            self.assertEqual(self.admin.post("/edit/", data=form).status_code, 400)
            game = next(
                g
                for g in self.c.api("GET", "/api/games").json()
                if g["folder"] == dest.name
            )
            self.c.install(game["id"], report=lambda _: None)
            vdf_path = self.profile / "shortcuts.vdf"
            entries = vdf.binary_loads(vdf_path.read_bytes())["shortcuts"]
            entry = next(
                e
                for e in entries.values()
                if "homearcade-" + game["id"] in e["tags"].values()
            )
            exe = Path(entry["Exe"].strip('"'))
            installed = Path(entry["StartDir"].strip('"')) / Path(program).name
            self.assertEqual(installed.read_bytes(), b"game")
            if os.name == "nt":
                # Steam starts Home Arcade, which starts the game.
                self.assertTrue(exe.name.startswith("python"))
                self.assertEqual(
                    entry["LaunchOptions"], "-m homearcade.client play " + game["id"]
                )
            else:
                self.assertTrue(exe.samefile(installed))
                self.assertTrue(
                    entry["LaunchOptions"].endswith(
                        " steam-play " + game["id"] + " %command%"
                    )
                )
            old_id = entry["appid"]
            entry.update(
                Exe='"HomeArcade.AppImage"', LaunchOptions="play " + game["id"]
            )
            vdf_path.write_bytes(vdf.binary_dumps({"shortcuts": entries}))
            self.c.repair_shortcut(game["id"])
            repaired = vdf.binary_loads(vdf_path.read_bytes())["shortcuts"]
            self.assertEqual(
                [e["Exe"] for e in repaired.values() if e["appid"] == old_id],
                [f'"{exe}"'],
            )

    def test_import_reports_bytes_and_preserves_replaced_archive(self):
        from homearcade import archives

        archive = self.source.parent / "incoming.zip"
        content = b"x" * (1024**2 + 10)
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("Game.exe", content)
            bundle.writestr("assets/empty.dat", b"")
        ticket = "a" * 32
        observer = self.admin.application.test_client()
        with observer.session_transaction() as session:
            session["csrf"] = self.csrf
        events = []

        def record(advance):
            def report(size):
                advance(size)
                events.append(observer.get("/editor/archive/progress/" + ticket).json)
            return report

        inspect = archives.inspect_archive

        def extract(source, stage, advance, manifest):
            programs = inspect(source, stage, record(advance), manifest)
            replacement = archive.with_suffix(".new")
            replacement.write_bytes(b"new download")
            replacement.replace(archive)
            return programs

        with patch.object(archives, "inspect_archive", extract), patch("homearcade.server.digest", side_effect=AssertionError("Redundant file read")):
            response = self.admin.post("/edit/", data=dict(
                self.form, archive="server:incoming.zip", folder="Imported",
                progress_ticket=ticket, delete_source="on",
            ), follow_redirects=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Game published. Could not delete incoming.zip", response.data)
        self.assertEqual(archive.read_bytes(), b"new download")
        self.assertEqual(events, [
            {"phase": "Extracting", "completed": completed}
            for completed in (1024**2, len(content))
        ])
        imported = next(g for g in self.c.api("GET", "/api/games").json() if g["folder"] == "Imported")
        files = self.c.api("GET", f"/api/{imported['id']}/manifest").json()["files"]
        self.assertEqual(files, {
            "Game.exe": [len(content), hashlib.sha256(content).hexdigest()],
            "assets/empty.dat": [0, hashlib.sha256(b"").hexdigest()],
        })
        self.assertEqual(observer.get("/editor/archive/progress/" + ticket).json["phase"], "Preparing")

    def test_reject_archive_links_and_paths(self):
        from homearcade.archives import inspect_archive

        archive = self.root / "archive.zip"
        for path in ("../escape", "/escape", "C:/escape"):
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr(path, b"x")
            with self.assertRaises(ValueError):
                inspect_archive(archive)
        archive = self.root / "archive.tar"
        with tarfile.open(archive, "w") as tar:
            link = tarfile.TarInfo("redirect")
            link.type = tarfile.SYMTYPE
            link.linkname = "../outside"
            tar.addfile(link)
        with self.assertRaises(ValueError):
            inspect_archive(archive)

    def test_deck_approval_and_rejection(self):
        from homearcade.decky import dispatch

        def call(action, **kwargs):
            return dispatch(dict(action=action, account="10", **kwargs))

        server = self.c.config["server"]
        for choice in ("denied", "cancelled", "expired", "approved"):
            with self.subTest(choice=choice):
                pending = call("pair_request", server=server)
                rid = pending["id"]
                self.assertEqual(call("catalog")["pendingPair"], pending)
                self.assertEqual(call("pair_request", server=server), pending)
                self.assertEqual(call("pair_status", id=rid), "pending")
                self.assertIn(rid[:6].upper().encode(), self.admin.get("/").data)
                self.assertIn(rid.encode(), self.admin.get("/pair/requests").data)
                key = read_json(self.home / "deck-pair-10.json")["key"]
                headers = {"Authorization": "Bearer " + key}
                self.assertEqual(
                    self.admin.get("/api/games", headers=headers).status_code, 401
                )
                decision = f"/pair/{rid}/decision"
                self.assertEqual(
                    self.admin.post(
                        decision, data={"decision": "approved"}
                    ).status_code,
                    403,
                )
                if choice == "cancelled":
                    call("pair_cancel")
                elif choice == "expired":
                    import time

                    with patch(
                        "homearcade.pairing.time", return_value=time.time() + 200
                    ):
                        self.assertEqual(call("pair_status", id=rid), "expired")
                else:
                    self.admin.post(
                        decision, data={"decision": choice, "csrf": self.csrf}
                    )
                    self.assertEqual(call("pair_status", id=rid), choice)
                self.assertIsNone(call("catalog")["pendingPair"])
                self.assertEqual(
                    self.admin.get("/api/games", headers=headers).status_code,
                    200 if choice == "approved" else 401,
                )
        self.assertTrue(call("catalog")["paired"])
        self.assertEqual(call("catalog")["games"][0]["name"], "Example")

    def test_live_steam_install_update_and_uninstall(self):
        from homearcade.common import write_json
        from homearcade.decky import dispatch


        Image.new("RGB", (48, 72), "coral").save(self.source / "cover.png")
        self.form["cover"] = "cover.png"
        self.assertEqual(
            self.admin.post("/edit/" + self.gid, data=self.form).status_code, 302
        )
        write_json(self.home / "settings.json", self.c.config)
        gid = self.gid

        def call(action, **kwargs):
            return dispatch(dict(action=action, gid=gid, account="10", **kwargs))

        shortcuts = self.profile / "shortcuts.vdf"
        original = vdf.binary_dumps({"shortcuts": {"0": {"AppName": "Unrelated"}}})
        shortcuts.write_bytes(original)
        with patch(
            "homearcade.steam.ensure_closed",
            side_effect=AssertionError("Steam must stay open"),
        ):
            entry = call("catalog")["games"][0]
            self.assertFalse(entry["installed"])
            self.assertEqual(Path(entry["path"]), self.dest.resolve())
            call("install")
            write_json(
                self.home / "settings.json",
                dict(self.c.config, install=str(self.root / "other")),
            )
            entry = call("catalog")["games"][0]
            self.assertTrue(entry["pending"])
            self.assertEqual(entry["sync"], {"level": "amber", "text": "Not synced yet"})
            self.assertEqual(call("catalog")["sync"]["level"], "amber")
            self.assertTrue(self.dest.samefile(entry["path"]))
            self.assertTrue(self.dest.samefile(call("shortcut")["directory"]))
            if os.name != "nt":  # Decky only runs on Linux.
                self.assertTrue((self.dest / "Game.exe").samefile(call("shortcut")["exe"]))
                self.assertTrue(
                    call("shortcut")["options"].endswith(
                        " steam-play " + gid + " %command%"
                    )
                )
            appid = 0x99001234
            art = call("attach", appid=appid)
            self.assertTrue(Path(art["icon"]).is_file())
            self.assertIn("logoPosition", json.loads(art["position"]))
            for slot in ("cover", "banner", "header", "logo", "icon"):
                self.assertTrue(
                    base64.b64decode(call("grid_image", slot=slot)).startswith(
                        b"\x89PNG"
                    )
                )
            with Image.open(
                io.BytesIO(base64.b64decode(call("grid_image", slot="cover")))
            ) as cover:
                self.assertEqual(cover.convert("RGB").getpixel((0, 0)), (255, 127, 80))
            call("ready", appid=appid)
            progress = self.dest / "Progress"
            progress.mkdir()
            (progress / "slot").write_bytes(b"saved")
            self.assertTrue(Path(call("save_start")).is_dir())
            self.assertEqual(
                call("save_folder", path=str(progress)), {"count": 1, "size": 5}
            )
            call("set_save_folder", path=str(progress))
            entry = call("catalog")["games"][0]
            self.assertEqual(entry["sync"]["level"], "green")
            self.assertTrue(entry["customSaves"])
            call("set_save_folder", path=None)
            self.assertFalse(call("catalog")["games"][0]["customSaves"])
            self.assertTrue(call("sync"))
            self.form["version"] = "2"
            self.admin.post("/edit/" + gid, data=self.form)
            self.assertTrue(call("catalog")["games"][0]["update"])
            call("update")
            self.assertEqual(call("shortcut")["appid"], appid)
            call("uninstall")
            self.assertFalse(self.dest.exists())
            self.assertEqual(call("catalog")["removals"][0]["appid"], appid)
            call("removed")
            self.assertFalse(call("catalog")["removals"])
            self.assertFalse(list((self.profile / "grid").glob("*.png")))
        self.assertEqual(shortcuts.read_bytes(), original)

    def test_longshot_is_built_at_final_path_and_synced(self):
        from subprocess import CompletedProcess

        from homearcade.sync import directories

        (self.source / "own game.nup").write_bytes(b"local source fixture")
        self.form.update(runtime="longshot", exe="", saves="")
        self.assertEqual(
            self.admin.post("/edit/" + self.gid, data=self.form).status_code, 302
        )

        def native(cmd, **kwargs):
            profile = Path(cmd[cmd.index("--profile") + 1])
            self.assertEqual(
                profile.resolve(), (self.dest / ".homearcade/profile").resolve()
            )
            if "build" in cmd:
                source = Path(cmd[cmd.index("--game") + 1])
                self.assertEqual(source.read_bytes(), b"local source fixture")
                self.assertTrue(source.parent.samefile(self.dest))
            else:
                save = profile / "saves/save/slot"
                save.parent.mkdir(parents=True, exist_ok=True)
                save.write_bytes(b"routed save")
            return CompletedProcess(cmd, 0)

        with (
            patch.object(runtimes, "artifact", return_value=self.source / "Game.exe"),
            patch.object(runtimes.subprocess, "run", side_effect=native) as run,
            patch(
                "homearcade.steam.run_exe", side_effect=AssertionError("native runtime")
            ),
        ):
            self.install()
            self.assertEqual(self.c.play(self.gid), 0)
            self.assertEqual(run.call_count, 2)
        local = read_json(self.state / "installed.json")
        self.assertIn(
            runtimes.SAVE_RULES["longshot"],
            directories(local["game"], self.state, self.dest),
        )
        self.assertGreater(self.c.api("GET", f"/api/{self.gid}/head").json(), 0)
        self.assertEqual(
            (self.source / "own game.nup").read_bytes(), b"local source fixture"
        )
