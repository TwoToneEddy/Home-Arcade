"""Optional one-way backup of save history to the user's Google Drive.

The server signs in with Google's flow for devices without a browser: it shows a code, which
the user enters on any other device. The user supplies their own OAuth client, as a secret
shipped with open source software would not be one. The drive.file permission only reveals
files that this OAuth client created.

Each snapshot in the save history becomes one ZIP in "Home Arcade saves/<game>/". Nothing is
ever read back from Drive, and nothing there is changed or deleted.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import requests

SCOPE = "https://www.googleapis.com/auth/drive.file"
DEVICE_URL = "https://oauth2.googleapis.com/device/code"
TOKEN_URL = "https://oauth2.googleapis.com/token"
FILES_URL = "https://www.googleapis.com/drive/v3/files"
UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER = "application/vnd.google-apps.folder"
TIMEOUT = (10, 300)
RETRY_SECONDS = 15 * 60


class DriveError(Exception):
    """A problem worded for the settings page."""


def check(response: requests.Response) -> Any:
    """Return a reply's JSON, or raise DriveError with Google's explanation."""
    try:
        data = response.json()
    except ValueError:
        data = {}
    if response.ok:
        return data
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict):  # Drive's format.
        message = error.get("message")
    else:  # The sign-in service's format.
        message = data.get("error_description") or error if isinstance(data, dict) else None
    raise DriveError(f"Google replied: {message or f'HTTP {response.status_code}'}")


class Drive:
    """Holds the connection settings, and uploads new snapshots on a background thread."""

    def __init__(self, db: Path, saves: Path) -> None:
        self.db = db
        self.saves = saves
        self.wake = threading.Event()
        # Guards config and pending, which web requests and the worker both change.
        self.lock = threading.Lock()
        # The sign-in that is waiting for the user, if any. Not kept across restarts.
        self.pending: dict[str, Any] | None = None
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("CREATE TABLE IF NOT EXISTS drive_saves(id INTEGER PRIMARY KEY)")
            row = con.execute("SELECT value FROM web_settings WHERE name='drive'").fetchone()
        # client_id, client_secret, refresh_token, time (of the last success) and error.
        self.config: dict[str, Any] = json.loads(row[0]) if row else {}

    def store(self, **changes: Any) -> None:
        """Change and save the settings. The caller holds the lock."""
        self.config.update(changes)
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute(
                "REPLACE INTO web_settings VALUES('drive', ?)", (json.dumps(self.config),)
            )

    def start(self) -> None:
        threading.Thread(target=self.run, daemon=True, name="drive-backup").start()

    def notify(self) -> None:
        """Say that there may be a new snapshot to upload."""
        self.wake.set()

    def status(self) -> dict[str, Any]:
        """Describe the backup for the settings page, leaving out the secrets."""
        with self.lock:
            config, pending = dict(self.config), self.pending
            if pending and pending["expires"] <= time.time():
                pending = None
        connected = bool(config.get("refresh_token"))
        waiting = len(self.missing()) if connected else 0
        if not connected:
            level = "off"
        elif config.get("error"):
            level = "red"
        else:
            level = "amber" if waiting else "green"
        return {
            "connected": connected,
            "configured": bool(config.get("client_id")),
            "pending": pending and {"code": pending["code"], "url": pending["url"]},
            "waiting": waiting,
            "error": config.get("error", ""),
            "level": level,
            "last": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(config["time"]))
            if config.get("time")
            else "",
        }

    def connect(self, client_id: str = "", client_secret: str = "") -> None:
        """Ask Google for a sign-in code. Blank values reuse the saved OAuth client."""
        client_id = client_id.strip() or self.config.get("client_id", "")
        client_secret = client_secret.strip() or self.config.get("client_secret", "")
        if not client_id or not client_secret:
            raise DriveError("Enter the client ID and client secret.")
        try:
            reply = check(
                requests.post(
                    DEVICE_URL, data={"client_id": client_id, "scope": SCOPE}, timeout=TIMEOUT
                )
            )
        except requests.RequestException as error:
            raise DriveError("Could not reach Google.") from error
        with self.lock:
            self.store(client_id=client_id, client_secret=client_secret, error="")
            self.pending = {
                "device_code": reply["device_code"],
                "code": reply["user_code"],
                "url": reply["verification_url"],
                "interval": reply.get("interval", 5),
                "expires": time.time() + reply["expires_in"],
            }
        self.wake.set()

    def cancel(self) -> None:
        """Stop waiting for a sign-in, keeping any existing connection."""
        with self.lock:
            self.pending = None

    def disconnect(self) -> None:
        """Forget the Google account. Files already in Drive stay there."""
        with self.lock:
            token = self.config.get("refresh_token")
            self.pending = None
            self.store(refresh_token="", error="", time=0)
            # The next account starts empty. The same one recognizes its existing files.
            with closing(sqlite3.connect(self.db)) as con, con:
                con.execute("DELETE FROM drive_saves")
        if token:
            try:
                requests.post(
                    "https://oauth2.googleapis.com/revoke", data={"token": token}, timeout=10
                )
            except requests.RequestException:
                pass  # It can also be removed from the Google account's own settings.

    def run(self) -> None:
        """Finish sign-ins and upload snapshots until the server stops."""
        while True:
            with self.lock:
                pending = self.pending
            self.wake.wait(pending["interval"] if pending else RETRY_SECONDS)
            self.wake.clear()
            try:
                if pending:
                    self.poll(pending)
                self.upload()
            except Exception as error:
                # Nothing may end this thread, or backups would silently stop.
                message = (
                    "Could not reach Google."
                    if isinstance(error, requests.RequestException)
                    else str(error) or type(error).__name__
                )
                with self.lock:
                    self.store(error=message)

    def poll(self, pending: dict[str, Any]) -> None:
        """Check whether the user has entered the code yet."""
        if pending["expires"] <= time.time():
            with self.lock:
                if self.pending is pending:
                    self.pending = None
            return
        try:
            response = requests.post(
                TOKEN_URL,
                data={
                    "client_id": self.config["client_id"],
                    "client_secret": self.config["client_secret"],
                    "device_code": pending["device_code"],
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                },
                timeout=TIMEOUT,
            )
            problem = "" if response.ok else response.json().get("error", "")
        except (requests.RequestException, ValueError):
            return  # Try again until the code expires.
        if problem == "authorization_pending":
            return
        if problem == "slow_down":
            pending["interval"] += 5
            return
        with self.lock:
            # The user may have cancelled or restarted while we waited for the reply.
            if self.pending is not pending:
                return
            self.pending = None
            if problem == "expired_token":
                return
            if not problem:
                self.store(refresh_token=check(response)["refresh_token"], error="")
                return
        if problem == "access_denied":
            raise DriveError("Access was declined in Google.")
        check(response)

    def missing(self) -> list[dict[str, Any]]:
        """Return the snapshots that are not in Drive yet, oldest first."""
        with closing(sqlite3.connect(self.db)) as con:
            con.row_factory = sqlite3.Row
            return [
                dict(row)
                for row in con.execute(
                    "SELECT s.id, s.game, s.blob, s.label, s.created, g.data FROM saves s "
                    "LEFT JOIN games g ON g.id=s.game "
                    "WHERE s.id NOT IN (SELECT id FROM drive_saves) ORDER BY s.id"
                )
            ]

    def upload(self) -> None:
        """Upload every snapshot that is not in Drive yet."""
        with self.lock:
            config = dict(self.config)
        token = config.get("refresh_token")
        if not token:
            return
        snapshots = self.missing()
        if not snapshots and not config.get("error"):
            return
        response = requests.post(
            TOKEN_URL,
            data={
                "client_id": config["client_id"],
                "client_secret": config["client_secret"],
                "refresh_token": token,
                "grant_type": "refresh_token",
            },
            timeout=TIMEOUT,
        )
        if response.status_code == 400 and "invalid_grant" in response.text:
            raise DriveError("Google sign-in has expired. Connect Google Drive again.")
        session = requests.Session()
        session.headers["Authorization"] = "Bearer " + check(response)["access_token"]
        folders: dict[str, str] = {}
        for save in snapshots:
            self.upload_one(session, save, folders)
            with self.lock:
                # Stop if the user disconnected or changed account during the upload.
                if self.config.get("refresh_token") != token:
                    return
                with closing(sqlite3.connect(self.db)) as con, con:
                    con.execute("INSERT OR IGNORE INTO drive_saves VALUES(?)", (save["id"],))
                self.store(time=time.time(), error="")
        with self.lock:
            if self.config.get("refresh_token") == token:
                self.store(error="")

    def find(self, session: requests.Session, marker: str) -> str | None:
        """Return the ID of the file or folder that we created with this marker."""
        query = (
            f"appProperties has {{ key='homearcade' and value='{marker}' }} and trashed=false"
        )
        found = check(
            session.get(FILES_URL, params={"q": query, "fields": "files(id)"}, timeout=TIMEOUT)
        )
        return found["files"][0]["id"] if found["files"] else None

    def folder(self, session: requests.Session, marker: str, name: str, parent: str) -> str:
        """Return a folder's ID, creating it if needed.

        The marker finds it again even if the user renames or moves it.
        """
        existing = self.find(session, marker)
        if existing:
            return existing
        body = {
            "name": name,
            "mimeType": FOLDER,
            "parents": [parent],
            "appProperties": {"homearcade": marker},
        }
        return check(session.post(FILES_URL, json=body, timeout=TIMEOUT))["id"]

    def upload_one(
        self, session: requests.Session, save: dict[str, Any], folders: dict[str, str]
    ) -> None:
        """Upload one snapshot. folders remembers folder IDs during one round of uploads."""
        # If we stopped before recording an upload, this avoids sending it twice.
        marker = f"save-{save['id']}-{save['blob'][:32]}"
        if self.find(session, marker):
            return
        gid = save["game"]
        if gid not in folders:
            if "" not in folders:
                folders[""] = self.folder(session, "root", "Home Arcade saves", "root")
            name = json.loads(save["data"])["name"] if save["data"] else f"Removed game {gid[:8]}"
            folders[gid] = self.folder(session, "game-" + gid, name, folders[""])
        path = self.saves / save["blob"]
        stamp = save["created"].replace(":", "-")
        body = {
            "name": f"{stamp} UTC - Save {save['id']} - {save['label']}.zip",
            "parents": [folders[gid]],
            "appProperties": {"homearcade": marker},
        }
        started = session.post(
            UPLOAD_URL,
            params={"uploadType": "resumable"},
            json=body,
            headers={"X-Upload-Content-Type": "application/zip"},
            timeout=TIMEOUT,
        )
        check(started)
        with path.open("rb") as data:
            check(
                session.put(
                    started.headers["Location"],
                    data=data,
                    headers={"Content-Type": "application/zip"},
                    timeout=TIMEOUT,
                )
            )
