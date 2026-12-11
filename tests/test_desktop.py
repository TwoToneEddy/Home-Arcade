import os
import tempfile
import unittest
from pathlib import Path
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

        # Save checks would read this machine's real Home Arcade folder.
        guard = patch.object(self.window, "check_saves")
        guard.start()
        self.addCleanup(guard.stop)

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

    def test_save_indicator(self):
        local = {"game": self.games["a"], "path": "unused"}
        self.window.loaded((self.games, {"a": local}, {}, True, ""))
        self.window.list.setCurrentRow(0)
        for level, summary in (
            ("green", "Saves synced"),
            ("amber", "Saves not synced · 1 game"),
            ("red", "Save sync failed · 1 game"),
        ):
            self.window.show_saves({"a": {"level": level, "text": "Detail"}})
            self.assertEqual(self.window.sync_text.text(), summary)
            self.assertIn(desktop.LIGHTS[level], self.window.sync_light.styleSheet())
            self.assertIn(desktop.LIGHTS[level], self.window.save_light.styleSheet())
            self.assertEqual(self.window.save_text.text(), "Saves: Detail")
        self.assertEqual(self.window.sync_light.toolTip(), "a: Detail")
        self.window.list.setCurrentRow(1)
        self.assertTrue(self.window.save_row.isHidden())


class SaveFolders(unittest.TestCase):
    def test_choose_and_reset(self):
        self.app = QApplication.instance() or QApplication([])
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        install = Path(temp.name).resolve() / "game"
        for folder in ("Saves", "Progress"):
            (install / folder).mkdir(parents=True)
            (install / folder / "slot").write_bytes(b"save")
        game = {"name": "Game", "saves": [], "exe": "Game.exe"}
        dialog = desktop.SaveFolders(
            None, Path(temp.name) / "state", {"game": game, "path": str(install)}
        )
        self.addCleanup(dialog.deleteLater)
        self.assertIn("automatically", dialog.info.text())
        self.assertEqual(dialog.list.count(), 1)
        self.assertFalse(dialog.save.isEnabled())
        # Adding a folder keeps the one that was already being synced.
        dialog.add(install / "Progress")
        self.assertEqual(dialog.rules, ["GAME/Saves", "GAME/Progress"])
        self.assertTrue(dialog.save.isEnabled())
        with (
            patch.object(desktop.QMessageBox, "warning") as warning,
            patch.object(desktop, "rule_for", side_effect=ValueError("Outside")),
        ):
            dialog.add(Path(temp.name))
        warning.assert_called_once()
        self.assertEqual(len(dialog.rules), 2)
        dialog.list.setCurrentRow(0)
        dialog.remove_button.click()
        self.assertEqual(dialog.rules, ["GAME/Progress"])
        dialog.auto_button.click()
        self.assertEqual(dialog.rules, [])
        self.assertFalse(dialog.save.isEnabled())
