import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from homearcade.server import create_app
from homearcade.steam import launcher_command


class DistributionTests(unittest.TestCase):
    def test_appimage_shortcuts_and_retry_use_persistent_executable(self):
        with patch.object(sys, "frozen", True, create=True), patch.dict(
            os.environ, {"APPIMAGE": "/persistent/Home Arcade.AppImage"}
        ):
            for action in ("play", "retry"):
                self.assertEqual(
                    launcher_command(action, "abc"),
                    ["/persistent/Home Arcade.AppImage", action, "abc"],
                )

    def test_downloads_before_pairing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            library = root / "games"
            library.mkdir()
            (root / "HomeArcade-Setup.exe").write_bytes(b"test installer")
            with patch.dict(os.environ, {"HOMEARCADE_CLIENT_DIR": tmp}):
                web = create_app([library], root / "state", "private-test-key").test_client()
            page = web.get("/clients")
            self.assertEqual(page.status_code, 200)
            self.assertIn(b"/clients/windows/download", page.data)
            self.assertNotIn(b"private-test-key", page.data)
            with web.get("/clients/windows/download") as installer:
                self.assertEqual(installer.data, b"test installer")
                self.assertIn("attachment", installer.headers["Content-Disposition"])
            self.assertEqual(web.get("/clients/bazzite/download").status_code, 404)
            self.assertEqual(web.get("/api/games").status_code, 401)
