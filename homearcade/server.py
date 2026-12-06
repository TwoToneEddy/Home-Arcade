import argparse
import hmac
import io
import os
import json
import secrets
import sqlite3
import uuid
import zipfile
from contextlib import closing
from ipaddress import ip_address
from pathlib import Path

from flask import (
    Flask,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from waitress import serve
from PIL import Image

from . import runtimes
from .common import advertise, digest, inside, relative


def create_app(roots, state, token):
    roots = [Path(r).resolve(strict=True) for r in roots]
    state = Path(state).resolve()
    if any(
        not r.is_dir() or state.is_relative_to(r) or r.is_relative_to(state)
        for r in roots
    ):
        raise ValueError("Choose separate library and server data directories")
    saves = state / "saves"
    saves.mkdir(parents=True, exist_ok=True)
    app = Flask(__name__)
    app.secret_key = token
    app.config.update(
        MAX_CONTENT_LENGTH=512 * 1024**2, SESSION_COOKIE_SAMESITE="Strict"
    )
    db = state / "library.sqlite"
    with closing(sqlite3.connect(db)) as con:
        con.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS games(id TEXT PRIMARY KEY, data TEXT, manifest TEXT);
        CREATE TABLE IF NOT EXISTS saves(id INTEGER PRIMARY KEY, game TEXT, blob TEXT,
          parent INTEGER, label TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS heads(game TEXT PRIMARY KEY, id INTEGER);
        """)

    def rows(sql, *args):
        with closing(sqlite3.connect(db)) as con:
            con.row_factory = sqlite3.Row
            return [dict(r) for r in con.execute(sql, args)]

    def game(gid):
        result = rows("SELECT data FROM games WHERE id=?", gid)
        if not result:
            abort(404)
        return json.loads(result[0]["data"])

    def folder(g):
        return inside(roots[g["root"]], g["folder"])

    @app.before_request
    def auth():
        if not ip_address(request.remote_addr).is_private:
            abort(403)
        if request.path.startswith("/api/"):
            if not hmac.compare_digest(
                request.headers.get("Authorization", "").encode(),
                ("Bearer " + token).encode(),
            ):
                abort(401)
        elif request.endpoint not in {"login", "static", "clients", "download_client"}:
            if not session.get("admin"):
                return redirect(url_for("login"))
            if request.method == "POST" and request.form.get("csrf") != session["csrf"]:
                abort(403)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            if not hmac.compare_digest(request.form["token"].encode(), token.encode()):
                return render_template(
                    "login.html", error="That pairing key did not match. Try again."
                ), 403
            session.update(admin=True, csrf=secrets.token_hex(24))
            return redirect("/")
        return render_template("login.html")

    def catalog():
        return [
            json.loads(r["data"]) for r in rows("SELECT data FROM games ORDER BY rowid")
        ]

    installers = {
        "windows": "HomeArcade-Setup.exe",
        "bazzite": "HomeArcade.AppImage",
        "decky": "HomeArcade-Decky.zip",
    }
    downloads = Path(
        os.environ.get(
            "HOMEARCADE_CLIENT_DIR",
            Path(__file__).resolve().parents[1] / "dist/clients",
        )
    )

    @app.get("/clients")
    def clients():
        return render_template(
            "clients.html",
            available={k: (downloads / v).is_file() for k, v in installers.items()},
        )

    @app.get("/clients/<platform>/download")
    def download_client(platform):
        if (
            platform not in installers
            or not (downloads / installers[platform]).is_file()
        ):
            abort(404)
        return send_file(downloads / installers[platform], as_attachment=True)

    @app.get("/artwork/<gid>")
    def artwork(gid):
        g = game(gid)
        name = g["art"].get("cover") or g["art"].get("banner")
        if not name:
            abort(404)
        try:
            with Image.open(inside(folder(g), name)) as im:
                im.thumbnail((600, 800))
                data = io.BytesIO()
                im.convert("RGB").save(data, format="WEBP", quality=82)
        except (ValueError, OSError):
            abort(404)
        data.seek(0)
        return send_file(data, mimetype="image/webp", max_age=3600)

    @app.get("/")
    def index():
        return render_template("index.html", games=catalog(), roots=roots)

    @app.route("/edit/", defaults={"gid": None}, methods=["GET", "POST"])
    @app.route("/edit/<gid>", methods=["GET", "POST"])
    def edit(gid):
        g = game(gid) if gid else {}
        if request.method == "GET":
            history = rows("SELECT * FROM saves WHERE game=? ORDER BY id DESC", gid)
            head = rows("SELECT id FROM heads WHERE game=?", gid)
            return render_template(
                "edit.html",
                g=g,
                roots=roots,
                history=history,
                head=head[0]["id"] if head else None,
            )
        try:
            f = request.form
            gid = gid or uuid.uuid4().hex
            runtime = f.get("runtime", "windows")
            if runtime not in ("windows", *runtimes.ASSETS):
                raise ValueError("Unknown launch method")
            g = {
                "runtime": runtime,
                "id": gid,
                "name": f["name"].strip(),
                "version": f["version"].strip(),
                "root": int(f["root"]),
                "folder": relative(f["folder"]),
                "exe": relative(f["exe"]) if runtime == "windows" else "",
                "description": f["description"],
                "args": json.loads(f["args"] or "[]"),
                "prerequisites": json.loads(f["prerequisites"] or "[]"),
                "saves": f["saves"].splitlines(),
                "revision": uuid.uuid4().hex,
                "art": {
                    k: relative(f[k])
                    for k in ("cover", "banner", "logo", "icon")
                    if f.get(k)
                },
            }
            if not (g["name"] and g["version"] and 0 <= g["root"] < len(roots)):
                raise ValueError("Enter a name, version and valid library")
            base = folder(g)
            if not isinstance(g["args"], list) or not all(
                isinstance(x, str) for x in g["args"]
            ):
                raise ValueError("Launch arguments must be an array of strings")
            if not isinstance(g["prerequisites"], list):
                raise ValueError("Prerequisites must be an array")
            required = list(g["art"].values())
            if runtime == "windows":
                required.append(g["exe"])
            for p in g["prerequisites"]:
                required.append(relative(p["exe"]))
                if not isinstance(p.get("args", []), list) or not all(
                    isinstance(x, str) for x in p.get("args", [])
                ):
                    raise ValueError("Invalid prerequisite arguments")
            for rule in g["saves"]:
                anchor, sub = rule.split("/", 1)
                if anchor not in (
                    "GAME",
                    "DOCUMENTS",
                    "SAVEDGAMES",
                    "LOCALAPPDATA",
                    "APPDATA",
                ):
                    raise ValueError("Unknown save location")
                relative(sub)
            files = {}
            folded = set()
            for path in sorted(base.rglob("*")):
                if path.is_symlink():
                    raise ValueError(f"Library contains a symbolic link: {path.name}")
                if path.is_file():
                    name = relative(path.relative_to(base).as_posix())
                    if name.casefold() in folded:
                        raise ValueError(f"Windows filename collision: {name}")
                    folded.add(name.casefold())
                    files[name] = [path.stat().st_size, digest(path)]
            if runtime != "windows":
                g["game_input"] = runtimes.game_input(runtime, files)
            if any(p not in files for p in required):
                raise ValueError("A configured executable or artwork file is missing")
            with closing(sqlite3.connect(db)) as con, con:
                con.execute(
                    "REPLACE INTO games VALUES(?,?,?)",
                    (gid, json.dumps(g), json.dumps(files)),
                )
        except (OSError, ValueError, IndexError, KeyError, TypeError) as e:
            abort(400, str(e))
        return redirect("/")

    @app.post("/remove/<gid>")
    def remove(gid):
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("DELETE FROM games WHERE id=?", (gid,))
        return redirect("/")

    @app.get("/api/games")
    def games():
        return jsonify(catalog())

    @app.get("/api/<gid>/manifest")
    def manifest(gid):
        records = rows("SELECT data,manifest FROM games WHERE id=?", gid)
        if not records:
            abort(404)
        r = records[0]
        return jsonify(game=json.loads(r["data"]), files=json.loads(r["manifest"]))

    @app.get("/api/<gid>/files/<path:name>")
    def file(gid, name):
        g = game(gid)
        try:
            path = inside(folder(g), name)
        except ValueError:
            abort(404)
        if not path.is_file():
            abort(404)
        return send_file(path, conditional=True)

    @app.get("/api/<gid>/head")
    def head(gid):
        result = rows("SELECT id FROM heads WHERE game=?", gid)
        return jsonify(result[0]["id"] if result else 0)

    @app.get("/api/<gid>/snapshot/<int:rev>")
    def snapshot(gid, rev):
        result = rows("SELECT blob FROM saves WHERE game=? AND id=?", gid, rev)
        if not result:
            abort(404)
        return send_file(saves / result[0]["blob"])

    @app.post("/api/<gid>/snapshot")
    def upload(gid):
        game(gid)
        parent = request.args.get("parent", type=int)
        if parent is None:
            abort(400)
        tmp = saves / uuid.uuid4().hex
        try:
            with tmp.open("wb") as out:
                while block := request.stream.read(1024**2):
                    out.write(block)
            with zipfile.ZipFile(tmp) as z:
                if sum(i.file_size for i in z.infolist()) > 2 * 1024**3:
                    abort(413)
                for i in z.infolist():
                    relative(i.filename)
                if z.testzip():
                    abort(400)
            blob = digest(tmp)
            tmp.replace(saves / blob)
        except (zipfile.BadZipFile, ValueError):
            abort(400)
        finally:
            tmp.unlink(missing_ok=True)
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("BEGIN IMMEDIATE")
            previous = con.execute(
                "SELECT id,label FROM saves WHERE game=? AND parent=? AND blob=? "
                "AND label IN ('Uploaded','Conflict copy') ORDER BY id LIMIT 1",
                (gid, parent, blob),
            ).fetchone()
            if previous:
                return jsonify(id=previous[0], conflict=previous[1] == "Conflict copy")
            headrow = con.execute(
                "SELECT id FROM heads WHERE game=?", (gid,)
            ).fetchone()
            current = headrow[0] if headrow else 0
            conflict = parent != current
            rev = con.execute(
                "INSERT INTO saves(game,blob,parent,label) VALUES(?,?,?,?)",
                (gid, blob, parent, "Conflict copy" if conflict else "Uploaded"),
            ).lastrowid
            if not conflict:
                con.execute("REPLACE INTO heads VALUES(?,?)", (gid, rev))
        return jsonify(id=rev, conflict=conflict)

    @app.get("/history/<gid>/<int:rev>")
    def download_save(gid, rev):
        records = rows("SELECT blob FROM saves WHERE game=? AND id=?", gid, rev)
        if not records:
            abort(404)
        return send_file(
            saves / records[0]["blob"],
            as_attachment=True,
            download_name=f"{gid}-save-{rev}.zip",
        )

    @app.post("/restore/<gid>/<int:rev>")
    def restore(gid, rev):
        with closing(sqlite3.connect(db)) as con, con:
            cur = con.execute(
                """INSERT INTO saves(game,blob,parent,label)
              SELECT game,blob,id,'Restored' FROM saves WHERE game=? AND id=?""",
                (gid, rev),
            )
            if not cur.rowcount:
                abort(404)
            con.execute("REPLACE INTO heads VALUES(?,?)", (gid, cur.lastrowid))
        return redirect(url_for("edit", gid=gid))

    return app


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--library", action="append", required=True)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--bind", required=True)
    parser.add_argument("--port", type=int, default=48960)
    args = parser.parse_args()
    args.data.mkdir(parents=True, exist_ok=True)
    key = args.data / "pairing-key"
    if not key.exists():
        import os

        with os.fdopen(
            os.open(key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w"
        ) as f:
            f.write(secrets.token_urlsafe(32))
    app = create_app(args.library, args.data, key.read_text().strip())
    advertise(args.port)
    serve(app, host=args.bind, port=args.port, max_request_body_size=512 * 1024**2)


if __name__ == "__main__":
    main()
