import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from homearcade import updates
from homearcade.server import create_app


class AdminTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        library = Path(temp.name) / "games"
        library.mkdir()
        self.state = Path(temp.name) / "data"
        self.app = create_app([library], self.state, "client-key")
        self.client = self.app.test_client()

    def submit(self, path, **data):
        with self.client.session_transaction() as session:
            data["csrf"] = session["csrf"]
        return self.client.post(path, data=data)

    def test_private_network_access(self):
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/edit/").status_code, 200)
        self.assertEqual(self.client.get("/login").location, "/")
        self.assertEqual(self.client.get("/health").status_code, 204)
        self.assertEqual(
            self.client.get(
                "/", environ_overrides={"REMOTE_ADDR": "8.8.8.8"}
            ).status_code,
            403,
        )
        self.assertEqual(self.app.test_client().post("/edit/").status_code, 403)

    def test_update_requires_live_helper_and_confirmed_release(self):
        with patch.object(updates, "release", return_value={"tag": "v999.0.0"}):
            self.assertEqual(self.client.get("/settings").status_code, 200)
            self.assertIn(
                b"host updater is offline",
                self.submit("/settings", action="install", tag="v999.0.0").data,
            )
            updates.exchange(self.state, "poll")
            self.assertIn(b"Install v999.0.0", self.client.get("/settings").data)
            self.assertEqual(
                self.client.post("/settings", data={"action": "install"}).status_code,
                403,
            )
            self.assertIn(
                b"changed",
                self.submit("/settings", action="install", tag="v100.0.0").data,
            )
            self.assertEqual(
                self.submit("/settings", action="install", tag="v999.0.0").status_code,
                302,
            )
            self.assertEqual(updates.exchange(self.state, "poll")["phase"], "queued")
