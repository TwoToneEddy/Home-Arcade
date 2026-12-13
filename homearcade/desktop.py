"""The desktop app: library window and pairing dialog, built with Qt.

Qt widgets may only be used from the main thread. Slow work runs on a background thread and
reports back through the signals in Events, which Qt delivers on the main thread.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
import io
import os
from pathlib import Path
import shutil
import sys
import threading
import zipfile
from contextlib import suppress
from typing import Any
from urllib.parse import quote, urlsplit

import requests
from filelock import Timeout
from PIL import Image
from PySide6.QtCore import (
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    QRect,
    QSettings,
    QSize,
    Qt,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QCloseEvent,
    QDesktopServices,
    QColor,
    QFont,
    QFontDatabase,
    QIcon,
    QLinearGradient,
    QPainter,
    QPaintEvent,
    QPixmap,
    QResizeEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QProgressBar,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import appupdate, steam
from .client import Client, HOME, settings
from .common import atomic, discover, read_json, write_json
from .models import Game, Report, SyncStatus
from .sync import anchors, directories, measure, rule_for, sync_status, sync_summary, with_rule

# What load_library returns: games by ID, install records by ID, cover images by ID,
# whether the server is online, and a notice to show (or an empty string).
LibraryData = tuple[dict[str, Game], dict[str, Any], dict[str, Path], bool, str]

ASSETS = Path(__file__).with_name("static")
DISPLAY = "Barlow Condensed"
AMBER = "#f4bd7c"
# Save sync indicator colours, by SyncStatus level.
LIGHTS = {"green": "#4fd17f", "amber": "#ffad33", "red": "#ff5c57", "off": "#5d6d6a"}
STYLE = """
QWidget { background:#10191b; color:#edf0e9; font-size:14px }
QLabel { background:transparent }
QLabel#brand {font-family:'Barlow Condensed';font-size:24px;font-weight:600}
QLabel#section {font-family:'Barlow Condensed';font-size:30px;font-weight:600}
QLabel#muted {color:#b3c3bf}
QPushButton,QToolButton,QComboBox {background:#203031;border:1px solid #3a4a48;border-radius:7px;padding:8px 15px;color:#e5ede8}
QPushButton:hover,QToolButton:hover,QComboBox:hover {background:#2d403e;border-color:#7e938a}
QPushButton#primary {background:#f4bd7c;border-color:#f4bd7c;color:#182426;font-weight:bold}
QPushButton#primary:hover {background:#ffd39c}
QPushButton:disabled,QToolButton:disabled {background:#202a2a;color:#84908d;border-color:#354140}
QLineEdit {background:#172426;border:1px solid #425553;border-radius:6px;padding:9px;color:#edf0e9}
QLineEdit:focus,QPushButton:focus,QToolButton:focus,QComboBox:focus {border:1px solid #f4bd7c}
QListWidget {border:none;outline:0;background:#10191b}
QFrame#bar {background:#172426;border:1px solid #334440;border-radius:9px}
QMenu {background:#203031;border:1px solid #425553;padding:5px}
QMenu::item {padding:8px 18px}
QMenu::item:selected {background:#364643}
QScrollBar:vertical {width:10px;background:#152021}
QScrollBar::handle:vertical {background:#536764;border-radius:4px;min-height:28px}
"""


def label(text: str = "", role: str = "") -> QLabel:
    """Create a plain-text label. role selects a style from the stylesheet."""
    widget = QLabel(text)
    widget.setObjectName(role)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    return widget


def set_light(light: QLabel, level: str) -> None:
    """Colour a small round indicator."""
    light.setFixedSize(12, 12)
    light.setStyleSheet(f"background:{LIGHTS[level]};border-radius:6px")


def button(text: str, callback: Callable[[], object], primary: bool = False) -> QPushButton:
    widget = QPushButton(text)
    if primary:
        widget.setObjectName("primary")
    widget.clicked.connect(callback)
    return widget


def crop(painter: QPainter, target: QRect, image: QPixmap) -> None:
    """Draw an image so that it fills target, cropping the edges rather than stretching it."""
    if image.isNull():
        return
    source = image.rect()
    aspect = target.width() / target.height()
    if source.width() > source.height() * aspect:
        source.setWidth(round(source.height() * aspect))
    else:
        source.setHeight(round(source.width() / aspect))
    source.moveCenter(image.rect().center())
    painter.drawPixmap(target, image, source)


class Banner(QWidget):
    """The artwork and heading at the top of the window."""

    def __init__(self) -> None:
        super().__init__()
        self.art = QPixmap(str(ASSETS / "arcade.webp"))
        self.setMinimumHeight(165)
        self.title = "Game library"
        self.caption = ""

    def resizeEvent(self, event: QResizeEvent) -> None:
        if hasattr(self, "connect_button"):
            self.connect_button.move(26, max(82, self.height() // 2) + 56)
        super().resizeEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        p = QPainter(self)
        crop(p, self.rect(), self.art)
        shade = QLinearGradient(0, 0, self.width() * 0.78, 0)
        shade.setColorAt(0, QColor("#081718"))
        shade.setColorAt(1, QColor(8, 23, 24, 0))
        p.fillRect(self.rect(), shade)
        p.setPen(QColor("#f5f3e8"))
        p.setFont(QFont(DISPLAY, 38, QFont.Weight.DemiBold))
        baseline = max(82, self.height() // 2)
        p.drawText(24, baseline, self.title)
        p.setFont(QFont(QApplication.font().family(), 11))
        p.setPen(QColor("#c2d0c8"))
        p.drawText(26, baseline + 32, self.caption)


class Covers(QStyledItemDelegate):
    """Draws each game in the list as a card with its cover, name and status."""

    def sizeHint(self, *_: Any) -> QSize:
        return QSize(166, 228)

    def paint(self, p: QPainter, opt: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> None:
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        box = opt.rect.adjusted(3, 3, -8, -9)
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        p.setPen(QColor(AMBER if selected else "#364642"))
        p.setBrush(QColor("#202e2d" if selected else "#192626"))
        p.drawRoundedRect(box, 7, 7)
        cover = QRect(box.x() + 5, box.y() + 5, box.width() - 10, box.height() - 65)
        image = index.data(Qt.ItemDataRole.DecorationRole)
        if image.isNull():
            import zlib

            # Without a cover, derive a color from the name so that each game keeps its own.
            hue = zlib.crc32(index.data().encode()) % 360
            tint = QLinearGradient(cover.topLeft(), cover.bottomRight())
            tint.setColorAt(0, QColor.fromHsl(hue, 80, 58))
            tint.setColorAt(1, QColor.fromHsl((hue + 35) % 360, 75, 96))
            p.fillRect(cover, tint)
            p.setPen(QColor(255, 255, 255, 18))
            p.save()
            p.setClipRect(cover)
            for x in range(cover.left() - cover.height(), cover.right(), 14):
                p.drawLine(x, cover.bottom(), x + cover.height(), cover.top())
            p.restore()
            p.setPen(QColor("#f6ead9"))
            p.setFont(QFont(DISPLAY, 35, QFont.Weight.DemiBold))
            p.drawText(cover, Qt.AlignmentFlag.AlignCenter, index.data()[:2].upper())
        else:
            crop(p, cover, image)
        name = index.data(Qt.ItemDataRole.DisplayRole)
        p.setFont(QFont(DISPLAY, 14, QFont.Weight.DemiBold))
        p.setPen(QColor("#f4f2e8"))
        p.drawText(
            box.x() + 9,
            cover.bottom() + 23,
            p.fontMetrics().elidedText(
                name, Qt.TextElideMode.ElideRight, box.width() - 18
            ),
        )
        p.setFont(QFont(QApplication.font().family(), 9))
        p.setPen(QColor(AMBER if selected else "#abc0b9"))
        p.drawText(
            box.x() + 9, cover.bottom() + 43, index.data(Qt.ItemDataRole.UserRole + 1)
        )
        p.restore()


class Events(QObject):
    """Signals that carry results from background threads to the main thread."""

    success = Signal(object)
    failed = Signal(str)
    progress = Signal(str)
    download_percent = Signal(int)
    saves_checked = Signal(object)
    app_checked = Signal(object)
    app_downloaded = Signal(str)


class Pair(QDialog):
    """The dialog for connecting to a server and changing settings."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("Connect to Home Arcade")
        self.setMinimumWidth(480)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        layout.addWidget(
            label(
                "Server settings" if settings()["key"] else "Connect your server",
                "section",
            )
        )
        self.info = label(
            "Find the server on your network, then enter its pairing key.", "muted"
        )
        self.info.setWordWrap(True)
        layout.addWidget(self.info)
        self.fields: dict[str, QLineEdit] = {}
        self.config = settings()
        form = QFormLayout()
        layout.addLayout(form)

        def field(
            key: str,
            title: str,
            choice: tuple[str, Callable[[], object]] | None = None,
        ) -> None:
            """Add a text field for a setting, with an optional button beside it."""
            row = QHBoxLayout()
            e = QLineEdit(self.config[key])
            self.fields[key] = e
            row.addWidget(e)
            if choice:
                row.addWidget(button(choice[0], choice[1]))
            form.addRow(title, row)

        field("server", "Server URL", ("Find server", self.find))
        field("key", "Pairing key")
        self.fields["key"].setEchoMode(QLineEdit.EchoMode.Password)
        self.fields["server"].setPlaceholderText("http://192.168.1.20:48960")
        field(
            "install", "Install games to", ("Browse…", lambda: self.browse("install"))
        )
        self.advanced = QWidget()
        advanced_layout = QFormLayout(self.advanced)
        self.advanced.setVisible(False)
        toggle = button(
            "Steam settings ▾",
            lambda: self.advanced.setVisible(not self.advanced.isVisible()),
        )
        layout.addWidget(toggle)
        layout.addWidget(self.advanced)
        form = advanced_layout
        field("steam", "Steam folder", ("Browse…", lambda: self.browse("steam")))
        field("account", "Account number")
        if os.name != "nt":
            field("proton", "Proton script", ("Browse…", lambda: self.browse("proton")))
        controls = QHBoxLayout()
        controls.addStretch()
        controls.addWidget(button("Cancel", self.reject))
        self.save = button("Connect", self.connect_server, True)
        controls.addWidget(self.save)
        layout.addLayout(controls)
        self.events = Events(self)
        self.events.success.connect(self.complete)
        self.events.failed.connect(self.error)
        self.working = False
        if not self.fields["server"].text():
            QTimer.singleShot(0, self.find)

    def browse(self, key: str) -> None:
        if key == "proton":
            path = QFileDialog.getOpenFileName(self, "Choose Proton script")[0]
        else:
            path = QFileDialog.getExistingDirectory(
                self, "Choose folder", self.fields[key].text()
            )
        if path:
            self.fields[key].setText(path)

    def task(self, fn: Callable[[], object], message: str) -> None:
        """Run fn on a background thread with the dialog disabled."""
        if self.working:
            return
        self.working = True
        self.setEnabled(False)
        self.info.setText(message)

        def run() -> None:
            try:
                self.events.success.emit(fn())
            except Exception as exc:
                self.events.failed.emit(str(exc))

        threading.Thread(target=run, daemon=True).start()

    def find(self) -> None:
        def search() -> str:
            try:
                return discover()
            except OSError:
                raise ValueError(
                    "No server replied. Enter its LAN URL to connect."
                ) from None

        self.task(search, "Looking for your server…")

    def complete(self, result: object) -> None:
        """Handle a finished task: a URL from find, or None once the settings are saved."""
        self.working = False
        self.setEnabled(True)
        if isinstance(result, str):
            self.fields["server"].setText(result)
            self.info.setText("Server found. Enter the pairing key to connect.")
        else:
            self.accept()

    def error(self, message: str) -> None:
        self.working = False
        self.setEnabled(True)
        self.info.setText(message)

    def connect_server(self) -> None:
        """Check the fields, then test the connection before saving the settings."""
        values = {
            **self.config,
            **{k: f.text().strip() for k, f in self.fields.items()},
        }
        if (
            urlsplit(values["server"]).scheme not in ("http", "https")
            or not values["key"]
        ):
            return self.error("Enter the server URL and pairing key.")
        if (
            not Path(values["install"]).is_absolute()
            or not Path(values["steam"]).is_absolute()
        ):
            return self.error("Choose absolute paths for the game and Steam folders.")
        if values["account"] and not values["account"].isdigit():
            return self.error("Use the numeric Steam userdata folder name.")

        def connect() -> None:
            c = Client()
            c.config = values
            c.api("GET", "/api/games")
            write_json(HOME / "settings.json", values)

        self.task(connect, "Checking your connection…")


class SaveFolders(QDialog):
    """Shows where a game's saves are, and lets the user point to the right folder."""

    def __init__(self, parent: QWidget | None, state: Path, local: dict[str, Any]) -> None:
        super().__init__(parent)
        self.state = state
        self.game: Game = local["game"]
        self.install = Path(local["path"])
        # What accepting the dialog will store. Empty means automatic detection.
        self.rules = list(self.game["saves"])
        self.setWindowTitle("Save folders")
        self.setMinimumWidth(620)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        layout.addWidget(label(self.game["name"], "section"))
        self.info = label("", "muted")
        self.info.setWordWrap(True)
        layout.addWidget(self.info)
        self.list = QListWidget()
        self.list.setAccessibleName("Save folders")
        self.list.setWordWrap(True)
        self.list.currentRowChanged.connect(self.show_buttons)
        layout.addWidget(self.list)
        edit = QHBoxLayout()
        self.add_button = button("Add folder…", self.browse)
        self.remove_button = button("Remove", self.remove)
        self.auto_button = button("Detect automatically", self.automatic)
        for widget in (self.add_button, self.remove_button, self.auto_button):
            edit.addWidget(widget)
        edit.addStretch()
        layout.addLayout(edit)
        self.note = label(
            "Choose the folder that holds only this game's saves. The change applies to every "
            "device, each using its own copy of that folder.",
            "muted",
        )
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        controls = QHBoxLayout()
        controls.addStretch()
        self.cancel_button = button("Cancel", self.reject)
        controls.addWidget(self.cancel_button)
        self.save = button("Save and sync", self.accept, True)
        controls.addWidget(self.save)
        layout.addLayout(controls)
        self.locked = False
        self.show_rules()

    def read_only(self, reason: str) -> None:
        self.locked = True
        self.note.setText(reason)
        self.cancel_button.setText("Close")
        self.show_buttons()

    def show_rules(self) -> None:
        """List the folders in use. Detected folders are only listed if they hold files."""
        self.list.clear()
        try:
            folders = directories({**self.game, "saves": self.rules}, self.state, self.install)
            for rule, root in folders.items():
                count, size = measure(root)
                if self.rules or count:
                    files = f"{count} file{'' if count == 1 else 's'}, {size / 1e6:.1f} MB"
                    item = QListWidgetItem(f"{root}\n{files if count else 'No files here yet'}")
                    item.setData(Qt.ItemDataRole.UserRole, rule)
                    self.list.addItem(item)
            if self.rules:
                self.info.setText("Syncing these chosen folders:")
            elif self.list.count():
                self.info.setText("Found automatically:")
            else:
                self.info.setText(
                    "No saves found automatically. If you have already played, add the folder "
                    "where this game keeps them."
                )
        except (OSError, ValueError) as error:
            self.info.setText(str(error))
        self.show_buttons()

    def show_buttons(self, *_: Any) -> None:
        self.add_button.setEnabled(not self.locked)
        self.remove_button.setEnabled(
            not self.locked and bool(self.rules) and self.list.currentRow() >= 0
        )
        self.auto_button.setEnabled(not self.locked and bool(self.rules))
        self.save.setEnabled(not self.locked and self.rules != self.game["saves"])

    def browse(self) -> None:
        """Ask for a folder, starting where most PC games keep their saves."""
        start = anchors(self.state, self.install)["LOCALAPPDATA"]
        path = QFileDialog.getExistingDirectory(
            self, "Choose save folder", str(start if start.is_dir() else self.install)
        )
        if path:
            self.add(Path(path))

    def add(self, folder: Path) -> None:
        try:
            rule = rule_for(folder, self.state, self.install)
            self.rules = with_rule(
                {**self.game, "saves": self.rules}, self.state, self.install, rule
            )
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "Choose another folder", str(error))
            return
        self.show_rules()

    def remove(self) -> None:
        item = self.list.currentItem()
        if item:
            self.rules.remove(item.data(Qt.ItemDataRole.UserRole))
            self.show_rules()

    def automatic(self) -> None:
        self.rules = []
        self.show_rules()


def load_library(report: Report, sync: Collection[str] | None = None) -> LibraryData:
    """Load the catalog and covers, using cached copies if the server is offline.

    Also syncs saves for the given game IDs, or for every installed game if sync is None.
    """
    c = Client()
    cache = HOME / "catalog.json"
    online = False
    notice = outdated = ""
    try:
        catalog = c.api("GET", "/api/games").json()
        online = True
        write_json(cache, catalog)
    except (OSError, requests.RequestException) as error:
        catalog = read_json(cache, [])
        notice = f"Offline library · {error}"
    installed = {}
    for file in (HOME / "games").glob("*/installed.json"):
        gid = file.parent.name
        if os.name == "nt" and read_json(file).get("shortcut_format") != steam.SHORTCUT_FORMAT:
            # Shortcuts from before v0.1.26 start the game directly, which skips save sync.
            try:
                c.repair_shortcut(gid)
            except Timeout:
                pass
            except (OSError, ValueError) as error:
                outdated = (
                    "Steam shortcuts need an update before saves can sync when you play. "
                    f"Exit Steam completely, then choose Refresh. ({error})"
                )
        if online and (sync is None or gid in sync):
            try:
                c.sync(gid)
            except Timeout:
                pass
            # One game's damaged saves must not stop the whole library from loading.
            except (OSError, ValueError, zipfile.BadZipFile, requests.RequestException) as error:
                notice = f"Save sync deferred · {error}"
        # Read this last, as both steps above can update it.
        installed[gid] = read_json(file)
    notice = "\n".join(filter(None, [notice, outdated]))
    # Start with installed games, so any removed from the server still appear.
    games = {k: v["game"] for k, v in installed.items()}
    games.update({g["id"]: g for g in catalog})
    images = {}
    for gid, g in games.items():
        if "cover" not in g["art"]:
            continue
        # The revision in the name means that a new version fetches a new cover.
        path = c.state(gid) / ("cover-" + g["revision"] + ".png")
        if online and not path.exists():
            try:
                data = c.api(
                    "GET", f"/api/{gid}/files/" + quote(g["art"]["cover"])
                ).content
                with Image.open(io.BytesIO(data)) as im:
                    im.thumbnail((420, 560))
                    buf = io.BytesIO()
                    im.convert("RGB").save(buf, format="PNG")
                    atomic(path, buf.getvalue())
            except (requests.RequestException, OSError):
                pass
        if path.exists():
            images[gid] = path
    return games, installed, images, online, notice


class Library(QWidget):
    """The main window.

    Only one job runs at a time. Games added while one is running wait in a queue, and finish()
    starts the next.
    """

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Home Arcade")
        self.resize(1040, 760)
        self.setMinimumSize(660, 540)
        self.games: dict[str, Game] = {}
        self.installed: dict[str, Any] = {}
        self.images: dict[str, Path] = {}
        self.online = False
        self.busy = False
        self.installing: str | None = None
        self.queue: list[str] = []
        self.failures: list[str] = []
        self.saves: dict[str, SyncStatus] = {}
        self.checking = False
        self.recheck = False
        self.events = Events(self)
        self.events.success.connect(self.loaded)
        self.events.failed.connect(self.failed)
        self.events.progress.connect(self.show_status)
        self.events.saves_checked.connect(self.show_saves)
        self.events.app_checked.connect(self.show_app_update)
        self.events.app_downloaded.connect(self.app_downloaded)
        self.app_update: dict[str, str] | None = None
        self.updating_app = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 16, 24, 16)
        layout.setSpacing(12)
        top = QHBoxLayout()
        icon = label()
        icon.setPixmap(
            QPixmap(str(ASSETS / "homearcade.png")).scaled(
                32,
                32,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )
        top.addWidget(icon)
        top.addWidget(label("Home Arcade", "brand"))
        mine = appupdate.current()
        self.version_label = label("v" + mine if mine else "", "muted")
        self.version_label.setToolTip("The version of this app")
        top.addWidget(self.version_label)
        top.addStretch()
        self.update_button = button("Update app", self.update_app, True)
        self.update_button.hide()
        top.addWidget(self.update_button)
        self.sync_light = label()
        self.sync_text = label("Checking saves…", "muted")
        set_light(self.sync_light, "amber")
        top.addWidget(self.sync_light)
        top.addWidget(self.sync_text)
        top.addSpacing(10)
        self.refresh = button(
            "Refresh", lambda: self.job(load_library, "Refreshing library…")
        )
        self.settings_button = button("Settings", self.pair)
        top.addWidget(self.refresh)
        top.addWidget(self.settings_button)
        layout.addLayout(top)
        self.hero = Banner()
        self.hero.connect_button = button("Connect server", self.pair, True)
        self.hero.connect_button.setParent(self.hero)
        self.hero.connect_button.adjustSize()
        layout.addWidget(self.hero)
        filters = QHBoxLayout()
        self.heading = label("Collection", "section")
        filters.addWidget(self.heading)
        filters.addStretch()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search games…")
        self.search.setClearButtonEnabled(True)
        self.search.setMaximumWidth(235)
        self.search.textChanged.connect(self.populate)
        filters.addWidget(self.search)
        self.filter = QComboBox()
        self.filter.addItems(["All games", "Installed", "Updates"])
        self.filter.currentIndexChanged.connect(self.populate)
        filters.addWidget(self.filter)
        self.filters = QWidget()
        filters.setContentsMargins(0, 0, 0, 0)
        self.filters.setLayout(filters)
        layout.addWidget(self.filters)
        self.list = QListWidget()
        self.list.setViewMode(QListView.ViewMode.IconMode)
        self.list.setResizeMode(QListView.ResizeMode.Adjust)
        self.list.setMovement(QListView.Movement.Static)
        self.list.setItemDelegate(Covers(self.list))
        self.list.currentItemChanged.connect(self.detail)
        self.list.setAccessibleName("Game collection")
        layout.addWidget(self.list, 1)
        self.empty = label()
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.empty, 1)
        self.bar = QFrame()
        self.bar.setObjectName("bar")
        row = QHBoxLayout(self.bar)
        info = QVBoxLayout()
        self.title = label("", "brand")
        self.description = label("", "muted")
        self.description.setWordWrap(True)
        info.addWidget(self.title)
        info.addWidget(self.description)
        self.save_row = QWidget()
        self.save_row.setStyleSheet("background:transparent")
        saves = QHBoxLayout(self.save_row)
        saves.setContentsMargins(0, 0, 0, 0)
        self.save_light = label()
        self.save_text = label("", "muted")
        self.save_text.setWordWrap(True)
        saves.addWidget(self.save_light)
        saves.addWidget(self.save_text, 1)
        self.sync_button = button("Sync now", lambda: self.act("Sync"))
        saves.addWidget(self.sync_button)
        info.addWidget(self.save_row)
        row.addLayout(info, 1)
        self.more = QToolButton()
        self.more.setText("Manage")
        self.more.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.menu = QMenu(self.more)
        self.menu.addAction("Play installed version", lambda: self.act("Play"))
        self.menu.addAction("Save folders…", self.save_folders)
        self.menu.addAction("Repair Steam shortcut and artwork", lambda: self.act("Repair Steam shortcut"))
        self.menu.addAction("Download in full", lambda: self.act("Full download"))
        self.menu.addAction("Uninstall game", lambda: self.act("Uninstall"))
        self.more.setMenu(self.menu)
        row.addWidget(self.more)
        self.action = button("", self.primary, True)
        row.addWidget(self.action)
        layout.addWidget(self.bar)
        self.status = label("", "muted")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.download_bar = QProgressBar()
        self.download_bar.setAccessibleName("Game download progress")
        self.download_bar.setFormat("Downloading  %p%")
        self.download_bar.hide()
        layout.addWidget(self.download_bar)
        self.events.download_percent.connect(self.show_download_percent)
        self.populate()
        # Games started from Steam sync in another process, so look for changes regularly.
        self.save_timer = QTimer(self)
        self.save_timer.timeout.connect(self.check_saves)
        self.save_timer.start(10_000)
        if settings()["key"]:
            QTimer.singleShot(0, lambda: self.job(load_library, "Loading library…"))

    def check_saves(self) -> None:
        """Read every installed game's sync status on a background thread."""
        if not settings()["key"]:
            return
        if self.checking:
            # The running check may predate this request, so follow it with another.
            self.recheck = True
            return
        self.checking = True
        installed = dict(self.installed)

        def run() -> None:
            statuses = {}
            for gid, local in installed.items():
                try:
                    statuses[gid] = sync_status(
                        HOME / "games" / gid, Path(local["path"]), local["game"]
                    )
                except Exception as error:
                    statuses[gid] = {"level": "red", "text": f"Sync failed · {error}"}
            # The window may have closed in the meantime.
            with suppress(RuntimeError):
                self.events.saves_checked.emit(statuses)

        threading.Thread(target=run, daemon=True).start()

    def show_saves(self, statuses: dict[str, SyncStatus]) -> None:
        """Show the overall sync indicator, and the one for the selected game."""
        self.checking = False
        if self.recheck:
            self.recheck = False
            self.check_saves()
            return
        self.saves = statuses
        summary = sync_summary(statuses.values(), self.online)
        set_light(self.sync_light, summary["level"])
        self.sync_text.setText(summary["text"])
        tip = "\n".join(
            f"{self.games[gid]['name']}: {status['text']}"
            for gid, status in statuses.items()
            if gid in self.games
        )
        self.sync_light.setToolTip(tip)
        self.sync_text.setToolTip(tip)
        self.show_selected_save()

    def show_selected_save(self) -> None:
        gid = self.selected()
        status = self.saves.get(gid) if gid in self.installed else None
        self.save_row.setVisible(bool(status))
        if status:
            set_light(self.save_light, status["level"])
            self.save_text.setText("Saves: " + status["text"])

    def show_download_percent(self, percent: int) -> None:
        """Update the progress bar. A negative value hides it."""
        self.download_bar.setVisible(percent >= 0)
        if percent >= 0:
            self.download_bar.setValue(percent)

    def show_status(self, text: str) -> None:
        self.status.setText(text)
        self.status.setVisible(bool(text))

    def state_text(self, gid: str) -> str:
        """Describe whether a game is installed. Other methods also compare this text."""
        if gid not in self.installed:
            return "Available to install"
        if self.installed[gid]["game"]["revision"] != self.games[gid]["revision"]:
            return "Update available"
        return "Installed"

    def card_text(self, gid: str) -> str:
        """Return the status for a game's card, including its place in the queue."""
        if gid == self.installing:
            return "Installing…"
        if gid in self.queue:
            return f"Queued · {self.queue.index(gid) + 1} of {len(self.queue)}"
        return self.state_text(gid)

    def refresh_cards(self) -> None:
        """Update the status on each card without rebuilding the list."""
        for row in range(self.list.count()):
            item = self.list.item(row)
            gid = item.data(Qt.ItemDataRole.UserRole)
            text = self.card_text(gid)
            item.setData(Qt.ItemDataRole.UserRole + 1, text)
            item.setToolTip(self.games[gid]["name"] + " · " + text)

    def selected(self) -> str | None:
        """Return the ID of the selected game."""
        item = self.list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def populate(self, *_: Any) -> None:
        """Rebuild the list using the current search and filter, keeping the selection."""
        config = settings()
        preferences = QSettings("Home Arcade", "Desktop")
        previous = self.selected()
        # On the first load, restore the game selected last time, for the same server.
        if not previous and preferences.value("library/server") == config["server"] and preferences.value("library/account") == config.get("account", ""):
            previous = preferences.value("library/game")
        self.list.clear()
        current = 0
        for gid, g in sorted(
            self.games.items(), key=lambda pair: pair[1]["name"].casefold()
        ):
            state = self.state_text(gid)
            if self.search.text().casefold() not in g["name"].casefold():
                continue
            if self.filter.currentIndex() == 1 and gid not in self.installed:
                continue
            if self.filter.currentIndex() == 2 and state != "Update available":
                continue
            item = QListWidgetItem(g["name"])
            item.setData(Qt.ItemDataRole.UserRole, gid)
            item.setData(Qt.ItemDataRole.UserRole + 1, self.card_text(gid))
            item.setData(
                Qt.ItemDataRole.DecorationRole,
                QPixmap(str(self.images[gid])) if gid in self.images else QPixmap(),
            )
            item.setToolTip(g["name"] + " · " + self.card_text(gid))
            if gid == previous:
                current = self.list.count()
            self.list.addItem(item)
        count = self.list.count()
        self.list.setVisible(bool(count))
        paired = bool(settings()["key"])
        self.filters.setVisible(paired)
        self.empty.setVisible(paired and not count)
        self.layout().setStretchFactor(self.hero, 0 if paired else 1)
        self.hero.title = "Game library" if paired else "Connect your library"
        self.hero.connect_button.setVisible(not paired)
        self.refresh.setVisible(paired)
        self.settings_button.setVisible(paired)
        self.sync_light.setVisible(paired)
        self.sync_text.setVisible(paired)
        self.bar.setVisible(paired)

        if count:
            self.list.setCurrentRow(current)
        self.empty.setText(
            "No matching games."
            if self.games
            else "Games published on your server will appear here."
        )
        self.hero.caption = (
            f"{len(self.games)} games   /   {len(self.installed)} installed"
            if self.games
            else (
                "Your personal game collection"
                if paired
                else "Pair with your server to browse and install games."
            )
        )
        self.hero.update()
        self.show_status(self.status.text())
        self.detail()

    def detail(self, *_: Any) -> None:
        """Update the bar for the selected game, including what its button does."""
        gid = self.selected()
        paired = bool(settings()["key"])
        if gid:
            g = self.games[gid]
            self.title.setText(g["name"])
            self.description.setText(
                f"Version {g['version']}   ·   {g['description']}"
                if g["description"]
                else f"Version {g['version']}"
            )
            self.action.setText(
                {
                    "Installed": "Play game",
                    "Update available": "Install update",
                    "Available to install": "Install game",
                }[self.state_text(gid)]
            )
        else:
            self.title.setText(
                "Server connected"
                if self.online
                else ("Library offline" if paired else "Connect your server")
            )
            self.description.setText(
                "Publish games in the server dashboard."
                if self.online
                else "Open settings to pair with a server on your network."
            )
            self.action.setText("Open dashboard" if self.online else "Settings")
        if gid in self.installed and not self.online:
            self.action.setText("Play game")
        self.more.setVisible(bool(gid and gid in self.installed))
        enabled = not self.busy and (not gid or self.online or gid in self.installed)
        if self.busy and gid:
            if gid == self.installing:
                self.action.setText("Installing…")
            elif gid in self.queue:
                self.action.setText("Remove from queue")
                enabled = True
            elif self.can_queue(gid):
                self.action.setText(
                    "Queue update" if gid in self.installed else "Add to queue"
                )
                enabled = True
        self.action.setEnabled(enabled)
        self.more.setEnabled(not self.busy)
        self.sync_button.setEnabled(not self.busy)
        self.settings_button.setEnabled(not self.busy)
        self.refresh.setEnabled(not self.busy and paired)
        self.update_button.setEnabled(not self.busy and not self.updating_app)
        self.show_selected_save()

    def can_queue(self, gid: str) -> bool:
        return (
            self.online
            and gid != self.installing
            and self.state_text(gid) != "Installed"
        )

    def toggle_queue(self, gid: str) -> None:
        if gid in self.queue:
            self.queue.remove(gid)
        elif self.can_queue(gid):
            self.queue.append(gid)
        self.refresh_cards()
        self.detail()

    def finish(self, message: str) -> None:
        """End the current job, then start the next queued install, if any."""
        self.download_bar.hide()
        self.busy = False
        self.installing = None
        while self.queue:
            gid = self.queue.pop(0)
            if gid in self.games and self.state_text(gid) != "Installed":
                self.install(gid)
                return
        if self.failures:
            message = "\n".join([*self.failures, *([message] if message else [])])
            self.failures = []
        self.refresh_cards()
        self.detail()
        self.show_status(message)

    def primary(self) -> None:
        """Handle the main button, whose action depends on the selected game."""
        gid = self.selected()
        if self.busy:
            if gid:
                self.toggle_queue(gid)
        elif not gid:
            if self.online and settings()["server"]:
                QDesktopServices.openUrl(QUrl(settings()["server"]))
            else:
                self.pair()
        elif gid in self.installed and (
            self.state_text(gid) == "Installed" or not self.online
        ):
            self.act("Play")
        else:
            self.act("Install")

    def pair(self) -> None:
        dialog = Pair(self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.job(load_library, "Loading library…")

    def job(self, fn: Callable[[Report], object], message: str) -> None:
        """Run fn on a background thread. It must return the result of load_library."""
        if self.busy:
            return
        self.busy = True
        self.detail()
        self.show_status(message)

        def run() -> None:
            try:
                self.events.success.emit(fn(self.events.progress.emit))
            except Exception as e:
                self.events.failed.emit(str(e) or type(e).__name__)

        # Not a daemon thread, so Python waits for an install to finish instead of killing it.
        threading.Thread(target=run, daemon=False).start()

    def loaded(self, result: LibraryData) -> None:
        self.games, self.installed, self.images, self.online, notice = result
        self.populate()
        self.check_saves()
        self.finish(notice)
        if self.online:
            self.check_app()

    def check_app(self) -> None:
        """Ask the server on a background thread whether it offers a newer version of this app."""
        server = settings()["server"]

        def run() -> None:
            try:
                update = appupdate.offered(server, appupdate.platform())
            except (requests.RequestException, ValueError, AttributeError, TypeError):
                update = None
            with suppress(RuntimeError):
                self.events.app_checked.emit(update)

        threading.Thread(target=run, daemon=True).start()

    def show_app_update(self, update: dict[str, str] | None) -> None:
        self.app_update = update
        if update:
            self.update_button.setText(f"Update to v{update['version']}")
            self.update_button.setToolTip(
                f"Your server offers Home Arcade v{update['version']}. "
                f"This app is v{appupdate.current()}."
            )
        self.update_button.setVisible(bool(update))

    def update_app(self) -> None:
        """Download the newer app from the server, start its installer and close."""
        update = self.app_update
        if not update or self.busy or self.updating_app:
            return
        if self.queue:
            QMessageBox.information(
                self, "Update app", "Wait for the install queue to finish, then update."
            )
            return
        if (
            QMessageBox.question(
                self,
                "Update app",
                f"Download Home Arcade v{update['version']} from your server and install it? "
                + (
                    "Home Arcade closes, then the installer opens."
                    if os.name == "nt"
                    else "Home Arcade closes and reopens with the new version."
                ),
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self.updating_app = True
        self.update_button.setEnabled(False)
        self.show_status("Downloading the Home Arcade update…")
        server = settings()["server"]

        def run() -> None:
            try:
                appupdate.start_update(server, update)
                error = ""
            except (OSError, ValueError, requests.RequestException) as e:
                error = str(e) or type(e).__name__
            with suppress(RuntimeError):
                self.events.app_downloaded.emit(error)

        threading.Thread(target=run, daemon=True).start()

    def app_downloaded(self, error: str) -> None:
        if error:
            self.updating_app = False
            self.update_button.setEnabled(not self.busy)
            self.show_status(f"Update failed · {error}")
            return
        self.close()
        QApplication.quit()

    def failed(self, msg: str) -> None:
        if self.installing:
            # Keep the reason visible after later queued installs finish.
            name = self.games[self.installing]["name"]
            self.failures.append(f"{name} · {msg}")
            msg = ""
        self.finish(msg)

    def install(self, gid: str, full: bool = False) -> None:
        name = self.games[gid]["name"]

        def run(report: Report) -> LibraryData:
            Client().install(
                gid,
                full,
                lambda text: report(f"{name}: {text}"),
                progress=self.events.download_percent.emit,
            )
            return load_library(report, {gid})

        self.installing = gid
        self.job(run, f"Installing {name}…")
        self.refresh_cards()

    def act(self, action: str) -> None:
        """Perform an action from the menu or main button on the selected game."""
        gid = self.selected()
        if not gid or self.busy:
            return
        if action in ("Install", "Full download"):
            return self.install(gid, action == "Full download")
        if (
            action == "Uninstall"
            and QMessageBox.question(
                self,
                "Uninstall game",
                f"Remove {self.games[gid]['name']} from this device? Configured saves sync first. New or changed game files are kept in a recovery folder beside the installation.",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return

        def run(report: Report) -> LibraryData:
            c = Client()
            if action == "Play":
                c.play(gid)
            elif action == "Sync":
                c.sync(gid)
                # The sync above is enough, so don't repeat it.
                return load_library(report, ())
            elif action == "Repair Steam shortcut":
                c.repair_shortcut(gid)
            else:
                c.uninstall(gid)
            return load_library(report, {gid})

        self.job(run, "Syncing saves…" if action == "Sync" else action + "…")

    def save_folders(self) -> None:
        """Let the user see and change where the selected game's saves are."""
        gid = self.selected()
        if not gid or self.busy or gid not in self.installed:
            return
        dialog = SaveFolders(self, HOME / "games" / gid, self.installed[gid])
        if not self.online:
            dialog.read_only("Connect to the server to change these folders.")
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        rules = dialog.rules

        def run(report: Report) -> LibraryData:
            Client().set_saves(gid, rules)
            return load_library(report, ())

        self.job(run, "Saving and syncing…")

    def closeEvent(self, event: QCloseEvent) -> None:
        """Refuse to close during a job. Otherwise remember the selected game."""
        if self.busy:
            self.show_status("Wait for the current operation to finish before closing.")
            event.ignore()
        else:
            gid = self.selected()
            if gid:
                preferences = QSettings("Home Arcade", "Desktop")
                config = settings()
                preferences.setValue("library/server", config["server"])
                preferences.setValue("library/account", config.get("account", ""))
                preferences.setValue("library/game", gid)
            event.accept()


def integrate_appimage() -> None:
    """On Linux, copy the AppImage to a permanent place and add it to the application menu."""
    source = os.environ.get("APPIMAGE")
    if not source or not getattr(sys, "frozen", False):
        return
    # Keep Steam targets stable even if the downloaded release is later removed.
    data = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
    target = data / "homearcade-app/HomeArcade.AppImage"
    target.parent.mkdir(parents=True, exist_ok=True)
    if Path(source).resolve() != target.resolve():
        import tempfile

        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as f:
            tmp = Path(f.name)
        try:
            shutil.copy2(source, tmp)
            tmp.chmod(0o755)
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)
    os.environ["APPIMAGE"] = str(target)
    icon = target.parent / "homearcade.png"
    shutil.copyfile(ASSETS / "homearcade.png", icon)
    # The desktop entry format has its own quoting rules for Exec lines.
    escaped = (
        str(target)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
        .replace("%", "%%")
    )
    atomic(
        data / "applications/homearcade.desktop",
        (
            "[Desktop Entry]\nType=Application\nName=Home Arcade\nCategories=Game;\n"
            f'Exec="{escaped}"\nIcon={icon}\nTerminal=false\n'
        ).encode(),
    )


def desktop() -> None:
    """Start the desktop app and run it until the window closes."""
    app = QApplication.instance() or QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setApplicationName("Home Arcade")
    app.setWindowIcon(QIcon(str(ASSETS / "homearcade.png")))
    QFontDatabase.addApplicationFont(str(ASSETS / "BarlowCondensed-SemiBold.ttf"))
    app.setStyleSheet(STYLE)
    integrate_appimage()
    window = Library()
    window.show()
    app.exec()
