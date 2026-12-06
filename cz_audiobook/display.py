"""Display backends for 320x170 output:
1. FbdevDisplay: Direct Linux framebuffer (/dev/fb*) for CardputerZero — zero NumPy required.
2. SdlDisplay: Pygame/SDL2 scaled window for desktop development & testing.
3. HeadlessDisplay: Offscreen Pillow buffer for unit tests & screenshot export.
"""

from __future__ import annotations

import array
import fcntl
import mmap
import os
import struct
import sys
from pathlib import Path
from typing import Protocol

from PIL import Image

from .config import SCREEN_H, SCREEN_W

FBIOGET_VSCREENINFO = 0x4600
FBIOGET_FSCREENINFO = 0x4602
VAR_FMT = "8I"
FIX_FMT = "16sL" + "I" * 6 + "HHHI"

# Optional fast path if numpy is already installed on the device
try:
    import numpy as _np  # type: ignore
except ImportError:
    _np = None

# Tiny precomputed LUTs (~1.5 KB) for zero-NumPy RGB888 -> RGB565 conversion
_R5_LUT = tuple(((v >> 3) & 0x1F) << 11 for v in range(256))
_G6_LUT = tuple(((v >> 2) & 0x3F) << 5 for v in range(256))
_B5_LUT = tuple((v >> 3) & 0x1F for v in range(256))


def rgb_image_to_rgb565(img: Image.Image) -> bytes:
    """Convert an RGB Pillow image to little-endian RGB565 bytes."""
    if img.mode != "RGB":
        img = img.convert("RGB")
    if _np is not None:
        arr = _np.asarray(img, dtype=_np.uint16)
        rgb565 = ((arr[..., 0] & 0xF8) << 8) | ((arr[..., 1] & 0xFC) << 3) | (arr[..., 2] >> 3)
        return rgb565.astype("<u2").tobytes()

    raw = img.tobytes()
    r_lut = _R5_LUT
    g_lut = _G6_LUT
    b_lut = _B5_LUT
    out = array.array("H", (r_lut[r] | g_lut[g] | b_lut[b] for r, g, b in zip(raw[0::3], raw[1::3], raw[2::3])))
    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


def rgb_image_to_bgra32(img: Image.Image) -> bytes:
    """Convert an RGB Pillow image to 32-bit BGRA/BGRX bytes."""
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    r, g, b, a = img.split()
    return Image.merge("RGBA", (b, g, r, a)).tobytes()


def detect_fb_device() -> str:
    """Auto-detect CardputerZero ST7789V LCD framebuffer (often /dev/fb1 or env var)."""
    env_dev = os.environ.get("APPLAUNCH_LINUX_FBDEV_DEVICE") or os.environ.get("CZ_FB_DEVICE")
    if env_dev and Path(env_dev).exists():
        return env_dev

    # Check /sys/class/graphics/fb*/name for the CardputerZero SPI/MIPI LCD panel
    gfx_root = Path("/sys/class/graphics")
    if gfx_root.exists():
        for fb_dir in sorted(gfx_root.glob("fb*")):
            name_file = fb_dir / "name"
            try:
                drv = name_file.read_text().strip().lower()
            except OSError:
                continue
            if any(k in drv for k in ("panel", "mipi", "dbi", "st7789", "cardputer", "ili9")):
                dev_path = f"/dev/{fb_dir.name}"
                if Path(dev_path).exists():
                    return dev_path

    for cand in ("/dev/fb1", "/dev/fb0"):
        if Path(cand).exists():
            return cand
    return "/dev/fb0"


class DisplayBackend(Protocol):
    width: int
    height: int

    def present(self, img: Image.Image) -> None: ...
    def blank(self) -> None: ...
    def close(self) -> None: ...


class FbdevDisplay:
    """Direct Linux framebuffer backend for CardputerZero (320x170 RGB565 or 32bpp)."""

    def __init__(self, device: str | None = None) -> None:
        self.device = device or detect_fb_device()
        self.width = SCREEN_W
        self.height = SCREEN_H
        self._fd = os.open(self.device, os.O_RDWR)
        self._bpp = 16
        self._line_length = SCREEN_W * 2
        self._smem_len = SCREEN_W * SCREEN_H * 2
        self._mm: mmap.mmap | None = None
        self._init_fb()

    def _init_fb(self) -> None:
        vbuf = bytearray(160)
        fcntl.ioctl(self._fd, FBIOGET_VSCREENINFO, vbuf)
        xres, yres, _xv, _yv, _xo, _yo, bpp, _gray = struct.unpack_from(VAR_FMT, vbuf, 0)

        fbuf = bytearray(struct.calcsize(FIX_FMT))
        fcntl.ioctl(self._fd, FBIOGET_FSCREENINFO, fbuf)
        fields = struct.unpack(FIX_FMT, fbuf)
        self._smem_len = fields[2]
        self._line_length = fields[8]
        self._bpp = bpp
        if xres > 0 and yres > 0:
            self.width = xres
            self.height = yres
        self._mm = mmap.mmap(self._fd, self._smem_len, mmap.MAP_SHARED, mmap.PROT_WRITE | mmap.PROT_READ)

    def present(self, img: Image.Image) -> None:
        if self._mm is None:
            return
        frame = img
        if frame.size != (self.width, self.height):
            frame = frame.resize((self.width, self.height), Image.Resampling.NEAREST)

        if self._bpp == 16:
            data = rgb_image_to_rgb565(frame)
            row_bytes = self.width * 2
        elif self._bpp == 32:
            data = rgb_image_to_bgra32(frame)
            row_bytes = self.width * 4
        else:
            data = rgb_image_to_rgb565(frame)
            row_bytes = self.width * 2

        if self._line_length == row_bytes:
            self._mm.seek(0)
            self._mm.write(data[: self._smem_len])
        else:
            for y in range(self.height):
                src_off = y * row_bytes
                dst_off = y * self._line_length
                if dst_off + row_bytes <= self._smem_len:
                    self._mm[dst_off : dst_off + row_bytes] = data[src_off : src_off + row_bytes]

    def blank(self) -> None:
        if self._mm is not None:
            self._mm.seek(0)
            self._mm.write(b"\x00" * self._smem_len)

    def close(self) -> None:
        if self._mm is not None:
            try:
                self._mm.close()
            except OSError:
                pass
            self._mm = None
        if self._fd >= 0:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = -1


class SdlDisplay:
    """Pygame / SDL2 desktop simulator (320x170 scaled cleanly)."""

    def __init__(self, scale: int = 3, title: str = "CardputerZero Audiobook (Sim)") -> None:
        import pygame  # type: ignore

        self._pg = pygame
        self.scale = max(1, scale)
        self.width = SCREEN_W
        self.height = SCREEN_H
        pygame.init()
        pygame.display.set_caption(title)
        self._screen = pygame.display.set_mode((SCREEN_W * self.scale, SCREEN_H * self.scale))

    def present(self, img: Image.Image) -> None:
        if img.mode != "RGB":
            img = img.convert("RGB")
        surf = self._pg.image.fromstring(img.tobytes(), img.size, "RGB")
        if self.scale != 1:
            surf = self._pg.transform.scale(surf, (self.width * self.scale, self.height * self.scale))
        self._screen.blit(surf, (0, 0))
        self._pg.display.flip()

    def blank(self) -> None:
        self._screen.fill((0, 0, 0))
        self._pg.display.flip()

    def close(self) -> None:
        try:
            self._pg.quit()
        except Exception:
            pass


class HeadlessDisplay:
    """Offscreen display for tests and PNG screenshot export."""

    def __init__(self, save_last_path: Path | None = None) -> None:
        self.width = SCREEN_W
        self.height = SCREEN_H
        self.last_image: Image.Image | None = None
        self.present_count: int = 0
        self.is_blanked: bool = False
        self._save_last_path = save_last_path

    def present(self, img: Image.Image) -> None:
        self.last_image = img.copy()
        self.present_count += 1
        self.is_blanked = False
        if self._save_last_path is not None:
            self.last_image.save(self._save_last_path)

    def blank(self) -> None:
        self.last_image = Image.new("RGB", (self.width, self.height), (0, 0, 0))
        self.is_blanked = True

    def close(self) -> None:
        pass
