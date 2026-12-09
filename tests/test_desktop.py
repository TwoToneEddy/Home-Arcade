import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PySide6.QtWidgets import QApplication
    from homearcade import desktop
except ImportError as error:
    raise unittest.SkipTest(f"Desktop dependencies unavailable: {error}")


class InstallQueue(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        config = {"server": "http://test", "key": "", "account": ""}
        guard = patch.object(desktop, "settings", return_value=config)
        guard.start()
        self.addCleanup(guard.stop)
        self.window = desktop.Library()
        config["key"] = "test"
        self.addCleanup(self.window.deleteLater)
        self.started = []

        # Capture jobs instead of running them on a thread.
        def job(fn, message):
            self.window.busy = True
            self.started.append(self.window.installing)
            self.window.detail()

        guard = patch.object(self.window, "job", side_effect=job)
        guard.start()
        self.addCleanup(guard.stop)
        self.games = {
            gid: {"id": gid, "name": gid, "revision": "1", "version": "1",
                  "description": "", "art": {}}
            for gid in "abc"
        }
        self.window.loaded((self.games, {}, {}, True, ""))

    def click(self, gid):
        self.window.list.setCurrentRow("abc".index(gid))
        self.window.action.click()

    def test_runs_in_order_and_continues_after_failure(self):
        for gid in "abc":
            self.click(gid)
        self.assertEqual(self.started, ["a"])
        self.assertEqual(self.window.queue, ["b", "c"])
        self.assertEqual(self.window.card_text("c"), "Queued · 2 of 2")
        self.window.loaded((self.games, {"a": {"game": self.games["a"]}}, {}, True, ""))
        self.assertEqual(self.started, ["a", "b"])
        self.window.failed("No space")
        self.assertEqual(self.started, ["a", "b", "c"])
        installed = {gid: {"game": self.games[gid]} for gid in "ac"}
        self.window.loaded((self.games, installed, {}, True, ""))
        self.assertFalse(self.window.busy)
        self.assertEqual(self.window.status.text(), "b · No space")
        self.assertEqual(self.window.card_text("c"), "Installed")
        self.assertEqual(self.window.card_text("b"), "Available to install")

    def test_remove_from_queue(self):
        self.click("a")
        self.assertFalse(self.window.action.isEnabled())
        self.click("b")
        self.assertEqual(self.window.action.text(), "Remove from queue")
        self.click("b")
        self.assertEqual(self.window.queue, [])
        self.assertEqual(self.window.action.text(), "Add to queue")
