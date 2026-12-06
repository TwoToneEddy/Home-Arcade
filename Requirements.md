# Steam at Home: Requirements

## Overview

A self-hosted game library service. An always-on Ubuntu server holds a library of locally sourced, already-installed Windows games. Client devices (Windows and Bazzite) on the same network can browse the library, download games, keep saves in sync and launch games from Steam.

## Scope

- Single user.
- Local network only.
- Non-Steam, locally sourced games only.
- Ordinary games are Windows binaries; Bazzite clients run them through Proton. Longshot and Lantern Engine use native, platform-specific runtimes with locally supplied game data.

## Server

1. Runs as an always-on service on Ubuntu.
2. Reads games from one or more configurable library locations on disk.
3. Makes itself discoverable automatically by clients on the local network.
4. Provides a web UI to manage the library, including:
   - Direct library management from the trusted private LAN.
   - Checking GitHub releases and installing server updates on managed Compose hosts.
   - Adding, editing and removing games, including ZIP and TAR imports into the library.
   - Setting each game's launch executable and options.
   - Setting each game's version and marking updates.
   - Setting artwork and metadata.
   - Defining prerequisites needed by a game.
   - Defining save locations where they cannot be found automatically.
   - Viewing stored saves and restoring earlier versions.
5. Serves game files to clients for download and update.
6. Stores game saves, keeping a history of previous versions.

## Client

1. A lightweight, cross-platform application for Windows and Bazzite.
2. Finds the server on the local network automatically.
3. Shows the game library with artwork and the status of each game (not installed, installed, update available).
4. Lets the user configure where games are installed.
5. Downloads a selected game to the configured location.
6. Downloads can resume after interruption and are checked for integrity.
7. Installs any prerequisites the game needs.
8. Shows when an update is available and lets the user either patch the installed game or download it again in full.
9. Lets the user uninstall a game.

## Steam Integration

1. Windows game shortcuts target the installed executable and start in its parent directory. Desktop clients write shortcut artwork and Decky also applies it to the running Steam library.
2. The Steam entry includes full artwork (cover, banner, logo, icon).
3. On Bazzite, the game is set up to run with Proton automatically.
4. When a game is uninstalled, its Steam entry is removed.
5. Games launched from Steam, including Gaming Mode on Bazzite, get save syncing automatically.
6. Browse and manage games in Steam Gaming Mode on Bazzite through an optional Decky Loader plugin.

## Save Sync (local equivalent of Steam Cloud)

1. Saves are fetched from the server before a game starts and sent back after it exits.
2. Save locations are detected automatically where possible, with manual configuration as a fallback.
3. Saves work across Windows and Bazzite, so a game can be continued on either device.
4. If the server is unavailable, games can still be played and saves are synced once the server is reachable again.
5. Conflicting saves are never silently lost; earlier versions remain recoverable from the server.
6. Saves are kept on the server when a game is uninstalled.

## Out of Scope

- Multiple users or accounts.
- Access from outside the local network.
- Steam-purchased games, Steam achievements or Steam Cloud itself.
