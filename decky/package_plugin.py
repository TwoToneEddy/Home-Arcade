"""Build the installable ZIP with the same AppImage shipped to desktop clients."""

import json
from pathlib import Path
import tomllib
import zipfile

plugin = Path(__file__).resolve().parent
root = plugin.parent
out = root / "dist/clients"
version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
with zipfile.ZipFile(
    out / "HomeArcade-Decky.zip", "w", zipfile.ZIP_DEFLATED
) as archive:
    for name in ("plugin.json", "main.py", "dist/index.js"):
        archive.write(plugin / name, "Home Arcade/" + name)
    package = json.loads((plugin / "package.json").read_text())
    archive.writestr(
        "Home Arcade/package.json", json.dumps(dict(package, version=version))
    )
    archive.write(
        out / "HomeArcade.AppImage",
        "Home Arcade/bin/HomeArcade.AppImage",
        zipfile.ZIP_STORED,
    )
