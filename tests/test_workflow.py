import io
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import requests
import vdf
from werkzeug.serving import make_server

from homearcade import client
from homearcade.common import digest, read_json
from homearcade.server import create_app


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
        self.admin.post("/login", data={"token": "test-key"})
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
