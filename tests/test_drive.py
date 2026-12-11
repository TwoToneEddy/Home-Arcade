import io
import json
import re
import sqlite3
import tempfile
import time
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import requests

from homearcade import drive as module
from homearcade.drive import DriveError
from homearcade.server import create_app


class Google:
    """Stands in for Google's sign-in and Drive services."""

    def __init__(self):
        self.files = []
        self.token_error = "authorization_pending"
        self.expired = self.offline = False

    def reply(self, data=None, status=200, headers=None):
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(data or {}).encode()
        response.headers.update(headers or {})
        return response

    def request(self, session, method, url, *, params=None, data=None, json=None, **_):
        if self.offline:
            raise requests.ConnectionError
        if url == module.DEVICE_URL:
            if data["client_id"] == "wrong":
                return self.reply({"error": "invalid_client", "error_description": "Not found."}, 401)
            return self.reply({"device_code": "d", "user_code": "ABCD-EFGH", "interval": 5,
                               "verification_url": "https://www.google.com/device", "expires_in": 1800})
        if url == module.TOKEN_URL:
            if data["grant_type"] == "refresh_token":
                if self.expired:
                    return self.reply({"error": "invalid_grant"}, 400)
                return self.reply({"access_token": "access"})
            if self.token_error:
                return self.reply({"error": self.token_error}, 428)
            return self.reply({"access_token": "access", "refresh_token": "refresh-value"})
        if url.endswith("/revoke"):
            return self.reply()
        assert session.headers["Authorization"] == "Bearer access"
        if method.upper() == "GET":
            marker = re.search(r"value='([^']+)'", params["q"])[1]
            return self.reply({"files": [
                {"id": f["id"]} for f in self.files if f["appProperties"]["homearcade"] == marker
            ]})
        if method.upper() == "POST":
            entry = {**json, "id": f"id{len(self.files)}"}
            if url == module.UPLOAD_URL:
                self.upload = entry
                return self.reply(headers={"Location": "https://upload"})
            self.files.append(entry)
            return self.reply({"id": entry["id"]})
        self.files.append({**self.upload, "data": data.read()})
        return self.reply({"id": self.upload["id"]})


class DriveBackup(unittest.TestCase):
    def setUp(self):
        # The backup thread may still be closing the database, which Windows won't delete.
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "library").mkdir()
        self.app = create_app([self.root / "library"], self.root / "server", "key")
        self.drive = self.app.extensions["drive"]
        self.google = google = Google()

        def request(session, method, url, **kwargs):
            return google.request(session, method, url, **kwargs)

        guard = patch.object(requests.Session, "request", request)
        guard.start()
        self.addCleanup(guard.stop)
        guard = patch("homearcade.server.updates.release", return_value={})
        guard.start()
        self.addCleanup(guard.stop)
        self.gid = "a" * 32
        with closing(sqlite3.connect(self.drive.db)) as con, con:
            con.execute("INSERT INTO games VALUES(?,?,?)",
                        (self.gid, json.dumps({"id": self.gid, "name": "Orbit"}), "{}"))
        self.web = self.app.test_client()
        self.web.get("/settings")
        with self.web.session_transaction() as session:
            self.csrf = session["csrf"]

    def save(self, content, parent):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("GAME/Saves/slot", content)
        return self.web.post(f"/api/{self.gid}/snapshot?parent={parent}", data=buf.getvalue(),
                             headers={"Authorization": "Bearer key"}).json["id"]

    def action(self, action, **fields):
        self.web.post("/settings/drive", data={"csrf": self.csrf, "action": action, **fields})
        return self.web.get("/settings").text

    def connect(self):
        self.assertIn("ABCD-EFGH", self.action("connect", client_id="id", client_secret="oauth-secret"))
        self.drive.poll(self.drive.pending)
        self.assertFalse(self.drive.status()["connected"])
        self.google.token_error = ""
        self.drive.poll(self.drive.pending)

    def test_connect_and_back_up(self):
        self.assertEqual(self.web.post("/settings/drive", data={"action": "connect"}).status_code, 403)
        self.assertIn("Not found.", self.action("connect", client_id="wrong", client_secret="x"))
        first = self.save(b"one", 0)
        self.drive.upload()
        self.assertEqual(self.google.files, [])
        self.connect()
        self.assertEqual(self.drive.status()["waiting"], 1)
        self.drive.upload()
        root, folder, backup = self.google.files
        self.assertEqual((root["name"], folder["name"]), ("Home Arcade saves", "Orbit"))
        self.assertEqual(folder["parents"], [root["id"]])
        self.assertEqual(backup["parents"], [folder["id"]])
        self.assertRegex(backup["name"], rf"^[-0-9 ]+ UTC - Save {first} - Uploaded\.zip$")
        with zipfile.ZipFile(io.BytesIO(backup["data"])) as z:
            self.assertEqual(z.read("GAME/Saves/slot"), b"one")
        page = self.action("retry")
        self.assertIn("All saves backed up", page)
        for secret in ("oauth-secret", "refresh-value"):
            self.assertNotIn(secret, page)
        self.save(b"two", first)
        self.drive.upload()
        self.drive.upload()
        self.assertEqual(len(self.google.files), 4)

        # Reconnecting the same account finds the files already there.
        self.action("disconnect")
        self.assertFalse(self.drive.status()["connected"])
        self.drive.connect()
        self.drive.poll(self.drive.pending)
        self.drive.upload()
        self.assertEqual(self.drive.status()["waiting"], 0)
        self.assertEqual(len(self.google.files), 4)
        # The connection survives a restart.
        self.assertTrue(module.Drive(self.drive.db, self.drive.saves).status()["connected"])

    def test_thread_recovers_from_failures(self):
        self.connect()
        self.google.offline = True
        self.save(b"one", 0)
        self.drive.start()

        def wait(check):
            deadline = time.time() + 10
            while not check(self.drive.status()):
                self.assertLess(time.time(), deadline, self.drive.status())
                time.sleep(0.02)

        wait(lambda s: s["error"] == "Could not reach Google.")
        self.google.offline, self.google.expired = False, True
        self.drive.notify()
        wait(lambda s: "Connect Google Drive again" in s["error"])
        self.assertEqual(self.drive.status()["level"], "red")
        self.google.expired = False
        self.drive.notify()
        wait(lambda s: s["level"] == "green")

    def test_declined(self):
        self.drive.connect("id", "secret")
        self.google.token_error = "access_denied"
        with self.assertRaisesRegex(DriveError, "declined"):
            self.drive.poll(self.drive.pending)
        self.assertIsNone(self.drive.status()["pending"])


if __name__ == "__main__":
    unittest.main()
