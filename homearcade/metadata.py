"""Steam store metadata and original Steam library artwork for the editor."""

from __future__ import annotations

import hashlib
import html
import io
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from PIL import Image

from .common import atomic

GRID = "https://www.steamgriddb.com"
CDN = "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps"
GRID_CDN = "https://cdn2.steamgriddb.com"
# Why an image might be unusable. Importing carries on without it.
IMAGE_ERRORS = (
    requests.RequestException,
    OSError,
    ValueError,
    Image.DecompressionBombError,
)
SLOTS = ("cover", "banner", "logo", "icon")


def search(term: str) -> list[dict[str, Any]]:
    """Search the Steam store by title, returning up to ten matches."""
    response = requests.get(
        "https://store.steampowered.com/api/storesearch/",
        params={"term": term, "l": "en", "cc": "US"},
        timeout=8,
    )
    response.raise_for_status()
    return [
        {"id": int(item["id"]), "name": item["name"]}
        for item in response.json()["items"]
        if item.get("type") == "app"
    ][:10]


def grid_page(game_id: int) -> tuple[str, str]:
    """Read a game's title and the address of its cover thumbnail from its SteamGridDB page."""
    page = requests.get(f"{GRID}/game/{game_id}", timeout=8)
    page.raise_for_status()
    title = re.search(r"<title>(.*?) - SteamGridDB</title>", page.text, re.DOTALL)
    if not title:
        raise ValueError("Could not read the SteamGridDB game title.")
    cover = re.search(re.escape(GRID_CDN) + r"/thumb/[0-9a-f]{32}\.(?:jpg|png|webp)", page.text)
    return html.unescape(title[1]).strip(), cover[0] if cover else ""


def grid_match(game_id: int) -> list[dict[str, Any]]:
    """Find the Steam release that a SteamGridDB game page belongs to.

    This searches Steam for the page's title, then keeps the result that SteamGridDB itself
    links back to the same page. A game that isn't on Steam is returned with a "grid" ID.
    """
    name, _ = grid_page(game_id)
    for item in search(name):
        link = requests.head(f"{GRID}/steam/{item['id']}", timeout=5)
        if (
            urlparse(link.headers.get("Location", "")).path.rstrip("/")
            == f"/game/{game_id}"
        ):
            return [item]
    return [{"grid": game_id, "name": name}]


def import_grid(game_id: int, cache: Path) -> dict[str, Any]:
    """Fetch the title and cover of a game that isn't on Steam from its SteamGridDB page.

    The page shows a thumbnail. The full cover has the same name, but may be another format.
    Other artwork needs a SteamGridDB account, so it is left out.
    """
    name, thumb = grid_page(game_id)
    art = {}
    if thumb:
        full = thumb.replace("/thumb/", "/grid/").rsplit(".", 1)[0]
        for url in (full + ".png", full + ".jpg", full + ".webp", thumb):
            try:
                art["cover"] = store_image(url, cache)
                break
            except IMAGE_ERRORS:
                continue
    return save_selection({"id": None, "name": name, "description": "", "art": art}, cache)


def download_image(url: str) -> bytes:
    """Download an image and return it as a PNG of at most 2048 pixels per side.

    Size limits protect the server from oversized or malicious images.
    """
    with requests.get(url, timeout=8, stream=True) as response:
        response.raise_for_status()
        data = io.BytesIO()
        for block in response.iter_content(65536):
            data.write(block)
            if data.tell() > 16 * 1024**2:
                raise ValueError("Artwork exceeds the download limit")
    data.seek(0)
    if data.read(8) == b"\x89PNG\r\n\x1a\n":
        # Steam logos can contain multi-megabyte compressed editor notes.
        # Preserve the image chunks without asking Pillow to inflate text.
        clean = io.BytesIO(data.getvalue()[:8])
        clean.seek(8)
        while header := data.read(8):
            if len(header) != 8:
                raise ValueError("Incomplete PNG chunk")
            size = int.from_bytes(header[:4], "big")
            if size > 16 * 1024**2:
                raise ValueError("Invalid PNG chunk size")
            chunk = data.read(size + 4)
            if len(chunk) != size + 4:
                raise ValueError("Incomplete PNG chunk")
            if header[4:] not in (b"zTXt", b"iTXt", b"tEXt"):
                clean.write(header)
                clean.write(chunk)
        data = clean
    data.seek(0)
    with Image.open(data) as im:
        if im.width * im.height > 24_000_000:
            raise ValueError("Artwork exceeds the image size limit")
        im.thumbnail((2048, 2048))
        output = io.BytesIO()
        im.convert("RGBA").save(output, "PNG")
    return output.getvalue()


def store_image(url: str, cache: Path) -> str:
    """Download an image into the cache and return its filename, which is its checksum."""
    data = download_image(url)
    filename = hashlib.sha256(data).hexdigest() + ".png"
    atomic(cache / filename, data)
    return filename


def save_selection(result: dict[str, Any], cache: Path) -> dict[str, Any]:
    """Store imported metadata in the cache and return it with its "selection" ID."""
    # Immutable selection keeps preview, publication and already-installed revisions consistent.
    encoded = json.dumps(result, sort_keys=True).encode()
    selection = hashlib.sha256(encoded).hexdigest()
    atomic(cache / (selection + ".json"), encoded)
    return dict(result, selection=selection)


def import_game(appid: int, cache: Path) -> dict[str, Any]:
    """Fetch a game's title, description and artwork from Steam into the cache.

    Artwork that can't be downloaded is skipped. Files are named after their checksums.
    """
    payload = {
        "ids": [{"appid": appid}],
        "context": {"language": "english", "country_code": "US"},
        "data_request": {"include_assets": True, "include_basic_info": True},
    }
    response = requests.get(
        "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/",
        params={"input_json": json.dumps(payload)},
        timeout=8,
    )
    response.raise_for_status()
    items = response.json().get("response", {}).get("store_items", [])
    if not items or items[0].get("appid") != appid or not items[0].get("name"):
        raise ValueError("Steam could not find that game.")
    item = items[0]
    assets = item.get("assets", {})
    base = f"{CDN}/{appid}/"
    # Not every game has every asset, so fall back to a similar one or the usual filename.
    urls = {
        "cover": base
        + (
            assets.get("library_capsule")
            or assets.get("header")
            or "library_600x900.jpg"
        ),
        "banner": base
        + (assets.get("library_hero") or assets.get("header") or "library_hero.jpg"),
        "logo": base + "logo.png",
    }
    if icon := assets.get("community_icon"):
        urls["icon"] = (
            f"https://cdn.cloudflare.steamstatic.com/steamcommunity/public/images/apps/{appid}/{icon}.jpg"
        )
    # Steam's store response omits the logo. App info supplies its versioned filename.
    try:
        info = requests.get(f"https://api.steamcmd.net/v1/info/{appid}", timeout=5)
        info.raise_for_status()
        logo = info.json()["data"][str(appid)]["common"]["library_assets_full"][
            "library_logo"
        ]["image"]["english"]
        urls["logo"] = base + logo
    except (requests.RequestException, KeyError, ValueError, TypeError):
        pass
    art = {}
    for slot, url in urls.items():
        try:
            art[slot] = store_image(url, cache)
        except IMAGE_ERRORS:
            continue
    result = {
        "id": appid,
        "name": item["name"],
        "description": item.get("basic_info", {}).get("short_description", ""),
        "art": art,
    }
    return save_selection(result, cache)
