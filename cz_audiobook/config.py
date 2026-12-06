"""Configuration constants and defaults for CardputerZero Audiobook Player."""

from __future__ import annotations

import os
from pathlib import Path

APP_NAME = "Audiobook"
APP_SLUG = "cz-audiobook"
APP_VERSION = "0.1.2"

# CardputerZero 1.9" IPS LCD native resolution (landscape)
SCREEN_W = 320
SCREEN_H = 170
STATUS_BAR_H = 20
FOOTER_BAR_H = 20

# Supported audio extensions
SINGLE_FILE_CHAPTER_EXTS = {".m4b", ".m4a", ".mp4", ".opus", ".ogg", ".mkv"}
AUDIO_EXTS = {".m4b", ".m4a", ".mp3", ".opus", ".ogg", ".flac", ".wav", ".aac", ".wma"}

# Speed settings (supports up to 3.0x; user requested >= 2.5x)
SPEED_MIN = 0.50
SPEED_MAX = 3.00
SPEED_DEFAULT = 1.00
SPEED_PRESETS = [0.75, 1.00, 1.25, 1.50, 1.75, 2.00, 2.25, 2.50, 2.75, 3.00]
SPEED_STEP_FINE = 0.05
SPEED_STEP_COARSE = 0.10

# Skip intervals (seconds)
SKIP_BACK_SEC = 15
SKIP_FORWARD_SEC = 30
RESUME_SMART_REWIND_SEC = 3.0  # slight rewind on resume so you catch context

# Power / battery-saving defaults
DEFAULT_SCREEN_TIMEOUT_SEC = 30
SCREEN_TIMEOUT_OPTIONS = [15, 30, 60, 120, 0]  # 0 = Never auto-off
SLEEP_TIMER_OPTIONS = [0, 15, 30, 45, 60, -1]  # 0 = Off, -1 = End of Chapter
PROGRESS_SAVE_INTERVAL_SEC = 60.0  # Flush JSON at most once/min during steady play
PLAYING_REDRAW_INTERVAL_SEC = 1.0  # 1 Hz clock/bar update when screen is awake
IDLE_POLL_TIMEOUT_SEC = 2.0        # Slow idle wakeups when paused

# Long-press ESC threshold (matches CardputerZero OS convention)
ESC_LONG_PRESS_SEC = 0.75

# Default paths
def get_data_dir() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    d = base / APP_SLUG
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_state_file() -> Path:
    return get_data_dir() / "progress.json"


def get_default_sd_dirs() -> list[Path]:
    """Candidate audiobook directories on the microSD card."""
    home = Path.home()
    env_dir = os.environ.get("CZ_AUDIOBOOK_DIR")
    dirs: list[Path] = []
    if env_dir:
        dirs.append(Path(env_dir).expanduser())
    dirs.extend([
        home / "Audiobooks",
        home / "audiobooks",
        home / "Books",
        home / "Music" / "Audiobooks",
    ])
    # Deduplicate while preserving order
    seen: set[Path] = set()
    unique: list[Path] = []
    for p in dirs:
        rp = p.resolve() if p.exists() else p
        if rp not in seen:
            seen.add(rp)
            unique.append(p)
    return unique


# Standard Linux mount roots where USB flash drives appear
USB_MOUNT_ROOTS = [
    Path("/media"),
    Path("/run/media"),
    Path("/mnt"),
]

# Font search order (CardputerZero ships DejaVu / APPLaunch fonts)
FONT_CANDIDATES_REGULAR = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/APPLaunch/share/font/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
]
FONT_CANDIDATES_BOLD = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/APPLaunch/share/font/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]
FONT_CANDIDATES_MONO = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]
