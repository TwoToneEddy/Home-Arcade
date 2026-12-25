"""Shared type definitions for the JSON documents that Home Arcade passes around.

These exist for readers, editors and type checkers only. At runtime every value is
still the plain dict, list or function it always was.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, TypedDict


class Engine(TypedDict):
    """A Lantern Engine release."""

    version: str
    assets: dict[str, list[str]]  # "windows" and "linux" -> [URL, SHA-256].


class Game(TypedDict, total=False):
    """A published library entry, as stored by the server and sent to clients."""

    id: str  # 32 hexadecimal characters.
    name: str
    version: str  # Display text only. "revision" is what decides if an update exists.
    revision: str  # A new random value each time the game is published.
    description: str
    runtime: str  # "windows", "longshot" or "lantern". Missing in old entries: "windows".
    engine: Engine  # The Lantern Engine release to run it with. Missing in old entries.
    root: int  # Index into the server's list of library folders.
    folder: str  # Game folder, relative to that library folder.
    exe: str  # Relative to the game folder. Empty for non-Windows runtimes.
    game_input: str  # Source data for non-Windows runtimes. Empty means the game folder.
    args: list[str]
    prerequisites: list[dict[str, Any]]  # Each has "exe" and optional "args".
    saves: list[str]  # Save rules such as "GAME/Saves". Empty means detect automatically.
    art: dict[str, str]  # Artwork slot -> path in the manifest.
    imported_art: dict[str, str]  # The subset of "art" that was imported from Steam.
    selection: str  # Identifies the imported Steam metadata.
    steam_appid: int


# Settings saved by the client in settings.json.
Config = dict[str, str]

# Relative file path -> [size in bytes, SHA-256]. JSON has no tuples, hence the list.
Manifest = dict[str, list[Any]]

# Save rule, such as "GAME/Saves" -> the real directory on this device.
SaveDirectories = dict[str, Path]


class SyncStatus(TypedDict):
    """Whether a game's saves are backed up, worded for display by the desktop app and Decky."""

    level: str  # Indicator colour: "green", "amber", "red" or "off" (nothing to sync).
    text: str


# Receives a human-readable status message.
Report = Callable[[str], object]

# Receives a percentage or a byte count, depending on the function.
Progress = Callable[[int], object]
