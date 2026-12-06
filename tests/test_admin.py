import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from homearcade import updates
from homearcade.account import Account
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

    def register(self):
        self.client.get("/login")
        values = dict(username="lee", password="long enough password", remember="on")
        self.assertEqual(
            self.submit("/login", code="client-key", **values).status_code, 403
        )
        code = Account(self.state).details()[1]
        self.assertEqual(self.submit("/login", code=code, **values).status_code, 302)
        self.assertIsNone(Account(self.state).details()[1])

    def test_setup_password_and_remember(self):
        self.register()
        with self.client.session_transaction() as session:
            self.assertTrue(session.permanent)
        self.assertEqual(self.client.post("/logout").status_code, 403)
        self.submit("/logout")
        self.assertEqual(self.client.get("/").status_code, 302)
        self.assertNotIn(b"Setup code", self.client.get("/login").data)
        self.assertEqual(
            self.submit("/login", username="lee", password="client-key").status_code,
            403,
        )
        self.assertEqual(
            self.submit(
                "/login", username="lee", password="long enough password"
            ).status_code,
            302,
        )
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(
            self.client.get(
                "/api/games", headers={"Authorization": "Bearer client-key"}
            ).status_code,
            200,
        )

    def test_update_requires_live_helper_and_confirmed_release(self):
        self.register()
        with patch.object(updates, "release", return_value={"tag": "v999.0.0"}):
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
