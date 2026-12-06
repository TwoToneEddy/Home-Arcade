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
docker compose exec server python -m homearcade.account setup-code
```

Open `http://192.168.1.20:48960` using the server's LAN address. Use the one-time setup code to create your admin username and password. **Keep me signed in** remembers this browser for 31 days of inactivity. **Settings → Client pairing** shows the key for Windows, Bazzite and Decky clients. Existing client pairings survive upgrades. Use the web UI over your trusted LAN.

The server uses host networking. Allow TCP 48960 and UDP 48961 from the LAN. The library mounts read-only at `/library`. The named `server-data` volume holds your account, client pairing key, catalog, artwork and saves.

### Server updates

On a Linux Docker Compose release installation with systemd and Python 3.8+, run these commands **once** from the existing Compose directory, as the same user who runs Docker:

```sh
curl -fLO https://github.com/TwoToneEddy/Home-Arcade/releases/latest/download/homearcade-update.py &&
  python3 homearcade-update.py enable
```

This upgrades an older release, installs a user-level timer, and enables updates from **Settings → Server updates**. The helper enables systemd user lingering so the timer works after SSH logout. If your server asks for elevated permission, use the command printed by the installer. On your first visit after upgrading from pairing-key login, use the setup code printed by the helper. You can retrieve it with the setup command above.

Settings checks GitHub's latest stable release when opened and caches the result for an hour. **Check for updates** refreshes it immediately. Choose **Install** when ready. The host checks the published Compose checksum, pulls the release image, and waits for a healthy replacement before saving the new configuration. If startup fails it brings the previous configuration back. The existing `.env` and data volume stay in place. Server updates require a standard release Compose file and access to GitHub and GHCR. For source and native service installations, update through the original installation method.

For updater logs, use `journalctl --user -u homearcade-update.service`. To disable UI installation, run `systemctl --user disable --now homearcade-update.timer`. To back up data before a release, run `docker compose stop server`, `docker compose cp server:/var/lib/homearcade/. ./homearcade-backup`, then `docker compose start server`. Store the backup privately.

If you forget the admin password, run `docker compose exec server python -m homearcade.account reset`, then `docker compose restart server`. Use the printed setup code to create a replacement account. This signs out existing web sessions. Clients keep their pairing key.

## Native Ubuntu service

Use Python 3.10 or newer. Place this project in `/opt/homearcade`, then run the following from that directory.

```sh
sudo apt install python3-venv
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

Install the service, then read its one-time setup code as the service user.

```sh
sudo install -m 0644 deploy/homearcade.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now homearcade
sudo systemctl status homearcade
sudo systemd-run --quiet --pipe --wait -p DynamicUser=yes -p User=homearcade -p StateDirectory=homearcade /opt/homearcade/.venv/bin/python -m homearcade.account setup-code --data /var/lib/homearcade
```

Open `http://192.168.1.20:48960` and create your admin account using that code. Use your server's actual address. Allow TCP 48960 and UDP 48961 from your LAN subnet in the server firewall. Discovery uses IPv4 broadcast on the local subnet. Clients can also use the server URL directly. Pairing and transfers use plain HTTP on the trusted LAN.

For a foreground server or multiple library roots, use the following command with your own directories. The service accepts the same repeated `--library` argument in its `ExecStart` line.

```sh
.venv/bin/homearcade-server --bind 192.168.1.20 --data ~/homearcade-data \
  --library '/srv/Windows Games' --library /mnt/other-games
```

## Publish a game

Choose **Add game → Browse server files**, open the game's folder and select its launch executable. Home Arcade fills in both paths. If the executable lives in a subfolder such as `bin/`, select **Use this game folder** at the installation root first, then navigate to the executable. Longshot and Lantern Engine entries only need the folder. You can also enter paths manually.

Under **Find a game**, search the suggested title or paste a SteamGridDB game page URL and select the matching Steam release. **Find on SteamGridDB ↗** opens the website's search. The editor fills in the Steam title and description and previews the available original cover, hero, logo and icon. This uses public Steam metadata and SteamGridDB's Steam links without an API key. Games without a matching Steam release can use a manually entered title and custom images.

Imported artwork is stored in the server data volume and included in the client download. Individual **Custom image paths** override the corresponding imported images. Missing slots use generated title artwork. You can also open an existing entry, select its Steam release and publish to offer clients an update.

Enter the actual game executable so the launcher can wait until gameplay ends. Use **Add argument** for each launch option. For prerequisites choose **Add installer**, enter a relative path such as `redist/vc_redist.x64.exe`, then add arguments such as `/install`, `/quiet` and `/norestart`. Prerequisites run in the order shown. Use executable installers with unattended arguments appropriate to each installer.

Choose **Publish version** after changing source files, settings or artwork. Publishing hashes the files and assigns an update revision, even when the display version stays the same. Keep the published source tree available and stable during transfers. Removing an entry unregisters it from the catalog.

### Longshot and Lantern Engine

Choose **Add game**, enter the folder holding your own game files on the server HDD, and choose **Launch method**. The executable field disappears for these two methods. Publish the entry as usual. The client copies the game data through the normal verified download, then fetches the official x86-64 runtime for its operating system. First setup needs internet access. Subsequent installs can reuse verified runtime downloads.

| Launch method | What belongs in the server folder | What happens on the client |
| --- | --- | --- |
| Longshot | One supported `.nup` or `.nx`, or one dump containing both `romfs/` and `exefs/`. | Runs the official v4.0.0 builder locally, using its Windows executable or native Linux binary. The first build may take 10–20 minutes or longer. Home Arcade keeps a dedicated profile and launches the resulting game through Longshot. |
| Lantern Engine by Awaken | Your Bloodborne CUSA03173 dump with update 1.09 and one game folder containing `eboot.bin`. | Installs the official v0.9.43 Windows or Linux package and passes the local game folder to its native launch command. Linux requires Vulkan and a system `python3`. |

Home Arcade selects save directories for both methods and syncs them through the existing save history. For a failed Longshot build, the client reports the location of `runtime-setup.log`. Check game-version and hardware requirements in the upstream guides. [Longshot installation](https://longshot.magicbean.dev/install/) · [Longshot build options](https://longshot.magicbean.dev/settings/advanced/) · [Lantern Engine](https://github.com/Awakenchan/LanternEngine)

## Install the desktop client

On the client machine, open **Get the app** at `http://<server-ip>:48960/clients`. You can download the installer before signing in. Both x86-64 downloads also ship as GitHub Release assets. Each includes its own Python runtime and graphical toolkit.

- **Windows:** Open **HomeArcade-Setup.exe**. The installer adds **Home Arcade** to Start for the current user and offers to open it. Close the running client before installing an update.
- **Bazzite:** Switch to Desktop Mode. Download **HomeArcade.AppImage**, right-click it in Dolphin, open **Properties → Permissions**, and allow execution. Double-click the file. On first launch it installs a persistent application copy and menu entry for this user. Launch a newer download to update that copy.

Choose **Connect server**. The app looks for the server on the LAN. Enter the pairing key and choose **Connect**. The game installation folder has a default and a folder picker. If discovery times out, enter the server URL shown in your browser, up to and including `:48960`. Under **Steam settings**, **Steam folder** points to the Steam installation containing `userdata`. If several accounts share the device, enter your numeric `userdata` folder name in **Account number**.

Select a game cover and choose **Install game**. Exit Steam completely while installing, patching or uninstalling. On Bazzite, install Proton and its corresponding Steam Linux Runtime through native Steam. Reopen Steam after installing and launch from your library or Gaming Mode. The shortcut handles save sync and selects Proton automatically.

Use **Refresh** to see published updates. **Install update** transfers changed game files. **Manage → Download in full** downloads the published game files again while preserving existing files in configured save directories. Both approaches check hashes and can resume interrupted downloads. **Manage → Uninstall game** syncs saves before removing the game and shortcut.

## Install in Gaming Mode with Decky Loader

On a Bazzite x86-64 device with Decky Loader installed:

1. Open the Quick Access menu → Decky → Settings. Enable **Developer mode**, open **Developer**, and choose **Install Plugin from URL**. Enter `http://<server-ip>:48960/clients/decky/download`. Alternatively, download **HomeArcade-Decky.zip** from **Get the app** or the GitHub Release and choose **Install Plugin from ZIP File**.
2. Open **Home Arcade** in Quick Access. Choose **Find server**, enter the server pairing key, and choose **Connect**. The ZIP includes its own client. If the desktop client is already paired on this account, the plugin uses its settings and installs.
3. Select a game and choose **Install game**. You can close Quick Access during the download. Reopen the panel to see progress and finish registering the shortcut. **Open in Steam** takes you to its game page, where **Play** runs the save-aware launcher.
4. Use **Refresh library** for new versions, **Install update** to patch, or **Uninstall game** to remove a local copy after syncing saves. Steam stays open during plugin operations. If interrupted after the files finish, use **Finish Steam setup** or **Finish removing** in the panel.

The plugin uses the current Steam account and the same default game folder as the desktop client. Its game selector also lists cached installs when the server is offline.

## Tagged releases

To publish a release, push the project to your GitHub repository, then tag the commit you want to ship. For the current `project.version` of `0.1.3` in `pyproject.toml`, run:

```sh
git tag v0.1.3
git push origin v0.1.3
```

For subsequent releases, commit the new `project.version` first and use the matching `vMAJOR.MINOR.PATCH` tag. The local checkout directory can have any name. The workflow runs the integration suite on Windows and Ubuntu, builds and checks the installers, and starts the Compose service twice to check state persistence. A passing tag publishes a versioned Linux/amd64 server image at `ghcr.io/<owner>/<repository>:<tag>` plus a GitHub Release containing both desktop clients, the Decky plugin, the wheel and source distribution, Compose configuration and SHA-256 checksums. Pull requests and branch pushes run the checks without publishing. The workflow uses the repository’s GitHub token.

## Saves and recovery

Automatic detection checks `GAME/Saves`, `GAME/SaveGames`, `DOCUMENTS/My Games/<title>`, `SAVEDGAMES/<title>` and `LOCALAPPDATA/<title>/Saved/SaveGames`. For another layout, enter game-specific **directories** in the management UI, one per line. For example,

```text
DOCUMENTS/My Games/Orbit/Profiles
APPDATA/Orbit/Save
```

The client maps these names to Windows user folders or their counterparts under the game's Proton prefix. `GAME` refers to the installation directory. Configure directories containing only the game's save data. Use consistent rules across devices.

The launcher syncs before starting and after exiting. Offline changes are queued on disk. After an offline exit a background worker retries every 30 seconds. Opening the client, refreshing or launching again also retries. If another client advanced the server revision, the server retains the upload as a conflict copy and the client fetches the current save. Open the game's **Save history** and choose **Restore** to make an earlier copy current. Clients receive the restored copy on their next sync.

Server state lives in `/var/lib/homearcade` with the supplied service. Stop the service before copying that directory for a consistent backup. Client settings, pending uploads and Proton prefixes live in `~/.homearcade`. Each save snapshot supports up to 512 MiB compressed and 2 GiB unpacked.

## Verification

Install the server extra, then run `python -m unittest discover -s tests -v` from the repository. The integration tests use temporary libraries, Steam profiles and an HTTP server on loopback.

To build the Decky ZIP locally, build the Linux AppImage with `deploy/client/linux.sh` first (see the Linux clients job for its dependencies). Then run `npm ci`, `npm run build` and `python3.12 package_plugin.py` inside `decky/`. The result is `dist/clients/HomeArcade-Decky.zip` at the repository root.

<details><summary>Interface artwork</summary>

The built-in image generator produced the shared library and pairing illustration in [arcade.webp](homearcade/static/arcade.webp). Its prompt was “A panoramic cinematic photograph of a single vintage Japanese sit-down arcade cabinet in a dark midnight-teal room, CRT screen glowing warm amber with abstract vector mountains, copper edge light, tactile material and subtle film grain. Place the cabinet on the right, leave the left shadowed for interface text. Wide landscape composition. No words, logos, people or interface elements.”

</details>
