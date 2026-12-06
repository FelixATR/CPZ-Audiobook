"""Pixel-crafted 320x170 UI renderer for CardputerZero's 1.9" IPS LCD.

Design goals:
- Warm dark-slate e-reader/audiobook palette (easy on eyes at night & low glare).
- Respects CardputerZero's 20px top status bar and 20px bottom key-hint bar.
- Explicit start options modal: Resume / Play from Beginning of Chapter / Play from Beginning of Book.
- Crisp typography legible at 1.9 inches without wasted space.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .config import (
    FONT_CANDIDATES_BOLD,
    FONT_CANDIDATES_MONO,
    FONT_CANDIDATES_REGULAR,
    FOOTER_BAR_H,
    SCREEN_H,
    SCREEN_W,
    STATUS_BAR_H,
)
from .hardware import AudioSink, BatteryInfo, BluetoothDevice
from .library import Audiobook, UsbDrive
from .player import PlaybackSnapshot
from .state import AppSettings, BookProgress, format_time

# Color palette (warm night-friendly high-contrast)
BG = (15, 18, 24)
SURFACE = (26, 31, 42)
SURFACE_ALT = (34, 41, 56)
STATUS_BG = (10, 12, 17)
FOOTER_BG = (10, 12, 17)
BORDER = (52, 62, 82)
ACCENT = (245, 166, 35)       # Warm amber (classic audiobook highlight)
ACCENT_DIM = (155, 104, 24)
BLUE = (88, 166, 255)         # Bluetooth / USB indicator
GREEN = (76, 209, 125)        # Playing / Connected / Battery OK
RED = (239, 98, 98)           # Low battery / Error
TEXT = (240, 244, 248)
TEXT_MUTED = (145, 156, 175)
TEXT_DARK = (14, 17, 23)


def _load_font(candidates: list[str], size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for p in candidates:
        if Path(p).exists():
            try:
                return ImageFont.truetype(p, size)
            except OSError:
                continue
    return ImageFont.load_default()


@dataclass
class UiState:
    screen: str = "library"  # library | start_modal | playing | chapters | menu | bluetooth | storage | settings | lock | help
    prev_screen: str = "library"

    # Cursors
    library_idx: int = 0
    start_modal_idx: int = 0
    chapters_idx: int = 0
    menu_idx: int = 0
    bt_idx: int = 0
    storage_idx: int = 0
    settings_idx: int = 0

    # Active data
    selected_book: Audiobook | None = None
    books: list[Audiobook] = field(default_factory=list)
    progress_map: dict[str, BookProgress] = field(default_factory=dict)
    usb_drives: list[UsbDrive] = field(default_factory=list)
    bt_devices: list[BluetoothDevice] = field(default_factory=list)
    audio_sinks: list[AudioSink] = field(default_factory=list)
    bt_connected_name: str = ""

    # System status
    battery: BatteryInfo = field(default_factory=BatteryInfo)
    sleep_timer_label: str = ""
    toast_text: str = ""
    toast_until: float = 0.0
    lock_tab_pressed: bool = False  # For TAB -> ENTER unlock sequence


class Renderer:
    """Renders UiState + PlaybackSnapshot onto a 320x170 RGB Pillow Image."""

    def __init__(self) -> None:
        self.f_xs = _load_font(FONT_CANDIDATES_REGULAR, 9)
        self.f_sm = _load_font(FONT_CANDIDATES_REGULAR, 11)
        self.f_sm_b = _load_font(FONT_CANDIDATES_BOLD, 11)
        self.f_md = _load_font(FONT_CANDIDATES_REGULAR, 13)
        self.f_md_b = _load_font(FONT_CANDIDATES_BOLD, 13)
        self.f_lg_b = _load_font(FONT_CANDIDATES_BOLD, 15)
        self.f_mono = _load_font(FONT_CANDIDATES_MONO, 11)

    def render(
        self,
        ui: UiState,
        snap: PlaybackSnapshot,
        settings: AppSettings,
        now_mono: float,
    ) -> Image.Image:
        img = Image.new("RGB", (SCREEN_W, SCREEN_H), BG)
        draw = ImageDraw.Draw(img)

        if ui.screen == "lock":
            self._draw_lock_screen(draw, ui, snap)
            return img

        self._draw_status_bar(draw, ui, snap)

        if ui.screen == "library":
            self._draw_library(draw, ui, snap)
        elif ui.screen == "start_modal":
            self._draw_start_modal(draw, ui)
        elif ui.screen == "playing":
            self._draw_playing(draw, ui, snap)
        elif ui.screen == "chapters":
            self._draw_chapters(draw, ui, snap)
        elif ui.screen == "menu":
            self._draw_menu(draw, ui, snap)
        elif ui.screen == "bluetooth":
            self._draw_bluetooth(draw, ui)
        elif ui.screen == "storage":
            self._draw_storage(draw, ui)
        elif ui.screen == "settings":
            self._draw_settings(draw, ui, settings)
        elif ui.screen == "help":
            self._draw_help(draw)

        # Toast overlay (brief feedback banner)
        if ui.toast_text and now_mono < ui.toast_until:
            self._draw_toast(draw, ui.toast_text)

        return img

    # --- Helpers ---

    def _truncate(self, draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> str:
        if draw.textlength(text, font=font) <= max_w:
            return text
        ell = "…"
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if draw.textlength(text[:mid] + ell, font=font) <= max_w:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo] + ell

    def _draw_status_bar(self, draw: ImageDraw.ImageDraw, ui: UiState, snap: PlaybackSnapshot) -> None:
        draw.rectangle([(0, 0), (SCREEN_W - 1, STATUS_BAR_H - 1)], fill=STATUS_BG)
        draw.line([(0, STATUS_BAR_H - 1), (SCREEN_W - 1, STATUS_BAR_H - 1)], fill=BORDER)

        titles = {
            "library": "AUDIOBOOKS",
            "start_modal": "START OPTIONS",
            "playing": "NOW PLAYING",
            "chapters": "CHAPTERS",
            "menu": "PLAYER MENU",
            "bluetooth": "BLUETOOTH",
            "storage": "STORAGE / USB",
            "settings": "POWER & SETTINGS",
            "help": "CONTROLS",
        }
        left_title = titles.get(ui.screen, "AUDIOBOOK")
        draw.text((6, 4), left_title, font=self.f_sm_b, fill=ACCENT)

        # Right-aligned indicators: [Sleep] [Speed] [BT] [Battery]
        x = SCREEN_W - 6

        # Battery widget
        bat = ui.battery
        if bat.present and bat.percent is not None:
            pct = bat.percent
            bat_col = GREEN if bat.charging or pct > 30 else (ACCENT if pct > 15 else RED)
            label = f"{pct}%{'+' if bat.charging else ''}"
            lw = int(draw.textlength(label, font=self.f_xs))
            x -= lw
            draw.text((x, 5), label, font=self.f_xs, fill=bat_col)
            # Tiny battery icon
            x -= 16
            draw.rectangle([(x, 6), (x + 12, 13)], outline=bat_col, width=1)
            draw.rectangle([(x + 13, 8), (x + 14, 11)], fill=bat_col)
            fill_w = max(0, int(round((pct / 100.0) * 8)))
            if fill_w > 0:
                draw.rectangle([(x + 2, 8), (x + 2 + fill_w, 11)], fill=bat_col)
            x -= 6

        # Bluetooth badge
        if ui.bt_connected_name:
            bt_txt = "BT"
            bw = int(draw.textlength(bt_txt, font=self.f_xs))
            x -= bw + 6
            draw.rounded_rectangle([(x, 4), (x + bw + 5, 15)], radius=2, fill=(24, 52, 92))
            draw.text((x + 3, 5), bt_txt, font=self.f_xs, fill=BLUE)
            x -= 5

        # Speed badge (when loaded or != 1.0x)
        if snap.loaded:
            sp_txt = f"{snap.speed:.2f}x".rstrip("0").rstrip(".") + "x"
            # Avoid double x
            sp_txt = f"{snap.speed:.2f}".rstrip("0").rstrip(".") + "x"
            sw = int(draw.textlength(sp_txt, font=self.f_xs))
            x -= sw + 6
            draw.rounded_rectangle([(x, 4), (x + sw + 5, 15)], radius=2, fill=SURFACE_ALT)
            draw.text((x + 3, 5), sp_txt, font=self.f_xs, fill=TEXT)
            x -= 5

        # Sleep timer badge
        if ui.sleep_timer_label:
            st_txt = f"Z:{ui.sleep_timer_label}"
            tw = int(draw.textlength(st_txt, font=self.f_xs))
            x -= tw + 4
            draw.text((x, 5), st_txt, font=self.f_xs, fill=ACCENT)

    def _draw_footer(self, draw: ImageDraw.ImageDraw, hints: list[tuple[str, str]]) -> None:
        y0 = SCREEN_H - FOOTER_BAR_H
        draw.rectangle([(0, y0), (SCREEN_W - 1, SCREEN_H - 1)], fill=FOOTER_BG)
        draw.line([(0, y0), (SCREEN_W - 1, y0)], fill=BORDER)
        if not hints:
            return
        slot_w = SCREEN_W // len(hints)
        for i, (key, label) in enumerate(hints):
            sx = i * slot_w + 4
            kw = int(draw.textlength(key, font=self.f_xs)) + 6
            draw.rounded_rectangle([(sx, y0 + 4), (sx + kw, y0 + 16)], radius=2, fill=SURFACE_ALT)
            draw.text((sx + 3, y0 + 5), key, font=self.f_xs, fill=ACCENT)
            lbl = self._truncate(draw, label, self.f_xs, max(12, slot_w - kw - 7))
            draw.text((sx + kw + 3, y0 + 5), lbl, font=self.f_xs, fill=TEXT_MUTED)

    def _draw_toast(self, draw: ImageDraw.ImageDraw, text: str) -> None:
        tw = int(draw.textlength(text, font=self.f_sm_b))
        box_w = min(SCREEN_W - 20, tw + 20)
        x0 = (SCREEN_W - box_w) // 2
        y0 = SCREEN_H - FOOTER_BAR_H - 28
        draw.rounded_rectangle([(x0, y0), (x0 + box_w, y0 + 22)], radius=4, fill=ACCENT, outline=BG)
        msg = self._truncate(draw, text, self.f_sm_b, box_w - 10)
        mw = int(draw.textlength(msg, font=self.f_sm_b))
        draw.text((x0 + (box_w - mw) // 2, y0 + 4), msg, font=self.f_sm_b, fill=TEXT_DARK)

    # --- Screens ---

    def _draw_library(self, draw: ImageDraw.ImageDraw, ui: UiState, snap: PlaybackSnapshot) -> None:
        y_top = STATUS_BAR_H + 3
        y_bot = SCREEN_H - FOOTER_BAR_H - 2

        if not ui.books:
            draw.text((14, 42), "No audiobooks found.", font=self.f_md_b, fill=TEXT)
            draw.text((14, 62), "Copy .m4b or .mp3 folders to:", font=self.f_sm, fill=TEXT_MUTED)
            draw.text((14, 78), "~/Audiobooks  (microSD)", font=self.f_mono, fill=ACCENT)
            draw.text((14, 94), "or insert a USB flash drive", font=self.f_sm, fill=TEXT_MUTED)
            draw.text((14, 110), "(USB Switch -> Host / Right)", font=self.f_xs, fill=BLUE)
            self._draw_footer(draw, [("5", "Scan"), ("6", "USB"), ("7", "BT"), ("8", "Set")])
            return

        row_h = 25
        visible = max(1, (y_bot - y_top) // row_h)
        total = len(ui.books)
        sel = max(0, min(total - 1, ui.library_idx))
        start = max(0, min(sel - visible // 2, max(0, total - visible)))

        for i in range(start, min(total, start + visible)):
            book = ui.books[i]
            ry = y_top + (i - start) * row_h
            is_sel = i == sel
            prog = ui.progress_map.get(book.book_id)
            is_playing = snap.loaded and snap.book is not None and snap.book.book_id == book.book_id

            if is_sel:
                draw.rounded_rectangle([(4, ry), (SCREEN_W - 8, ry + row_h - 2)], radius=3, fill=SURFACE_ALT, outline=ACCENT)
            else:
                draw.rounded_rectangle([(4, ry), (SCREEN_W - 8, ry + row_h - 2)], radius=3, fill=SURFACE)

            # Source pill [SD] or [USB]
            src_txt = "USB" if book.source == "usb" else "SD"
            src_col = BLUE if book.source == "usb" else TEXT_MUTED
            draw.text((9, ry + 6), src_txt, font=self.f_xs, fill=src_col)

            # Right-hand progress info
            right_str = ""
            right_col = TEXT_MUTED
            if is_playing:
                right_str = "PLAY" if not snap.paused else "PAUS"
                right_col = GREEN if not snap.paused else ACCENT
            elif prog and prog.finished:
                right_str = "DONE"
                right_col = GREEN
            elif prog and prog.has_progress():
                right_str = f"Ch{prog.chapter_index + 1} {prog.percent_complete()}%"
                right_col = ACCENT

            rw = int(draw.textlength(right_str, font=self.f_xs)) if right_str else 0
            if right_str:
                draw.text((SCREEN_W - 14 - rw, ry + 6), right_str, font=self.f_xs, fill=right_col)

            title_x = 34
            max_tw = (SCREEN_W - 18 - rw) - title_x
            title = self._truncate(draw, book.title, self.f_sm_b if is_sel else self.f_sm, max(40, max_tw))
            draw.text((title_x, ry + 5), title, font=self.f_sm_b if is_sel else self.f_sm, fill=TEXT)

        # Tiny scrollbar
        if total > visible:
            bar_h = y_bot - y_top
            thumb_h = max(12, int(bar_h * visible / total))
            thumb_y = y_top + int((bar_h - thumb_h) * start / max(1, total - visible))
            draw.rectangle([(SCREEN_W - 4, y_top), (SCREEN_W - 2, y_bot)], fill=SURFACE)
            draw.rectangle([(SCREEN_W - 4, thumb_y), (SCREEN_W - 2, thumb_y + thumb_h)], fill=ACCENT)

        if snap.loaded:
            hints = [("4", "Now"), ("5", "Scan"), ("6", "USB"), ("7", "BT"), ("8", "Set")]
        else:
            hints = [("OK", "Open"), ("5", "Scan"), ("6", "USB"), ("7", "BT"), ("8", "Set")]
        self._draw_footer(draw, hints)

    def _draw_start_modal(self, draw: ImageDraw.ImageDraw, ui: UiState) -> None:
        """Explicit Start Options screen:
        - Resume (at saved chapter & timestamp)
        - Play from beginning of chapter
        - Play from beginning of book
        - Choose chapter...
        """
        book = ui.selected_book
        if book is None:
            return
        prog = ui.progress_map.get(book.book_id)
        options = self.get_start_modal_options(book, prog)

        # Book header
        title = self._truncate(draw, book.title, self.f_md_b, SCREEN_W - 16)
        draw.text((8, STATUS_BAR_H + 3), title, font=self.f_md_b, fill=TEXT)
        sub = f"[{book.source_label}]"
        if prog and prog.has_progress():
            sub += f"  Saved: {prog.chapter_summary()} ({prog.speed:.2f}x)"
        elif prog and prog.finished:
            sub += "  Finished"
        else:
            sub += "  Not started yet"
        draw.text((8, STATUS_BAR_H + 19), self._truncate(draw, sub, self.f_xs, SCREEN_W - 16), font=self.f_xs, fill=TEXT_MUTED)

        y0 = STATUS_BAR_H + 33
        row_h = 23
        sel = max(0, min(len(options) - 1, ui.start_modal_idx))
        for idx, (_key, label, detail) in enumerate(options):
            ry = y0 + idx * row_h
            is_sel = idx == sel
            bg_col = ACCENT if is_sel else SURFACE
            fg_col = TEXT_DARK if is_sel else TEXT
            sub_col = (50, 35, 10) if is_sel else TEXT_MUTED
            draw.rounded_rectangle([(8, ry), (SCREEN_W - 8, ry + row_h - 3)], radius=4, fill=bg_col, outline=BORDER if not is_sel else ACCENT)
            draw.text((14, ry + 4), self._truncate(draw, label, self.f_sm_b, 195), font=self.f_sm_b, fill=fg_col)
            if detail:
                dw = int(draw.textlength(detail, font=self.f_xs))
                draw.text((SCREEN_W - 14 - dw, ry + 5), detail, font=self.f_xs, fill=sub_col)

        self._draw_footer(draw, [("F/X", "Select"), ("OK", "Start"), ("ESC", "Back")])

    @staticmethod
    def get_start_modal_options(book: Audiobook, prog: BookProgress | None) -> list[tuple[str, str, str]]:
        """Return list of (action_id, label, right_detail) for the Start Options screen."""
        opts: list[tuple[str, str, str]] = []
        if prog is not None and prog.has_progress():
            opts.append(("resume", "Resume", prog.chapter_summary()))
            opts.append(("chapter_start", "Play from start of chapter", f"Ch {prog.chapter_index + 1} · 00:00"))
            opts.append(("book_start", "Play from start of book", "Ch 1 · 00:00"))
        else:
            opts.append(("book_start", "Play from start of book", "Ch 1 · 00:00"))
            opts.append(("chapter_start", "Play from start of chapter", "Ch 1 · 00:00"))
        opts.append(("chapters", "Choose chapter...", ""))
        return opts

    def _draw_playing(self, draw: ImageDraw.ImageDraw, ui: UiState, snap: PlaybackSnapshot) -> None:
        if snap.book is None:
            draw.text((16, 65), "Nothing loaded.", font=self.f_md, fill=TEXT_MUTED)
            self._draw_footer(draw, [("ESC", "Library")])
            return

        # Book title
        title = self._truncate(draw, snap.book.title, self.f_md_b, SCREEN_W - 16)
        draw.text((8, STATUS_BAR_H + 6), title, font=self.f_md_b, fill=TEXT)

        # Chapter line + count
        ch_prefix = f"Ch {snap.chapter_index + 1}/{snap.total_chapters}"
        ch_title = snap.chapter_title or ch_prefix
        ch_line = ch_title if ch_prefix.lower() in ch_title.lower() else f"{ch_prefix} · {ch_title}"
        draw.text((8, STATUS_BAR_H + 25), self._truncate(draw, ch_line, self.f_sm, SCREEN_W - 16), font=self.f_sm, fill=ACCENT)

        # Playback status + Speed + Volume pill row
        y_pill = STATUS_BAR_H + 46
        if snap.error:
            draw.text((8, y_pill), self._truncate(draw, snap.error, self.f_xs, SCREEN_W - 16), font=self.f_xs, fill=RED)
        else:
            st_lbl = "PAUSED" if snap.paused else "PLAYING"
            st_col = ACCENT if snap.paused else GREEN
            draw.rounded_rectangle([(8, y_pill), (74, y_pill + 18)], radius=3, fill=SURFACE_ALT, outline=st_col)
            sw = int(draw.textlength(st_lbl, font=self.f_xs))
            draw.text((8 + (66 - sw) // 2, y_pill + 4), st_lbl, font=self.f_xs, fill=st_col)

            # Speed pill
            sp_lbl = f"Speed {snap.speed:.2f}x"
            draw.rounded_rectangle([(82, y_pill), (176, y_pill + 18)], radius=3, fill=SURFACE)
            draw.text((88, y_pill + 4), sp_lbl, font=self.f_xs, fill=TEXT)

            # Output / Volume pill
            vol_lbl = "MUTE" if snap.muted else f"Vol {snap.volume}%"
            out_lbl = f"BT · {vol_lbl}" if ui.bt_connected_name else vol_lbl
            draw.rounded_rectangle([(184, y_pill), (SCREEN_W - 8, y_pill + 18)], radius=3, fill=SURFACE)
            draw.text((190, y_pill + 4), self._truncate(draw, out_lbl, self.f_xs, SCREEN_W - 202), font=self.f_xs, fill=BLUE if ui.bt_connected_name else TEXT_MUTED)

        # Chapter progress bar
        bar_x0, bar_x1 = 8, SCREEN_W - 8
        bar_y = STATUS_BAR_H + 76
        bar_h = 8
        draw.rounded_rectangle([(bar_x0, bar_y), (bar_x1, bar_y + bar_h)], radius=4, fill=SURFACE_ALT)
        frac = 0.0
        if snap.chapter_duration > 0:
            frac = max(0.0, min(1.0, snap.chapter_pos / snap.chapter_duration))
        fill_w = int((bar_x1 - bar_x0) * frac)
        if fill_w > 2:
            draw.rounded_rectangle([(bar_x0, bar_y), (bar_x0 + fill_w, bar_y + bar_h)], radius=4, fill=ACCENT)

        # Time readouts (elapsed | remaining at current speed)
        y_time = bar_y + 13
        left_t = format_time(snap.chapter_pos)
        draw.text((8, y_time), left_t, font=self.f_mono, fill=TEXT)
        if snap.chapter_duration > 0:
            rem_real = format_time(snap.chapter_remaining_scaled)
            right_t = f"-{rem_real} ({format_time(snap.chapter_duration)})"
            rw = int(draw.textlength(right_t, font=self.f_mono))
            draw.text((SCREEN_W - 8 - rw, y_time), right_t, font=self.f_mono, fill=TEXT_MUTED)

        # Subtle hint line
        draw.text(
            (8, y_time + 16),
            "OK:Play/Pause  Z/C:-15/+30s  F/X:Speed  TAB:Lock",
            font=self.f_xs,
            fill=TEXT_MUTED,
        )

        self._draw_footer(
            draw,
            [("4", "-15s"), ("5", "+30s"), ("6", "Spd+"), ("7", "Ch"), ("8", "Menu")],
        )

    def _draw_chapters(self, draw: ImageDraw.ImageDraw, ui: UiState, snap: PlaybackSnapshot) -> None:
        book = ui.selected_book or snap.book
        if book is None:
            return
        chapters = book.ensure_chapters()
        y_top = STATUS_BAR_H + 3
        y_bot = SCREEN_H - FOOTER_BAR_H - 2
        row_h = 22
        visible = max(1, (y_bot - y_top) // row_h)
        total = len(chapters)
        sel = max(0, min(total - 1, ui.chapters_idx))
        start = max(0, min(sel - visible // 2, max(0, total - visible)))

        active_ch = snap.chapter_index if (snap.loaded and snap.book and snap.book.book_id == book.book_id) else -1

        for i in range(start, min(total, start + visible)):
            ch = chapters[i]
            ry = y_top + (i - start) * row_h
            is_sel = i == sel
            is_cur = i == active_ch
            draw.rounded_rectangle(
                [(4, ry), (SCREEN_W - 8, ry + row_h - 2)],
                radius=3,
                fill=SURFACE_ALT if is_sel else SURFACE,
                outline=ACCENT if is_sel else None,
            )
            marker = ">" if is_cur else f"{i + 1}."
            draw.text((9, ry + 5), marker, font=self.f_xs, fill=GREEN if is_cur else TEXT_MUTED)
            dur_str = format_time(ch.duration) if ch.duration > 0 else ""
            dw = int(draw.textlength(dur_str, font=self.f_xs)) if dur_str else 0
            if dur_str:
                draw.text((SCREEN_W - 14 - dw, ry + 5), dur_str, font=self.f_xs, fill=TEXT_MUTED)
            lbl = self._truncate(draw, ch.title, self.f_sm_b if is_sel else self.f_sm, SCREEN_W - 48 - dw)
            draw.text((30, ry + 4), lbl, font=self.f_sm_b if is_sel else self.f_sm, fill=TEXT)

        self._draw_footer(draw, [("F/X", "Move"), ("OK", "Play Ch"), ("ESC", "Back")])

    def _draw_menu(self, draw: ImageDraw.ImageDraw, ui: UiState, snap: PlaybackSnapshot) -> None:
        items = self.get_player_menu_items(ui, snap)
        self._draw_simple_list(draw, items, ui.menu_idx)
        self._draw_footer(draw, [("F/X", "Move"), ("OK", "Select"), ("ESC", "Back")])

    @staticmethod
    def get_player_menu_items(ui: UiState, snap: PlaybackSnapshot) -> list[tuple[str, str, str]]:
        return [
            ("restart_ch", "Play from beginning of chapter", f"Ch {snap.chapter_index + 1}"),
            ("restart_book", "Play from beginning of book", "Ch 1"),
            ("sleep_timer", "Sleep Timer", ui.sleep_timer_label or "Off"),
            ("screen_off", "Screen Off (Battery Save)", "Now"),
            ("bluetooth", "Bluetooth Headphones", ui.bt_connected_name or "Setup"),
            ("storage", "USB & SD Storage", f"{len(ui.usb_drives)} USB"),
            ("settings", "Power & Settings", ""),
            ("library", "Back to Library", ""),
        ]

    def _draw_bluetooth(self, draw: ImageDraw.ImageDraw, ui: UiState) -> None:
        items: list[tuple[str, str, str]] = []
        for dev in ui.bt_devices:
            tag = "CONN" if dev.connected else ("PAIR" if dev.paired else "NEW")
            items.append((f"dev:{dev.mac}", dev.name, tag))
        for sink in ui.audio_sinks:
            tag = "ACTIVE" if sink.is_default else "USE"
            items.append((f"sink:{sink.name}", f"Output: {sink.description}", tag))
        if not items:
            draw.text((12, 48), "No Bluetooth devices listed.", font=self.f_sm_b, fill=TEXT)
            draw.text((12, 66), "Put headphones in pairing mode,", font=self.f_sm, fill=TEXT_MUTED)
            draw.text((12, 82), "then press 5 to Scan.", font=self.f_sm, fill=ACCENT)
        else:
            self._draw_simple_list(draw, items, ui.bt_idx)
        self._draw_footer(draw, [("OK", "Conn/Use"), ("5", "Scan"), ("6", "Refresh"), ("ESC", "Back")])

    def _draw_storage(self, draw: ImageDraw.ImageDraw, ui: UiState) -> None:
        items: list[tuple[str, str, str]] = [
            ("rescan", "Rescan SD & USB Library", f"{len(ui.books)} books"),
            ("mount_usb", "Mount USB Flash Drive", "Host mode"),
        ]
        for idx, drv in enumerate(ui.usb_drives):
            items.append((f"eject:{idx}", f"Eject USB: {drv.label}", f"{drv.book_count} bks"))
        if not ui.usb_drives:
            items.append(("hint", "USB Switch must be Host (Right)", "Info"))
        self._draw_simple_list(draw, items, ui.storage_idx)
        self._draw_footer(draw, [("OK", "Action"), ("5", "Rescan"), ("ESC", "Back")])

    def _draw_settings(self, draw: ImageDraw.ImageDraw, ui: UiState, settings: AppSettings) -> None:
        to_str = f"{settings.screen_timeout_sec}s" if settings.screen_timeout_sec > 0 else "Never"
        items = [
            ("screen_timeout", "Auto Screen-Off (Battery)", to_str),
            ("pocket_lock", "Pocket Key-Lock on Sleep", "ON" if settings.pocket_lock_on_sleep else "OFF"),
            ("speed_step", "Speed Step Increment", f"{settings.speed_step:.2f}x"),
            ("smart_rewind", "Resume Smart Rewind (-3s)", "ON" if settings.smart_rewind else "OFF"),
            ("bt_autopause", "Auto-Pause on BT Drop", "ON" if settings.auto_pause_bt_disconnect else "OFF"),
            ("wifi_ps", "Wi-Fi Power Save", "ON" if settings.wifi_powersave else "OFF"),
            ("help", "Keyboard Controls Help", "fn+H"),
        ]
        self._draw_simple_list(draw, items, ui.settings_idx)
        self._draw_footer(draw, [("OK", "Toggle"), ("ESC", "Back")])

    def _draw_simple_list(
        self, draw: ImageDraw.ImageDraw, items: list[tuple[str, str, str]], selected_idx: int
    ) -> None:
        y_top = STATUS_BAR_H + 3
        y_bot = SCREEN_H - FOOTER_BAR_H - 2
        row_h = 22
        visible = max(1, (y_bot - y_top) // row_h)
        total = len(items)
        if total == 0:
            return
        sel = max(0, min(total - 1, selected_idx))
        start = max(0, min(sel - visible // 2, max(0, total - visible)))

        for i in range(start, min(total, start + visible)):
            _key, label, value = items[i]
            ry = y_top + (i - start) * row_h
            is_sel = i == sel
            draw.rounded_rectangle(
                [(4, ry), (SCREEN_W - 8, ry + row_h - 2)],
                radius=3,
                fill=SURFACE_ALT if is_sel else SURFACE,
                outline=ACCENT if is_sel else None,
            )
            vw = int(draw.textlength(value, font=self.f_xs)) if value else 0
            if value:
                vcol = GREEN if value in ("ON", "CONN", "ACTIVE") else ACCENT
                draw.text((SCREEN_W - 14 - vw, ry + 5), value, font=self.f_xs, fill=vcol)
            lbl = self._truncate(draw, label, self.f_sm_b if is_sel else self.f_sm, SCREEN_W - 26 - vw)
            draw.text((10, ry + 4), lbl, font=self.f_sm_b if is_sel else self.f_sm, fill=TEXT)

    def _draw_lock_screen(self, draw: ImageDraw.ImageDraw, ui: UiState, snap: PlaybackSnapshot) -> None:
        """Minimal low-pixel pocket-lock screen (mostly pure black)."""
        draw.rectangle([(0, 0), (SCREEN_W - 1, SCREEN_H - 1)], fill=(0, 0, 0))
        st = "PLAYING" if (snap.loaded and not snap.paused) else "PAUSED"
        draw.text((12, 22), f"POCKET LOCKED  [{st}]", font=self.f_sm_b, fill=ACCENT)
        if snap.book is not None:
            draw.text((12, 46), self._truncate(draw, snap.book.title, self.f_sm, SCREEN_W - 24), font=self.f_sm, fill=TEXT)
            ch_info = f"Ch {snap.chapter_index + 1} · {format_time(snap.chapter_pos)}  ({snap.speed:.2f}x)"
            draw.text((12, 64), ch_info, font=self.f_mono, fill=TEXT_MUTED)
        if ui.lock_tab_pressed:
            draw.rounded_rectangle([(12, 102), (SCREEN_W - 12, 132)], radius=4, fill=ACCENT)
            draw.text((24, 111), "Now press ENTER to unlock", font=self.f_sm_b, fill=TEXT_DARK)
        else:
            draw.rounded_rectangle([(12, 102), (SCREEN_W - 12, 132)], radius=4, outline=BORDER)
            draw.text((24, 111), "Press TAB then ENTER to unlock", font=self.f_sm, fill=TEXT_MUTED)
        draw.text((12, 144), "Headphone media keys remain active", font=self.f_xs, fill=TEXT_MUTED)

    def _draw_help(self, draw: ImageDraw.ImageDraw) -> None:
        lines = [
            "F/X/Z/C or Arrows : Navigate / Skip / Speed",
            "ENTER / SPACE     : Select / Play-Pause",
            "4 / 5             : Rewind 15s / Fwd 30s",
            "6 / 7 / 8         : Speed / Chapters / Menu",
            "fn+Q / fn+W / fn+E: Play / Prev / Next Ch",
            "fn+A / fn+S / fn+D: Mute / Vol- / Vol+",
            "TAB               : Pocket Lock (TAB+ENTER)",
            "Short ESC / Hold  : Back / Exit to HOME",
        ]
        y = STATUS_BAR_H + 6
        for line in lines:
            draw.text((8, y), line, font=self.f_xs, fill=TEXT)
            y += 15
        self._draw_footer(draw, [("ESC", "Close Help")])
