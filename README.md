# Home Arcade

Home Arcade serves locally sourced games from an Ubuntu machine to Windows and Bazzite clients on the same LAN. The server reads the original game folders. Each client has its own installation, Steam shortcuts and save-sync journal.

Setting up the server? Start with [Docker Compose](#start-the-server-with-docker-compose), then [publish a game](#publish-a-game). If someone has already set up the server, go straight to [installing the desktop client](#install-the-desktop-client).

## Start the server with Docker Compose

On an Ubuntu server with Docker Engine and the Compose plugin, choose either a tagged release or a source checkout.

- **Release (x86-64)** — Download `compose.yaml` and `server.env.example` from the same GitHub Release into an empty directory. Rename `server.env.example` to `.env`. The Compose file selects the server image for that tag, including both desktop installers. For a private GHCR package, sign in with `docker login ghcr.io` first.
- **Source checkout** — Copy `.env.example` to `.env`. Compose automatically uses `compose.override.yaml` to build the local source. To offer client downloads, place the release’s `HomeArcade-Setup.exe`, `HomeArcade.AppImage` and optional `HomeArcade-Decky.zip` in `dist/clients/` before building.

Edit `.env` to match the server. The games directory must already exist and its contents must be readable by container UID 10001.

```ini
LAN_ADDRESS=192.168.1.20
LIBRARY="/srv/Windows Games"
```

From that directory, run:

```sh
docker compose up -d --wait
```

Open `http://192.168.1.20:48960` using the server's LAN address. The library opens directly. Anyone on the trusted LAN who can reach the server can manage games, saves and server updates. **Settings → Client pairing** shows the key for desktop clients. Existing client pairings survive upgrades. Use the web UI over your trusted LAN.

The server uses host networking. Allow TCP 48960 and UDP 48961 from the LAN. The library mounts at `/library`. Archive import creates new folders there. The named `server-data` volume holds your client pairing key, catalog, artwork and saves.

The library page shows the used and free space on the disk that holds your games. If `--library` folders are on several disks, each disk gets its own bar. The bar turns amber at 85% full and red at 95%. This is the server's storage, not the space on each gaming device.

### Export library metadata

Choose **Settings → Library metadata → Export catalog as JSON** to download a readable snapshot. Each game's `root` indexes the `library_roots` list and its `folder` is relative to that root. Each entry in `files` maps a relative path to its size in bytes and SHA-256 checksum. Artwork and saves are referenced by their paths or rules. To back up the images and save snapshots themselves, also back up the server data volume.

To save the export directly on your Compose server, run the following with your server’s LAN address and preferred output path.

```sh
curl -fS http://192.168.1.20:48960/settings/catalog.json -o homearcade-catalog.json
```

### Server updates

On a Linux Docker Compose release installation with systemd and Python 3.8+, run these commands **once** from the existing Compose directory, as the same user who runs Docker:

```sh
curl -fLO https://github.com/TwoToneEddy/Home-Arcade/releases/latest/download/homearcade-update.py &&
  python3 homearcade-update.py enable
```

This upgrades an older release, installs a user-level timer, and enables updates from **Settings → Server updates**. The helper enables systemd user lingering so the timer works after SSH logout. If your server asks for elevated permission, use the command printed by the installer.

Settings checks GitHub's latest stable release when opened and caches the result for an hour. **Check for updates** refreshes it immediately. Choose **Install** when ready. The host checks the published Compose checksum, pulls the release image, and waits for a healthy replacement before saving the new configuration. If startup fails it brings the previous configuration back. The existing `.env` and data volume stay in place. Server updates require a standard release Compose file and access to GitHub and GHCR. For source and native service installations, update through the original installation method.

For updater logs, use `journalctl --user -u homearcade-update.service`. To disable UI installation, run `systemctl --user disable --now homearcade-update.timer`. To back up data before a release, run `docker compose stop server`, `docker compose cp server:/var/lib/homearcade/. ./homearcade-backup`, then `docker compose start server`. Store the backup privately.

## Native Ubuntu service

Use Python 3.10 or newer. Place this project in `/opt/homearcade`, then run the following from that directory.

```sh
sudo apt install python3-venv unrar
sudo python3 -m venv .venv
sudo .venv/bin/pip install '.[server]'
```

Create `/etc/homearcade.env` with your server's LAN address and an existing library directory. Give the system service read and directory traversal permissions throughout the library. For example,

```ini
LAN_ADDRESS=192.168.1.20
LIBRARY="/srv/Windows Games"
```

To serve the desktop installers from the native service, copy the desired downloads (`HomeArcade-Setup.exe`, `HomeArcade.AppImage`, `HomeArcade-Decky.zip`) from the GitHub Release into `/opt/homearcade/dist/clients/`. Give the service read access and add this line to `/etc/homearcade.env`:

```ini
HOMEARCADE_CLIENT_DIR=/opt/homearcade/dist/clients
```

Install and start the service.

```sh
sudo install -m 0644 deploy/homearcade.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now homearcade
sudo systemctl status homearcade
```

Open `http://192.168.1.20:48960` to open the library. Use your server's actual address. Allow TCP 48960 and UDP 48961 from your LAN subnet in the server firewall. Discovery uses IPv4 broadcast on the local subnet. Clients can also use the server URL directly. Pairing and transfers use plain HTTP on the trusted LAN.

For a foreground server or multiple library roots, use the following command with your own directories. The service accepts the same repeated `--library` argument in its `ExecStart` line.

```sh
.venv/bin/homearcade-server --bind 192.168.1.20 --data ~/homearcade-data \
  --library '/srv/Windows Games' --library /mnt/other-games
```

## Publish a game

Choose **Add game → Browse server files**, open the game's folder and select its launch executable. Home Arcade fills in both paths. If the executable lives in a subfolder such as `bin/`, select **Use this game folder** at the installation root first, then navigate to the executable. Longshot and Lantern Engine entries only need the folder. You can also enter paths manually.

For a new game, selecting an archive, folder or executable searches Steam using the filename. A unique matching title fills in the game details and artwork. If several releases look plausible, choose one from the list. Use **View on SteamGridDB** to review an automatic match or **Change match** to search again.

Under **Find a game**, paste a SteamDB, SteamGridDB or Steam store game link to import its available original artwork automatically. For a title search, choose a result to import it. **Find on SteamGridDB ↗** opens the website's search. The editor fills in the Steam title and description and previews the available original cover, hero, logo and icon. This uses public Steam metadata and SteamGridDB's Steam links without an API key. For a game that isn't on Steam, a SteamGridDB `/game/` link imports its title and cover. Choosing **Lantern Engine** does this for Bloodborne automatically, and takes the banner and icon from the game folder. Games without a matching Steam release can use a manually entered title and custom images.

Imported artwork is stored in the server data volume and included in the client download. Individual **Override artwork (optional)** override the corresponding imported images. Missing slots use generated title artwork. You can also open an existing entry, select its Steam release and publish to offer clients an update.

Enter the actual game executable so the launcher can wait until gameplay ends. Use **Add argument** for each launch option. For prerequisites choose **Add installer**, enter a relative path such as `redist/vc_redist.x64.exe`, then add arguments such as `/install`, `/quiet` and `/norestart`. Prerequisites run in the order shown. Use executable installers with unattended arguments appropriate to each installer.

Choose **Publish version** after changing source files, settings or artwork. Publishing hashes the files and assigns an update revision, even when the display version stays the same. Keep the published source tree available and stable during transfers. Removing an entry unregisters it from the catalog.

### Import a ZIP, TAR or RAR

In **Add game → Import a ZIP, TAR or RAR archive**, choose **Browse server archives** or select a file from the device running your browser. Browser uploads transfer in 8 MiB chunks. The server browser starts in the library by default.

To browse across disks on the Docker host, set `IMPORTS="/"` in the Compose installation’s `.env` and run `docker compose up -d --wait`. Reopen **Browse server archives** and navigate from the host root, for example through **mnt → storage → data**. This gives the container a read-only view of the host filesystem. Anyone who can use the server UI can browse directories and import supported archives readable by container UID 10001. To limit browsing to your storage disk, use `IMPORTS="/mnt/storage"` instead. `LIBRARY` still controls where games are extracted.

The publish screen shows extraction progress. The server calculates file checksums as it writes each file, then publishes the game. To enable **Delete source archive after publishing** in Docker, point `IMPORTS` at a dedicated downloads folder (for example `/mnt/downloads`), set `IMPORTS_READ_ONLY=false` in `.env`, and run `docker compose up -d --wait`. Container UID 10001 needs write and traversal permission on the archive’s parent directory. Select the checkbox for each archive you want removed. The server deletes it only after the game appears in the catalog. A failed import keeps the archive, and a failed deletion leaves the game published and shows a warning. Browser uploads always preserve the original on your device.

A native server can set `HOMEARCADE_IMPORTS` to a source directory separate from its state directory.

Check the new destination folder and executable, paste the game's SteamGridDB link in **Find a game**, and check the artwork preview. Choose **Publish version** to extract the archive and add the entry to the catalog for all clients. Single-volume, unencrypted RAR, ZIP, TAR, TAR.GZ, TAR.BZ2 and TAR.XZ are supported. The folder name must be unused. Failed imports leave existing games and the source archive intact.

The server needs space for extraction and permission to create a folder at the library root. For your Compose server, if that root is `/mnt/storage/data/games` and it is owned by a different user, one option on a filesystem with ACL support is `sudo setfacl -m u:10001:rwx /mnt/storage/data/games`. For the native systemd service, allow the library in `ReadWritePaths=` and grant the service user write access there.

### Longshot and Lantern Engine

Choose **Add game**, enter the folder holding your own game files on the server HDD, and choose **Launch method**. The executable field disappears for these two methods. Publish the entry as usual. The client copies the game data through the normal verified download, then fetches the x86-64 runtime for its operating system from your server, or from the official release if the server has no copy yet.

From v0.1.32, publishing one of these games makes the server download and keep its own copy of the official Windows and Linux runtimes, so later installs don't depend on the original download staying online. The game's page shows when both are stored. If a download fails, the server tries again every hour. Copies are kept in `runtimes` in the server's data directory, and clients check them against the official checksums. Clients older than v0.1.32 always use the official download.

For Lantern Engine, the server also looks for new stable releases every hour. Bloodborne's page shows when one is available. Choose it under **Change version**, then **Use this version**. The server downloads it, checks that it can be installed and offers it to every device as a normal **Install update**. You can go back to an earlier version the same way. Saves are kept, but a save written by a newer version may not suit an older one. Update the clients to v0.1.32 first, as older ones ignore the choice.

| Launch method | What belongs in the server folder | What happens on the client |
| --- | --- | --- |
| Longshot | One supported `.nup` or `.nx`, or one dump containing both `romfs/` and `exefs/`. | Runs the official v4.0.0 builder locally, using its Windows executable or native Linux binary. The first build may take 10–20 minutes or longer. Home Arcade keeps a dedicated profile and launches the resulting game through Longshot. |
| Lantern Engine by Awaken | Your Bloodborne CUSA03173 dump with update 1.09 and one game folder containing `eboot.bin`. | Installs the official Windows or Linux package, v0.9.43 unless you choose another version on the game's page, and passes the local game folder to its native launch command. Linux requires Vulkan and a system `python3`. |

Bloodborne starts without Lantern Engine's launcher. Change its settings in the game with **L3 + R3**, or **Insert** on a keyboard. They are kept per device when the game updates. A new install from the Decky plugin starts at 1920×1200. XeSS is not available on Linux, because Lantern Engine only supports it on Windows.

Home Arcade selects save directories for both methods and syncs them through the existing save history. For a failed Longshot build, the client reports the location of `runtime-setup.log`. Check game-version and hardware requirements in the upstream guides. [Longshot installation](https://longshot.magicbean.dev/install/) · [Longshot build options](https://longshot.magicbean.dev/settings/advanced/) · [Lantern Engine](https://github.com/Awakenchan/LanternEngine)

## Install the desktop client

### Windows

1. Open **Get the app** at `http://<server-ip>:48960/clients` on the Windows PC and run **HomeArcade-Setup.exe**. The installer includes Python and adds **Home Arcade** to the current user's Start menu.
2. Open **Home Arcade → Connect server**. Let the app find the server or enter its LAN address. Copy the pairing key from **Settings → Client pairing** on the server, paste it into the desktop app and choose **Connect**. The default game installation folder is `%USERPROFILE%\Games`. Use **Browse…** to change it.
3. Exit Steam completely using **Steam → Exit**. In Home Arcade, select a game and choose **Install game**. Reopen Steam and launch the game from your library. Home Arcade adds the non-Steam shortcut and its artwork automatically.

The app shows its version beside its name. After you update the server, the app shows **Update to v…** when the server has a newer version. Choose it to download the new installer from the server. Home Arcade closes and the installer opens. You can still update by hand: close Home Arcade and run the newer **HomeArcade-Setup.exe** from **Get the app** or the GitHub Release.

### Bazzite desktop

In Desktop Mode, download **HomeArcade.AppImage** from **Get the app** or the GitHub Release. In Dolphin, open **Properties → Permissions**, allow execution, then double-click the file. The first launch installs a persistent copy and an application menu entry. Launch a newer AppImage to update it, or choose **Update to v…** in the app when the server offers a newer version. The app then closes and reopens as the new version.

Pair and install games using the same **Connect server** and **Install game** steps as on Windows. The default installation folder is `~/Games`. For Windows games, install Proton and its corresponding Steam Linux Runtime through native Steam. After installation, you can launch the shortcut from your Steam library in Desktop Mode or Gaming Mode.

### Steam artwork, shortcuts and saves on both desktops

Both desktop clients install the published portrait cover, hero banner, logo and icon into the selected Steam account's library. They also create a landscape tile from the banner. If artwork is missing from a published entry, Home Arcade generates a fallback for that slot. To reapply the installed artwork or fix an older shortcut, exit Steam, select the game in Home Arcade and choose **Manage → Repair Steam shortcut and artwork**. Reopen Steam to see the changes.

Home Arcade normally detects Steam. If several accounts share the machine, open **Steam settings** in the connection dialog, check that **Steam folder** contains `userdata`, and set **Account number** to the numeric folder for your account.

On Windows, the shortcut's **Target** is Home Arcade, which syncs saves and then starts the game. Earlier versions targeted the game itself, so Steam could start it without syncing. v0.1.26 replaces those shortcuts when it opens with Steam fully closed, and keeps their artwork. On Bazzite, **Target** is the installed executable so that Steam can apply Proton. **Start in** is the executable's folder on both.

Launch that shortcut to sync the game's configured save directories before and after play. Windows uses the account's Windows folders. Bazzite uses the game's Proton prefix. See [Saves and recovery](#saves-and-recovery) for supported locations and how to check save history.

Exit Steam completely before installing, patching, repairing or uninstalling games with either desktop client. The Decky plugin applies shortcut and artwork changes while Steam is running.

Clients reuse up to eight HTTP connections during installation. With a compatible server, groups of small files travel together in uncompressed TAR streams. Each file is verified against the published SHA-256 checksum, and partial large files resume individually.

Windows, Bazzite and Decky show download progress as a percentage of the game file bytes needed for the install or update. On Decky, reopen the sidebar during a download to see its current progress.

In the Windows and Bazzite desktop app, you can queue more games while one is installing. Select a game and choose **Add to queue** or **Queue update**. Queued games install in order, and a failed install doesn't stop the rest. **Remove from queue** takes a waiting game out. Keep Home Arcade open and Steam closed until the queue finishes.

Use **Refresh** to see published updates. **Install update** transfers changed game files. **Manage → Download in full** downloads the published game files again while preserving existing files in configured save directories. Both approaches check hashes and can resume interrupted downloads. **Manage → Uninstall game** syncs saves before removing the game and shortcut.

## Install in Gaming Mode with Decky Loader

On a Steam Deck or Bazzite x86-64 device with Decky Loader installed:

1. Open the Quick Access menu → Decky → Settings. Enable **Developer mode**, open **Developer**, and choose **Install Plugin from URL**. Enter `http://<server-ip>:48960/decky`. Alternatively, download **HomeArcade-Decky.zip** from **Get the app** or the GitHub Release and choose **Install Plugin from ZIP File**.
2. Open **Home Arcade** in Quick Access. It automatically scans the LAN. Tap **Pair with** beside your server. On your phone or computer, open the Home Arcade server library page, match the displayed code and tap **Approve device**. The Deck connects automatically. Requests expire after three minutes. If discovery is blocked, **Enter address manually** uses the same approval flow. An already paired Deck skips setup.

   For updates, update the server first. From v0.1.28, the panel shows its version at the bottom of the first section, and **Update plugin to v…** when the server has a newer one. Choose it and confirm Decky's prompt. For older plugins, or if that fails: in Home Arcade v0.1.9 or later, choose **Server settings → Save plugin ZIP**. In Decky settings, choose **Developer → Install Plugin from ZIP File** and select **Downloads/HomeArcade-Decky.zip**. You can install over the existing plugin. For older plugins, use step 1 once. Servers older than v0.1.9 serve the ZIP at `/clients/decky/download`.
3. Browse the cover thumbnails in **Game library** and select a title. Games without artwork show their initials. Its install location and **Install game** button appear underneath. Reopening Quick Access restores your selection. Choose **Install game** to start the download. You can close Quick Access during the download. Reopen the panel to see progress and finish registering the shortcut. **Open in Steam** takes you to its game page, where **Play** runs the save-aware launcher.
4. Use **Refresh library** for new versions, **Install update** to patch, or **Uninstall game** to remove a local copy after syncing saves. From v0.1.30 the shortcut leaves the Steam library when the uninstall finishes, even if Quick Access is closed. Steam stays open during plugin operations. Use **Repair Steam shortcut and artwork** for an existing launcher shortcut or an interrupted installation. Decky applies artwork to the live Steam library. **Refresh Steam artwork and shortcut** reapplies it later without downloading game files.

The panel shows the full install location for the selected game. It defaults to `~/Games/<game-id>/`, typically `/home/deck/Games/<game-id>/` on Steam Deck. The shortcut appears under the game’s title in **Library → Non-Steam** for the current Steam account. Its game selector also lists cached installs when the server is offline.

## Tagged releases

To publish a release, push the project to your GitHub repository, then tag the commit you want to ship. For the current `project.version` of `0.1.34` in `pyproject.toml`, run:

```sh
git tag v0.1.34
git push origin v0.1.34
```

For subsequent releases, commit the new `project.version` first and use the matching `vMAJOR.MINOR.PATCH` tag. The local checkout directory can have any name. The workflow runs the integration suite on Windows and Ubuntu, builds and checks the installers, and starts the Compose service twice to check state persistence. A passing tag publishes a versioned Linux/amd64 server image at `ghcr.io/<owner>/<repository>:<tag>` plus a GitHub Release containing both desktop clients, the Decky plugin, the wheel and source distribution, Compose configuration and SHA-256 checksums. Pull requests and branch pushes run the checks without publishing. The workflow uses the repository’s GitHub token.

## Saves and recovery

Automatic detection checks `GAME/Saves`, `GAME/SaveGames`, `DOCUMENTS/My Games/<title>`, `SAVEDGAMES/<title>` and `LOCALAPPDATA/<title>/Saved/SaveGames`. It also tries the executable's name in that last location, such as `LOCALAPPDATA/Cronos/Saved/SaveGames` for `Cronos.exe`. For Windows games with a Steam app ID, it also checks `PUBLICDOCUMENTS/Steam/RUNE/<appid>/remote`. The client uses the published Steam match or a numeric `steam_appid.txt` beside the executable or in the game folder. Public Documents maps to the shared Windows folder or to the game’s own Proton prefix on Bazzite and Decky. Leave the save rules blank for automatic detection. For another layout, enter game-specific **directories** in the management UI, one per line. For example,

```text
DOCUMENTS/My Games/Orbit/Profiles
APPDATA/Orbit/Save
```

Lines can start with `GAME`, `DOCUMENTS`, `PUBLICDOCUMENTS`, `SAVEDGAMES`, `LOCALAPPDATA`, `LOCALLOW`, `APPDATA` or `PROGRAMDATA`.

The client maps these names to Windows user folders or their counterparts under the game's Proton prefix. `GAME` refers to the installation directory. Configure directories containing only the game's save data. Use consistent rules across devices.

Settings stay on the device that made them, because a PC and a Steam Deck usually need different ones. Files whose names contain `settings`, `gfx`, `graphics`, `input`, `keybind` or `rebind` aren't synced, such as `GFXSettings.Cronos-Win64-Shipping.xml` or `InputRebinding.sav`. Neither are Syncthing's own files (`.stfolder`, `.stversions`, `.stignore` and `*.sync-conflict-*`). Settings in older saves on the server aren't restored, so they don't overwrite a device's own.

The launcher syncs before starting and after exiting. Offline changes are queued on disk. After an offline exit a background worker retries every 30 seconds. Opening the client, refreshing or launching again also retries. If another client advanced the server revision, the server retains the upload as a conflict copy and the client fetches the current save. Open the game's **Save history** and choose **Restore** to make an earlier copy current. Clients receive the restored copy on their next sync.

### Upload Bloodborne saves

To bring in saves from a Lantern Engine you already use, close the game, open Bloodborne's page on the server from that computer and choose **Save history → Add saves from this computer**. Select Lantern Engine's `savedata` folder, normally inside its `user` folder, or the `SPRJ0005` folder itself, then **Upload saves**. The upload becomes the current save, and devices fetch it on their next sync. Saves already in the history stay there. A device's own unsynced saves are kept as a conflict copy. If you use player profiles in Lantern Engine, choose one profile's folder at a time.

### Choose save folders on a client

In the desktop apps, select an installed game and choose **Manage → Save folders…** to see where its saves are. **Add folder…** lets you browse to the right one, and **Detect automatically** goes back to automatic detection. In Decky, use **Choose save folder**.

The choice is stored on the server as one of the locations above, so every device uses its own copy of the same folder, including inside a Proton prefix. Other devices pick it up on their next sync without a game update. Folders that other devices can't match, such as `D:\Saves`, are refused. Choose the folder that holds only the game's saves, as settings and logs beside them would sync too.

If another device already has different saves in that folder, they are kept in **Save history** as a conflict copy and replaced by the server's. The server and clients both need v0.1.26 or later.

### Save sync indicator

The desktop apps show an overall light beside **Refresh**, and a line for the selected game. Hover over the overall light to see every installed game. **Sync now** syncs the selected game, and **Refresh** syncs all of them. The Decky panel shows the same information each time it opens or you choose **Refresh library**, and has **Sync saves now** for the selected game.

| Light | Meaning |
| --- | --- |
| Green | Every installed game has saves, the last sync worked and nothing has changed since |
| Amber | Something needs attention: no saves found, changes not synced yet, the server is unreachable, or another device saved first |
| Red | A sync failed. The game's line shows the reason |
| Grey | No games are installed |

The game's line also says when it was last launched through Home Arcade on this device, recorded from v0.1.23 onwards.

**No saves found** means that none of the checked folders contain files. If you have played it, check that its shortcut starts Home Arcade and that its save directories are correct. A conflict stays amber until a newer save syncs, either from playing on or from choosing **Restore** on the server.

Uninstall syncs configured saves before removing the Steam shortcut. If the server cannot complete the sync, the uninstall stops. Windows user-profile folders and the Home Arcade Proton prefix on Linux stay on the device. Inside the game installation, Home Arcade removes unchanged game files and keeps configured save directories, changed files and newly created files in a sibling folder named `<game-id>.uninstalled-<suffix>/files/`. Each uninstall gets its own folder. For an unrecognized save location, copy the retained file back to its original relative path with the game closed.

On the first sync after a reinstall, a surviving local save is uploaded before the current server snapshot is applied. If the server already has a revision, the local upload is kept in **Save history** as a conflict copy. Select **Restore** there to make that version current.

Server state lives in `/var/lib/homearcade` with the supplied service. Stop the service before copying that directory for a consistent backup. Client settings, pending uploads and Proton prefixes live in `~/.homearcade`. Each save snapshot supports up to 512 MiB compressed and 2 GiB unpacked.

### Google Drive backup

The server can copy every new save to your own Google Drive. It is a one-way backup: Home Arcade never reads saves back from Drive, or changes or deletes anything there. Google only lets it see the files it created.

You need your own free Google client, which takes about five minutes to set up once:

1. Open the [Google Cloud console](https://console.cloud.google.com/), create a project and enable the **Google Drive API**.
2. Set up the **Google Auth Platform** (the OAuth consent screen) with any app name, and choose **External**.
3. Under **Audience**, choose **Publish app**. While an app is in testing, Google ends its sign-ins after seven days.
4. Under **Clients**, create an OAuth client of type **TVs and Limited Input devices**. Copy its client ID and secret.
5. In Home Arcade, open **Settings → Google Drive backup**, paste both and choose **Connect Google Drive**. Open the link it shows on any device and enter the code.

Existing save history uploads first, then each new save soon after it reaches the server. Failed uploads retry every 15 minutes, and the light on the settings page shows the result. Saves appear as `Home Arcade saves/<game>/<time> - Save <number> - <label>.zip`.

To restore a save normally, use **Save history**. If the server is lost, download the ZIP from Drive. Its folders match the save locations above, so you can copy the files back by hand. Drive holds saves only, not games, the catalog or pairing keys.

The client secret and Google sign-in are stored unencrypted in the server data volume. **Disconnect** removes the sign-in and leaves your Drive files alone.

## Verification

Install the server extra, then run `python -m unittest discover -s tests -v` from the repository. The integration tests use temporary libraries, Steam profiles and an HTTP server on loopback.

To build the Decky ZIP locally, build the Linux AppImage with `deploy/client/linux.sh` first (see the Linux clients job for its dependencies). Then run `npm ci`, `npm run build` and `python3.12 package_plugin.py` inside `decky/`. The result is `dist/clients/HomeArcade-Decky.zip` at the repository root.

<details><summary>Interface artwork</summary>

The built-in image generator produced the shared library and pairing illustration in [arcade.webp](homearcade/static/arcade.webp). Its prompt was “A panoramic cinematic photograph of a single vintage Japanese sit-down arcade cabinet in a dark midnight-teal room, CRT screen glowing warm amber with abstract vector mountains, copper edge light, tactile material and subtle film grain. Place the cabinet on the right, leave the left shadowed for interface text. Wide landscape composition. No words, logos, people or interface elements.”

</details>
