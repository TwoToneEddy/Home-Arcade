"""Single administrator account and session secrets in the server's persistent state."""

import argparse
import hmac
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path

from werkzeug.security import check_password_hash, generate_password_hash


class Account:
    def __init__(self, state):
        self.db = state / "library.sqlite"
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute(
                "CREATE TABLE IF NOT EXISTS admin (id INTEGER PRIMARY KEY CHECK(id=1), username TEXT, hash TEXT, setup TEXT, signing TEXT NOT NULL)"
            )
            con.execute(
                "INSERT OR IGNORE INTO admin VALUES (1,NULL,NULL,?,?)",
                (secrets.token_urlsafe(24), secrets.token_hex(32)),
            )
            self.signing = con.execute("SELECT signing FROM admin").fetchone()[0]

    def details(self):
        with closing(sqlite3.connect(self.db)) as con:
            return con.execute("SELECT username,setup FROM admin").fetchone()

    def register(self, username, password, code):
        _, expected = self.details()
        if not expected or not hmac.compare_digest(expected.encode(), code.encode()):
            raise ValueError("The setup code did not match.")
        if not 1 <= len(username) <= 80 or not 10 <= len(password) <= 256:
            raise ValueError(
                "Enter a username and a password between 10 and 256 characters."
            )
        hashed = generate_password_hash(password, method="pbkdf2:sha256:600000")
        with closing(sqlite3.connect(self.db)) as con, con:
            if not con.execute(
                "UPDATE admin SET username=?,hash=?,setup=NULL WHERE setup=?",
                (username, hashed, expected),
            ).rowcount:
                raise ValueError("The administrator account has already been created.")

    def verify(self, username, password):
        with closing(sqlite3.connect(self.db)) as con:
            name, hashed = con.execute("SELECT username,hash FROM admin").fetchone()
        return bool(
            hashed
            and len(password) <= 256
            and check_password_hash(hashed, password)
            and username == name
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["setup-code", "reset"])
    parser.add_argument("--data", type=Path, default=Path("/var/lib/homearcade"))
    args = parser.parse_args()
    account = Account(args.data)
    if args.action == "reset":
        with closing(sqlite3.connect(account.db)) as con, con:
            con.execute(
                "UPDATE admin SET username=NULL,hash=NULL,setup=?,signing=?",
                (secrets.token_urlsafe(24), secrets.token_hex(32)),
            )
        print(
            "Restart the server before creating the replacement administrator account."
        )
    print(account.details()[1] or "An administrator account already exists.")


if __name__ == "__main__":
    main()
