import argparse
import hmac
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import tarfile
import time
import uuid
import zipfile
from contextlib import closing, suppress
from ipaddress import ip_address
from pathlib import Path

import requests
from filelock import FileLock
from flask import (
    Flask,
    flash,
    Response,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from PIL import Image
from waitress import serve

from . import archives, metadata, runtimes, updates
from .common import SMALL_FILE_LIMIT, TAR_BATCH_FILES, advertise, digest, inside, relative
from .pairing import Pairing


def folder_manifest(base):
    files = {}
    folded = set()
    for path in sorted(base.rglob("*")):
        if path.is_symlink():
            raise ValueError(
                f"Library contains a symbolic link: {path.name}"
            )
        if path.is_file():
            name = relative(path.relative_to(base).as_posix())
            if name.casefold() in folded:
                raise ValueError(f"Windows filename collision: {name}")
            folded.add(name.casefold())
            files[name] = [path.stat().st_size, digest(path)]
    return files


def create_app(roots, state, token, imports=None):
    roots = [Path(r).resolve(strict=True) for r in roots]
    state = Path(state).resolve()
    if any(
        not r.is_dir() or state.is_relative_to(r) or r.is_relative_to(state)
        for r in roots
    ):
        raise ValueError("Choose separate library and server data directories")
    imports = Path(imports).resolve(strict=True) if imports else roots[0]
    if imports.is_relative_to(state) or state.is_relative_to(imports):
        raise ValueError("Choose separate archive and server data directories")
    uploads = state / "archive-uploads"
    saves = state / "saves"
    saves.mkdir(parents=True, exist_ok=True)
    app = Flask(__name__)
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
        CREATE TABLE IF NOT EXISTS web_settings(name TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)
        con.execute(
            "INSERT OR IGNORE INTO web_settings VALUES ('signing', ?)",
            (secrets.token_hex(32),),
        )
        app.secret_key = con.execute(
            "SELECT value FROM web_settings WHERE name='signing'"
        ).fetchone()[0]
        con.commit()

    pairing = Pairing(db)
    app.register_blueprint(pairing.routes())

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
            auth_header = request.headers.get("Authorization", "")
            if not hmac.compare_digest(
                auth_header.encode(), ("Bearer " + token).encode()
            ) and not (
                auth_header.startswith("Bearer ")
                and pairing.authorized(auth_header[7:])
            ):
                abort(401)
        elif request.method == "POST" and request.endpoint not in {
            "pairing.begin",
            "pairing.status",
        }:
            csrf = session.get("csrf")
            if not csrf or request.form.get("csrf") != csrf:
                abort(403)
        elif (
            request.endpoint in {"index", "edit", "settings"} and "csrf" not in session
        ):
            session["csrf"] = secrets.token_hex(24)

    @app.after_request
    def private_pages(response):
        if request.endpoint in {"settings", "pairing.listing"}:
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/login")
    def legacy_login():
        return redirect("/")

    @app.get("/health")
    def health():
        return "", 204

    @app.route("/settings", methods=["GET", "POST"])
    def settings():
        release = updates.release(state, refresh=request.method == "POST")
        tag = release.get("tag")
        newer = bool(tag and updates.number(tag) > updates.number(updates.CURRENT))
        error = release.get("error")
        if request.method == "POST" and request.form.get("action") == "install":
            if not error and newer and tag == request.form.get("tag"):
                try:
                    updates.exchange(state, "queue", tag)
                    return redirect("/settings")
                except ValueError as exc:
                    error = str(exc)
            else:
                error = (
                    error
                    or "The available release changed. Check the version and try again."
                )
        job = updates.exchange(state, "read")
        return render_template(
            "settings.html",
            current=updates.CURRENT,
            tag=tag,
            newer=newer,
            active=time.time() - job.get("heartbeat", 0) < 120,
            job=job,
            error=error,
            pairing=token,
            requests=pairing.pending(),
        )

    def catalog():
        return [
            json.loads(r["data"]) for r in rows("SELECT data FROM games ORDER BY rowid")
        ]

    @app.get("/settings/catalog.json")
    def export_catalog():
        def chunks():
            yield '{\n  "schema_version": 1,\n  "library_roots": '
            yield json.dumps([str(root) for root in roots], ensure_ascii=False)
            yield ',\n  "games": ['
            with closing(sqlite3.connect(db)) as con:
                for index, (data, manifest) in enumerate(
                    con.execute("SELECT data, manifest FROM games ORDER BY id")
                ):
                    entry = json.loads(data)
                    entry["files"] = json.loads(manifest)
                    yield ",\n" if index else "\n"
                    yield "    " + json.dumps(entry, indent=2, ensure_ascii=False).replace("\n", "\n    ")
            yield "\n  ]\n}\n"

        return Response(
            chunks(),
            mimetype="application/json",
            headers={
                "Content-Disposition": 'attachment; filename="homearcade-catalog.json"',
                "Cache-Control": "no-store",
            },
        )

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

    @app.get("/decky")
    def decky_download():
        return download_client("decky")

    art_cache = state / "steam-artwork"

    def game_file(g, name):
        imported = g.get("imported_art", {})
        if name in imported.values():
            return art_cache / Path(name).name
        return inside(folder(g), name)

    def archive_source(value):
        prefix, _, name = value.partition(":")
        if prefix == "upload":
            return archives.uploaded_path(uploads, name)
        if prefix != "server" or not archives.extension(name):
            raise ValueError("Choose an archive from the import directory.")
        path = inside(imports, name)
        if path != path.resolve() or not path.is_file():
            raise ValueError("Archive is missing or is a symbolic link.")
        return path

    @app.post("/editor/archive/upload")
    def upload_archive():
        try:
            uploads.mkdir(exist_ok=True)
            offset = int(request.form["offset"])
            token = request.form.get("token")
            if not token:
                for old in uploads.iterdir():
                    if old.stat().st_mtime < time.time() - 86400:
                        old.unlink(missing_ok=True)
                ext = archives.extension(request.form["filename"])
                if not ext or offset != 0:
                    raise ValueError("Choose a supported archive.")
                token = uuid.uuid4().hex + ext
                archives.uploaded_path(uploads, token).touch(exist_ok=False)
            path = archives.uploaded_path(uploads, token)
            with FileLock(str(uploads) + ".lock"), path.open("r+b") as out:
                if out.seek(0, 2) != offset:
                    raise ValueError("Upload offset changed. Select the archive again.")
                shutil.copyfileobj(request.files["chunk"].stream, out, length=1024**2)
                return jsonify(token=token, offset=out.tell())
        except (OSError, ValueError, KeyError) as exc:
            return jsonify(error=str(exc)), 400

    active_imports = {}

    @app.get("/editor/archive/progress/<ticket>")
    def archive_progress(ticket):
        phase, completed = active_imports.get((session.get("csrf"), ticket), ("Preparing", 0))
        response = jsonify(phase=phase, completed=completed)
        response.cache_control.no_store = True
        return response

    @app.get("/editor/archive")
    def inspect_archive():
        try:
            source = archive_source(request.args["source"])
            total = 0

            def count(size):
                nonlocal total
                total += size

            programs = archives.inspect_archive(source, advance=count)
            server_file = request.args["source"].startswith("server:")
            return jsonify(executables=programs, size=total,
                           can_delete=server_file and os.access(source.parent, os.W_OK | os.X_OK))
        except (OSError, ValueError, KeyError) as exc:
            return jsonify(error=str(exc)), 400

    @app.get("/editor/files")
    def browse_files():
        index = request.args.get("root", type=int)
        if index is None or not 0 <= index < len(roots):
            abort(400)
        browsing_archives = request.args.get("source") == "archives"
        root = imports if browsing_archives else roots[index]
        name = request.args.get("path", "")
        try:
            directory = inside(root, name) if name else root
            if directory.resolve() != directory:
                abort(400)
            entries = []
            for path in directory.iterdir():
                if path.is_symlink() or path.name.startswith(".homearcade-import-"):
                    continue
                is_dir = path.is_dir()
                allowed = (
                    archives.extension(path.name)
                    if browsing_archives
                    else path.suffix.lower() == ".exe"
                )
                if is_dir or (allowed and path.is_file()):
                    entries.append({"name": path.name, "directory": is_dir})
            return jsonify(
                sorted(
                    entries, key=lambda e: (not e["directory"], e["name"].casefold())
                )
            )
        except (ValueError, OSError):
            abort(400)

    @app.get("/editor/search")
    def search_games():
        term = request.args.get("q", "").strip()
        if not 2 <= len(term) <= 240:
            return jsonify(
                error="Enter a game title or a game link from SteamDB, SteamGridDB or Steam."
            ), 400
        grid = re.fullmatch(
            r"(?:https?://)?(?:www\.)?steamgriddb\.com/game/([0-9]{1,12})(?:[/?#].*)?",
            term,
            re.IGNORECASE,
        )
        app_link = re.fullmatch(
            r"(?:https?://)?(?:(?:www\.)?steamdb\.info/app|store\.steampowered\.com/app|(?:www\.)?steamgriddb\.com/steam)"
            r"/([1-9][0-9]{0,9})(?:[/?#].*)?",
            term,
            re.IGNORECASE,
        )
        try:
            if app_link:
                return jsonify([{"id": int(app_link[1])}])
            if grid:
                return jsonify(metadata.grid_match(int(grid[1])))
            if "://" in term:
                raise ValueError(
                    "Use a SteamDB or Steam store /app/ link, or a SteamGridDB /game/ link."
                )
            return jsonify(metadata.search(term))
        except (requests.RequestException, ValueError, KeyError) as error:
            message = (
                str(error)
                if type(error) is ValueError
                else "The game lookup is unavailable. Try again."
            )
            return jsonify(error=message), 400

    @app.post("/editor/import/<int:appid>")
    def import_metadata(appid):
        try:
            return jsonify(metadata.import_game(appid, art_cache))
        except (requests.RequestException, ValueError, OSError, KeyError):
            return jsonify(
                error="Could not import this Steam release. Try again or enter the title manually."
            ), 502

    @app.get("/editor/art/<filename>")
    def preview_art(filename):
        if (
            not re.fullmatch(r"[0-9a-f]{64}\.png", filename)
            or not (art_cache / filename).is_file()
        ):
            abort(404)
        return send_file(art_cache / filename, max_age=86400)

    @app.get("/artwork/<gid>")
    def artwork(gid):
        g = game(gid)
        name = g["art"].get("cover") or g["art"].get("banner")
        if not name:
            abort(404)
        try:
            with Image.open(game_file(g, name)) as im:
                im.thumbnail((128, 180) if request.args.get("size") == "thumb" else (600, 800))
                data = io.BytesIO()
                im.convert("RGB").save(data, format="WEBP", quality=82)
        except (ValueError, OSError):
            abort(404)
        data.seek(0)
        return send_file(data, mimetype="image/webp", max_age=3600)

    @app.get("/")
    def index():
        return render_template(
            "index.html", games=catalog(), roots=roots, requests=pairing.pending()
        )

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
        progress_key = None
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
            archive = f.get("archive", "")
            source = archive_source(archive) if archive else None
            if source and (request.view_args.get("gid") or "/" in g["folder"]):
                raise ValueError(
                    "Archive imports require a new top-level library folder."
                )
            delete_source = archive.startswith("server:") and f.get("delete_source") == "on"
            original = source.stat() if delete_source else None
            ticket = f.get("progress_ticket", "")
            completed = 0

            def advance(size):
                nonlocal completed
                completed += size
                active_imports[progress_key] = ("Extracting", completed)

            if source and re.fullmatch(r"[a-f0-9]{32}", ticket):
                progress_key = (session["csrf"], ticket)
                advance(0)
            report = advance if progress_key else None
            destination = folder(g)
            with archives.library_folder(destination, source, report) as (files, commit_files):
                if progress_key:
                    active_imports[progress_key] = ("Publishing", 0)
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
                        "PUBLICDOCUMENTS",
                        "LOCALAPPDATA",
                        "APPDATA",
                    ):
                        raise ValueError("Unknown save location")
                    relative(sub)
                if files is None:
                    files = folder_manifest(destination)
                if runtime != "windows":
                    g["game_input"] = runtimes.game_input(runtime, files)
                if any(p not in files for p in required):
                    raise ValueError(
                        "A configured executable or artwork file is missing"
                    )
                selection = f.get("selection", "")
                if selection:
                    if not re.fullmatch(r"[0-9a-f]{64}", selection):
                        raise ValueError("Select a Steam release again.")
                    imported = json.loads(
                        (art_cache / (selection + ".json")).read_text()
                    )
                    if any(
                        name.split("/")[0].casefold() == "homearcade-artwork"
                        for name in files
                    ):
                        raise ValueError(
                            "The game already contains a HomeArcade-Artwork folder."
                        )
                    g.update(
                        selection=selection, steam_appid=imported["id"], imported_art={}
                    )
                    for slot, filename in imported["art"].items():
                        if slot in g["art"]:
                            continue
                        name = "HomeArcade-Artwork/" + filename
                        g["art"][slot] = g["imported_art"][slot] = name
                        files[name] = [
                            (art_cache / filename).stat().st_size,
                            filename[:-4],
                        ]
                commit_files()
                with closing(sqlite3.connect(db)) as con, con:
                    con.execute(
                        "REPLACE INTO games VALUES(?,?,?)",
                        (gid, json.dumps(g), json.dumps(files)),
                    )
            if delete_source:
                try:
                    current = archive_source(archive).stat()
                    if not os.path.samestat(original, current) or (
                        original.st_size, original.st_mtime_ns
                    ) != (current.st_size, current.st_mtime_ns):
                        raise ValueError("The archive changed during import.")
                    source.unlink()
                except (ValueError, OSError) as exc:
                    flash(f"Game published. Could not delete {source.name}. {exc}")
            if archive.startswith("upload:"):
                with suppress(OSError):
                    source.unlink(missing_ok=True)
        except (OSError, ValueError, IndexError, KeyError, TypeError) as e:
            if request.accept_mimetypes.best == "application/json":
                app.logger.warning("Game publication failed: %s", e)
                return jsonify(error=str(e)), 400
            abort(400, str(e))
        finally:
            if progress_key:
                active_imports.pop(progress_key, None)
        if request.accept_mimetypes.best == "application/json":
            return jsonify(id=gid)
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
        return jsonify(game=json.loads(r["data"]), files=json.loads(r["manifest"]), small_file_tar=True)

    @app.post("/api/<gid>/small-files")
    def small_files(gid):
        payload = request.get_json()
        names = payload.get("names") if isinstance(payload, dict) else None
        if not isinstance(names, list) or not 1 <= len(names) <= TAR_BATCH_FILES:
            abort(400)
        records = rows("SELECT data,manifest FROM games WHERE id=?", gid)
        if not records:
            abort(404)
        g = json.loads(records[0]["data"])
        if payload.get("revision") != g["revision"]:
            abort(409)
        manifest = json.loads(records[0]["manifest"])
        entries = []
        for name in names:
            if not isinstance(name, str) or name not in manifest:
                abort(400)
            size = manifest[name][0]
            if size > SMALL_FILE_LIMIT:
                abort(400)
            entries.append((name, size, game_file(g, name)))

        def stream():
            for name, size, path in entries:
                with path.open("rb") as source:
                    data = source.read(size + 1)
                if len(data) != size:
                    raise ValueError(f"Published file size changed: {name}")
                member = tarfile.TarInfo(name)
                member.size = size
                yield member.tobuf() + data + bytes(-size % 512)
            yield bytes(1024)

        return Response(stream(), mimetype="application/x-tar")

    @app.get("/api/<gid>/files/<path:name>")
    def file(gid, name):
        g = game(gid)
        try:
            path = game_file(g, name)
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
        with os.fdopen(
            os.open(key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w"
        ) as f:
            f.write(secrets.token_urlsafe(32))
    app = create_app(
        args.library,
        args.data,
        key.read_text().strip(),
        os.getenv("HOMEARCADE_IMPORTS"),
    )
    advertise(args.port)
    serve(app, host=args.bind, port=args.port, max_request_body_size=512 * 1024**2)


if __name__ == "__main__":
    main()
