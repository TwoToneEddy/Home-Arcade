"""LAN device approval. Only the requesting client keeps its bearer credential."""

from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
from time import time
from contextlib import closing
from pathlib import Path

from flask import Blueprint, abort, jsonify, redirect, render_template, request
from flask.typing import ResponseReturnValue


def fingerprint(credential: str) -> str:
    """Hash a device key. Only this hash is stored, so the database can't reveal the key."""
    return hashlib.sha256(credential.encode()).hexdigest()


class Pairing:
    """Stores pairing requests and approved devices, and provides the web routes for them."""

    def __init__(self, db: Path) -> None:
        self.db = db
        with closing(sqlite3.connect(db)) as con:
            con.executescript("""
                CREATE TABLE IF NOT EXISTS pairing_requests (
                    id TEXT PRIMARY KEY, proof TEXT NOT NULL, device TEXT NOT NULL,
                    address TEXT NOT NULL, expires REAL NOT NULL, status TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS paired_devices (proof TEXT PRIMARY KEY);
            """)

    def authorized(self, key: str) -> bool:
        """Return whether a key belongs to an approved device."""
        if not re.fullmatch(r"deck_[0-9a-f]{64}", key):
            return False
        with closing(sqlite3.connect(self.db)) as con:
            return (
                con.execute(
                    "SELECT 1 FROM paired_devices WHERE proof=?", (fingerprint(key),)
                ).fetchone()
                is not None
            )

    def pending(self) -> list[sqlite3.Row]:
        """Return the requests that are waiting for a decision."""
        with closing(sqlite3.connect(self.db)) as con:
            con.row_factory = sqlite3.Row
            return con.execute(
                "SELECT id, device, address FROM pairing_requests WHERE expires>? AND status='pending' ORDER BY expires",
                (time(),),
            ).fetchall()

    def routes(self) -> Blueprint:
        bp = Blueprint("pairing", __name__)

        @bp.post("/pair/request")
        def begin() -> ResponseReturnValue:
            """Record a new request, which expires after three minutes."""
            data = request.get_json()
            if not isinstance(data, dict):
                abort(400)
            proof, device = data.get("proof"), data.get("device")
            if not isinstance(proof, str) or not re.fullmatch(r"[0-9a-f]{64}", proof):
                abort(400)
            if not isinstance(device, str) or not 1 <= len(device.strip()) <= 80:
                abort(400)
            now = time()
            rid = secrets.token_hex(16)
            with closing(sqlite3.connect(self.db)) as con, con:
                con.execute("DELETE FROM pairing_requests WHERE expires<=?", (now,))
                # This route needs no login, so limit how many requests can pile up.
                if (
                    con.execute("SELECT count(*) FROM pairing_requests").fetchone()[0]
                    >= 128
                ):
                    abort(429)
                con.execute(
                    "INSERT INTO pairing_requests VALUES (?,?,?,?,?, 'pending')",
                    (rid, proof, device.strip(), request.remote_addr, now + 180),
                )
            return jsonify(id=rid, expires_in=180)

        @bp.post("/pair/<rid>/status")
        def status(rid: str) -> ResponseReturnValue:
            """Tell a device whether it has been approved, or cancel its request."""
            key = request.headers.get("Authorization", "").removeprefix("Bearer ")
            if not re.fullmatch(r"deck_[0-9a-f]{64}", key):
                abort(403)
            proof = fingerprint(key)
            with closing(sqlite3.connect(self.db)) as con, con:
                con.execute("BEGIN IMMEDIATE")
                row = con.execute(
                    "SELECT status FROM pairing_requests WHERE id=? AND proof=? AND expires>?",
                    (rid, proof, time()),
                ).fetchone()
                if not row:
                    return jsonify(status="expired")
                if request.args.get("cancel") == "1":
                    con.execute("DELETE FROM pairing_requests WHERE id=?", (rid,))
                    return jsonify(status="cancelled")
                # The device has proved that it holds the key, so it can now be trusted.
                if row[0] == "approved":
                    con.execute(
                        "INSERT OR IGNORE INTO paired_devices VALUES (?)", (proof,)
                    )
                return jsonify(status=row[0])

        @bp.get("/pair/requests")
        def listing() -> ResponseReturnValue:
            return render_template("pair_requests.html", requests=self.pending())

        @bp.post("/pair/<rid>/decision")
        def decide(rid: str) -> ResponseReturnValue:
            """Approve or deny a request from the web interface."""
            choice = request.form.get("decision")
            if choice not in {"approved", "denied"}:
                abort(400)
            with closing(sqlite3.connect(self.db)) as con, con:
                con.execute(
                    "UPDATE pairing_requests SET status=? WHERE id=? AND expires>? AND status='pending'",
                    (choice, rid, time()),
                )
            return redirect(
                "/settings" if request.form.get("page") == "settings" else "/"
            )

        return bp
