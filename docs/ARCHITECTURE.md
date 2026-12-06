# Architecture & Design Notes

`CPZ-Audiobook` is engineered specifically around the **M5Stack CardputerZero** hardware constraints:

- **SoC**: Raspberry Pi CM0 (RP3A0 / BCM2837, quad-core Cortex-A53 @ 1 GHz)
- **RAM**: 512 MB LPDDR2 (no GPU acceleration)
- **Display**: 1.9" 320×170 IPS LCD exposed via Linux framebuffer (`panel-mipi-dbid`, RGB565)
- **Power**: 1750 mAh battery with BQ27220 fuel gauge (~2.5W idle on CM0)
- **Launcher**: `APPLaunch` (`/usr/share/APPLaunch`) running under the user session

---

## 1. RAM & Power Budget

| Component | Est. RSS | Notes |
|---|---|---|
| Python 3 + Pillow + `evdev` | ~15–20 MB | Zero NumPy, zero Pygame, zero SQLite on-device |
| Headless `mpv` audio engine | ~14–18 MB | `--no-video --load-scripts=no --ytdl=no --cache=no --demuxer-max-bytes=2M` |
| State (`progress.json`) | ~5 KB | Atomic JSON file in `~/.local/share/cz-audiobook/` |
| **Total** | **~30–38 MB** | **< 8% of 512 MB RAM** |

### Event-Driven Battery Saving
- The main loop in `cz_audiobook/app.py` blocks inside `select.select()` on the `evdev` input FDs and the `mpv` Unix IPC socket FD — **zero busy-wait loops and zero background threads**.
- When the LCD is awake during playback, UI refreshes are capped to **1 Hz**.
- After the inactivity timeout (default `30s`), the framebuffer is blanked, `/sys/class/backlight/*` brightness is set to `0`, and UI redraws drop to **0 Hz** while audio continues playing.
- Bluetooth AVRCP headphone buttons bypass the pocket lock without waking the backlight.

---

## 2. Atomic JSON Persistence (`cz_audiobook/state.py`)

Listening progress is stored in `~/.local/share/cz-audiobook/progress.json`:

```json
{
  "version": 1,
  "last_book_id": "project_hail_mary_a1b2c3d4e5f60708",
  "settings": {
    "screen_timeout_sec": 30,
    "pocket_lock_on_sleep": true,
    "speed_step": 0.1,
    "default_speed": 1.0,
    "smart_rewind": true,
    "auto_pause_bt_disconnect": true,
    "wifi_powersave": false
  },
  "books": {
    "project_hail_mary_a1b2c3d4e5f60708": {
      "title": "Project Hail Mary",
      "source": "usb",
      "chapter_index": 1,
      "chapter_title": "Chapter 2: The Lab",
      "chapter_pos": 512.0,
      "chapter_duration": 1200.0,
      "book_pos": 1432.0,
      "book_duration": 3600.0,
      "total_chapters": 3,
      "speed": 2.5,
      "finished": false,
      "updated_at": 1796520000
    }
  }
}
```

### Crash Safety & SD Wear Reduction
- Every write goes to `progress.json.tmp` → `flush()` → `os.fsync()` → rotates previous file to `progress.json.bak` → atomic `os.replace()`.
- If `progress.json` is ever truncated, `StateStore.load()` transparently recovers from `progress.json.bak`.
- During steady playback, state flushes to disk at most once every **60 seconds**, plus immediately on pause, seek, chapter change, book switch, and `SIGTERM`/`SIGINT` (power-switch shutdown).

---

## 3. `.m4b` Chapter Discovery & USB Fingerprinting (`cz_audiobook/library.py`)

- **3-Tier `.m4b` Chapter Extraction**:
  1. `ffprobe` JSON chapter readout (handles both QuickTime text chapter tracks and Nero `chpl` atoms).
  2. Pure-Python MP4 box walker for `moov/udta/chpl` chapters (fallback if `ffprobe` is absent).
  3. Runtime `mpv` `chapter-list` IPC observer once the file loads.
- **Multi-File Folder Books**: Directories containing `.mp3`/`.flac`/`.ogg`/`.m4a` files are naturally sorted (`Chapter 2` before `Chapter 10`) and treated as sequential chapters with automatic EOF advancement.
- **Stable Book Fingerprints**: `compute_book_fingerprint()` hashes book title, filenames, file sizes, and a 2 KB head + 2 KB tail sample of the first file using BLAKE2b — never the mount path. Unplugging a USB flash drive and mounting it later at a different path preserves your exact chapter and timestamp.

---

## 4. Direct Framebuffer Renderer (`cz_audiobook/display.py`)

- Auto-detects the CardputerZero display via `APPLAUNCH_LINUX_FBDEV_DEVICE`, `/sys/class/graphics/fb*/name` (`panel-mipi-dbid`, `st7789`, etc.), or `/dev/fb1`/`/dev/fb0`.
- Converts Pillow `RGB` frames to little-endian `RGB565` using precomputed 256-entry lookup tables (~1.5 KB RAM, zero NumPy dependency) and supports 32-bit framebuffers as well.
- Provides `SdlDisplay` (Pygame/SDL2) for desktop development and `HeadlessDisplay` for automated testing and screenshot generation.

---

## 5. `APPLaunch` Integration (`packaging/`)

Installed file layout on CardputerZero:

```text
/usr/lib/tmpfiles.d/cz-audiobook.conf
/usr/share/APPLaunch/
├── applications/cz-audiobook.desktop
├── bin/run-cz-audiobook
├── share/images/cz-audiobook.png
└── apps/cz-audiobook/
    ├── run.py
    └── cz_audiobook/*.py
```

The `postinst` script and `systemd-tmpfiles` rule (`/usr/lib/tmpfiles.d/cz-audiobook.conf`) grant the `video` group write access to `/sys/class/backlight/*/brightness` so `APPLaunch` (which runs under the user account rather than `root`) can turn off the LCD backlight during sleep.
