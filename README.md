<p align="center">
  <img src="assets/cz-audiobook.png" alt="CPZ-Audiobook icon" width="96" />
</p>

<h1 align="center">CPZ-Audiobook</h1>

<p align="center">
  A lightweight, battery-first, zero-database <strong>.m4b</strong> audiobook player built specifically for the <strong>M5Stack CardputerZero</strong> (Raspberry Pi CM0 · 512 MB RAM · 320×170 LCD · 46-key keyboard).
</p>

---

## Screenshots (Native 320×170 UI)

| Library (SD & USB) | Start Options |
| :---: | :---: |
| ![Library](docs/screenshots/library.png) | ![Start Options](docs/screenshots/start_modal.png) |
| **Now Playing** | **Player Menu** |
| ![Now Playing](docs/screenshots/playing.png) | ![Player Menu](docs/screenshots/menu.png) |

---

## Highlights

- **Built for `.m4b` Audiobooks (and Multi-File Folders)**:
  - Native support for `.m4b` / `.m4a` / `.opus` files with embedded chapters (via `ffprobe`, a built-in zero-dependency pure-Python MP4 `chpl` parser, and `mpv` runtime chapter lists), plus multi-file `.mp3`/`.flac`/`.ogg` folders naturally sorted as chapters.
- **Explicit Start Options**:
  - Selecting a book gives clear choices every time:
    - **Resume** (`Ch N · MM:SS`, with optional 3-second smart rewind)
    - **Play from start of chapter** (`Ch N · 00:00`)
    - **Play from start of book** (`Ch 1 · 00:00`)
    - **Choose chapter...**
  - Restart Chapter and Restart Book are also available anytime from **Now Playing → `8` (Menu)**.
- **microSD + USB Flash Drive Support**:
  - Scans `~/Audiobooks` on the microSD card **and** mounted USB flash drives (`/media/*`, `/run/media/*`, `/mnt/*`), with in-app USB mount & safe eject controls.
  - Books are keyed by a fast content fingerprint instead of mount path, so unplugging and replugging a USB flash drive never loses your chapter or timestamp.
  - *Hardware tip*: Flip the CardputerZero's left-side **USB Switch to Host (right / down)** to read USB flash drives.
- **Zero-Database Atomic JSON State (~5 KB)**:
  - No SQLite or background database engine. Per-book chapter index, timestamp inside the chapter, playback speed, and settings live in `~/.local/share/cz-audiobook/progress.json`, written atomically (`tmp → fsync → os.replace`) with `.bak` recovery.
- **Pitch-Corrected Speed up to 3.0×**:
  - Driven by a memory-tuned headless `mpv` audio engine (`--no-video --load-scripts=no --ytdl=no --cache=no --demuxer-max-bytes=2M --audio-pitch-correction=yes`) supporting **0.50× to 3.00×** in `0.05×` or `0.10×` steps.
- **Bluetooth Headphones**:
  - On-demand `bluetoothctl` + `pactl` manager to scan, pair, connect/disconnect headphones, switch output sinks (Bluetooth vs speaker/3.5mm jack), honor AVRCP headphone media buttons even while pocket-locked, and auto-pause on Bluetooth disconnect.
- **Battery-First Design**:
  - Event-driven `select()` loop directly to `/dev/fb*` (`panel-mipi-dbid` / ST7789V) with zero NumPy/Pygame overhead on-device.
  - Automatic LCD backlight sleep (`/sys/class/backlight/*`) with **0 redraws/sec** while audio keeps playing.
  - Pocket key-lock (`TAB` → `ENTER` to unlock, matching CardputerZero OS), sleep timer (`15 / 30 / 45 / 60 min / End of Chapter`), BQ27220 battery readout, and optional Wi-Fi power-save toggle.

---

## Installation on CardputerZero

### Option 1: Build & Deploy Over SSH (from a Linux host)

```bash
git clone https://github.com/FelixATR/CPZ-Audiobook.git
cd CPZ-Audiobook
bash packaging/deploy_ssh.sh <username>@<cardputerzero-ip>
```

This builds `dist/cz-audiobook_<version>_arm64.deb`, copies it to the CardputerZero, installs dependencies (`python3-pil`, `python3-evdev`, `mpv`), registers **Audiobook** in `/usr/share/APPLaunch`, and sets backlight permissions for battery sleep.

### Option 2: Build `.deb` Locally & Install on Device

```bash
bash packaging/build_deb.sh
# Copy dist/cz-audiobook_*_arm64.deb to your CardputerZero, then run:
sudo apt-get update
sudo apt-get install -y ./cz-audiobook_*_arm64.deb
```

Once installed, **Audiobook** appears directly on the CardputerZero HOME screen. Put `.m4b` files in `~/Audiobooks` or on a USB flash drive (with the USB Switch in **Host** mode).

### Publishing to the CardputerZero AppStore (`cardputer.cc`)

The repository includes [app-builder.json](app-builder.json) (share code `AUBK`), `256×256` icon, `320×170` screenshots, and a store-compliant `.deb` layout validated in CI (`python3 packaging/validate_store.py`). To submit a build:

- **Web portal**: build `dist/cz-audiobook_*_arm64.deb` with `bash packaging/build_deb.sh` (or download it from GitHub Actions artifacts) and upload at [dev.cardputer.cc](https://dev.cardputer.cc).
- **`czdev` CLI**: from this repo root, run `czdev publish --deb dist/cz-audiobook_*_arm64.deb` (from [CardputerZero/AppBuilder](https://github.com/CardputerZero/AppBuilder)).
- *First release note*: new apps require posting a short video of the app running on a physical CardputerZero in the submission PR comments for maintainer review; subsequent version updates auto-merge.

---

## Controls

| Key | Action |
|---|---|
| `F` / `X` or `Up` / `Down` | Move selection / Adjust playback speed (Now Playing) |
| `Z` / `C` or `Left` / `Right` | Skip `-15s` / `+30s` (Now Playing) |
| `ENTER` / `SPACE` | Open / Select / Play-Pause |
| `4` / `5` / `6` / `7` / `8` | Context footer bar (`-15s`, `+30s`, `Spd+`, `Chapters`, `Menu`) |
| `fn + Q` / `fn + W` / `fn + E` | Play-Pause / Prev Chapter / Next Chapter |
| `fn + A` / `fn + S` / `fn + D` | Mute / Volume Down / Volume Up |
| `fn + U` / `fn + I` | Screen Brightness Down / Up |
| `TAB` | Pocket Lock (`TAB` then `ENTER` to unlock) |
| `fn + H` | Show / Hide Controls Help |
| Short `ESC` / Hold `ESC` | Go back / Exit to CardputerZero HOME launcher |

Bluetooth headphone media keys (`Play/Pause`, `Next`, `Prev`, `Vol+/-`) continue working even when the screen is off and pocket-locked.

---

## Development & Testing

Run the automated test suite (no CardputerZero hardware or `mpv` required):

```bash
python3 -m unittest discover -s tests -v
```

Run the optional desktop SDL2/Pygame simulator (`pip install pygame` + `mpv`):

```bash
python3 run.py --backend sdl --scale 3 --book-dir ~/Audiobooks
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the RAM budget, `progress.json` format, `.m4b` chapter handling, and `APPLaunch` packaging details.

---

## Troubleshooting

- Startup or runtime errors are logged to `~/.local/share/cz-audiobook/app.log`.
- Audio engine (`mpv`) diagnostics are logged to `~/.local/share/cz-audiobook/mpv.log`.
- If a USB drive isn't listed, verify the CardputerZero left-side **USB Switch** is slid **right / down (Host mode)**, then open **Storage / USB (`6`) → Mount USB Flash Drive**.

## Author & License

Developed by **Felix Atter** ([FelixATR](https://github.com/FelixATR)). Licensed under the [MIT License](LICENSE).
