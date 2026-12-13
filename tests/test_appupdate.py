import hashlib
import os
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from unittest.mock import patch

from homearcade import appupdate
from homearcade.server import create_app


class AppUpdateTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.clients = self.root / "clients"
        self.clients.mkdir()
        (self.clients / "HomeArcade-Setup.exe").write_bytes(b"windows installer")
        (self.root / "library").mkdir()
        with patch.dict(os.environ, {"HOMEARCADE_CLIENT_DIR": str(self.clients)}):
            app = create_app([self.root / "library"], self.root / "server", "test-key")
        self.web = app.test_client()

    def tearDown(self):
        self.temp.cleanup()

    def test_server_reports_version_and_checksums(self):
        info = self.web.get("/clients/version.json").get_json()
        self.assertEqual(info["version"], appupdate.current())
        self.assertEqual(
            info["sha256"], {"windows": hashlib.sha256(b"windows installer").hexdigest()}
        )

    def test_offered_only_when_newer(self):
        digest = hashlib.sha256(b"x").hexdigest()

        def answer(version):
            response = unittest.mock.Mock()
            response.json.return_value = {"version": version, "sha256": {"windows": digest}}
            return response

        with patch.object(appupdate, "current", return_value="0.1.27"):
            with patch("requests.get", return_value=answer("0.1.28")):
                self.assertEqual(
                    appupdate.offered("http://s", "windows"),
                    {"version": "0.1.28", "sha256": digest},
                )
                self.assertIsNone(appupdate.offered("http://s", "decky"))
            for older in ("0.1.27", "0.1.9", "dev"):
                with patch("requests.get", return_value=answer(older)):
                    self.assertIsNone(appupdate.offered("http://s", "windows"))
        with patch.object(appupdate, "current", return_value=""):
            with patch("requests.get", return_value=answer("9.9.9")):
                self.assertIsNone(appupdate.offered("http://s", "windows"))

    def test_newest_package_record_wins(self):
        records = [unittest.mock.Mock(version=v) for v in ("0.1.28", "0.1.15", "junk")]
        with patch.object(appupdate, "distributions", return_value=records):
            self.assertEqual(appupdate.current(), "0.1.28")
        with patch.object(appupdate, "distributions", return_value=[]):
            self.assertEqual(appupdate.current(), "")

    def test_download_checks_the_checksum(self):
        body = b"installer"

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def raise_for_status(self):
                pass

            def iter_content(self, size):
                yield body

        target = self.root / "setup.exe"
        with patch("requests.get", return_value=Response()):
            appupdate.download("http://s", "windows", hashlib.sha256(body).hexdigest(), target)
            self.assertEqual(target.read_bytes(), body)
            with self.assertRaisesRegex(ValueError, "damaged"):
                appupdate.download("http://s", "windows", "0" * 64, target)
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
