#!/usr/bin/env python3
"""Entry point for CardputerZero Audiobook Player."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from cz_audiobook.app import AudiobookApp
from cz_audiobook.display import FbdevDisplay, HeadlessDisplay, SdlDisplay
from cz_audiobook.input_evdev import DummyInput, EvdevInput, SdlInput
from cz_audiobook.library import LibraryScanner
from cz_audiobook.state import StateStore


def _auto_backend() -> str:
    if os.environ.get("APPLAUNCH_LINUX_FBDEV_DEVICE"):
        return "fbdev"
    # On CardputerZero (aarch64 Linux with /dev/fb* and no DISPLAY), prefer fbdev
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        if Path("/dev/fb1").exists() or Path("/dev/fb0").exists():
            return "fbdev"
    try:
        import pygame  # noqa: F401
        return "sdl"
    except ImportError:
        return "fbdev"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CardputerZero Audiobook Player")
    parser.add_argument(
        "--backend",
        choices=["auto", "fbdev", "sdl", "headless"],
        default="auto",
        help="Display/input backend (fbdev on CardputerZero, sdl on desktop)",
    )
    parser.add_argument("--fb-device", default=None, help="Override framebuffer device (e.g. /dev/fb1)")
    parser.add_argument("--scale", type=int, default=3, help="Window scale for SDL desktop simulator")
    parser.add_argument("--book-dir", action="append", default=None, help="Extra audiobook folder(s) to scan")
    parser.add_argument("--usb-root", action="append", default=None, help="Extra USB mount root(s) to scan")
    parser.add_argument("--state-file", default=None, help="Override path to progress.json")
    args = parser.parse_args(argv)

    backend = _auto_backend() if args.backend == "auto" else args.backend

    if backend == "fbdev":
        display = FbdevDisplay(device=args.fb_device)
        inp = EvdevInput()
    elif backend == "sdl":
        display = SdlDisplay(scale=args.scale)
        inp = SdlInput()
    else:
        display = HeadlessDisplay()
        inp = DummyInput()

    sd_dirs = [Path(p).expanduser() for p in args.book_dir] if args.book_dir else None
    usb_roots = [Path(p).expanduser() for p in args.usb_root] if args.usb_root else None
    state = StateStore(Path(args.state_file).expanduser()) if args.state_file else StateStore()
    scanner = LibraryScanner(sd_dirs=sd_dirs, usb_mount_roots=usb_roots)

    app = AudiobookApp(display, inp, state_store=state, scanner=scanner)
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
