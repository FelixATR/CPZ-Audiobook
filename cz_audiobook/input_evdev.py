"""Event-driven input backends for CardputerZero (evdev) and Desktop Simulator (SDL2).

Maps CardputerZero keyboard + Bluetooth AVRCP headphone buttons into semantic Actions:
- Navigation: UP / DOWN / LEFT / RIGHT (arrow keys + F/X/Z/C)
- Confirm / Back / Exit: OK (Enter), BACK (short Esc), QUIT (long-press Esc)
- Lock / Menu: TAB
- Action Bar: ACT_4 .. ACT_8 (number keys 4..8)
- Media: PLAY_PAUSE (fn+Q / space / BT PlayPause), PREV_CH (fn+W / BT Prev), NEXT_CH (fn+E / BT Next)
- Volume / Brightness: VOL_DOWN, VOL_UP, MUTE, BRIGHT_DOWN, BRIGHT_UP
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from enum import Enum, auto
from typing import Protocol

from .config import ESC_LONG_PRESS_SEC


class Action(Enum):
    UP = auto()
    DOWN = auto()
    LEFT = auto()
    RIGHT = auto()
    OK = auto()
    BACK = auto()
    QUIT = auto()
    TAB = auto()
    ACT_4 = auto()
    ACT_5 = auto()
    ACT_6 = auto()
    ACT_7 = auto()
    ACT_8 = auto()
    PLAY_PAUSE = auto()
    PREV_CH = auto()
    NEXT_CH = auto()
    VOL_UP = auto()
    VOL_DOWN = auto()
    MUTE = auto()
    BRIGHT_UP = auto()
    BRIGHT_DOWN = auto()
    HELP = auto()
    SPEED_UP = auto()
    SPEED_DOWN = auto()


@dataclass
class InputEvent:
    action: Action
    from_bt_media: bool = False  # True for AVRCP headphone media buttons (bypass pocket lock!)


class InputBackend(Protocol):
    def filenos(self) -> list[int]: ...
    def poll(self) -> list[InputEvent]: ...
    def close(self) -> None: ...


class EvdevInput:
    """Linux evdev input reader for CardputerZero TCA8418 keyboard & Bluetooth AVRCP."""

    def __init__(self) -> None:
        from evdev import InputDevice, ecodes, list_devices  # type: ignore

        self._ecodes = ecodes
        self._devices: list[InputDevice] = []
        self._esc_down_at: float | None = None
        self._esc_long_fired: bool = False
        self._open_devices(InputDevice, ecodes, list_devices)

    def _open_devices(self, InputDevice, ecodes, list_devices) -> None:
        for path in list_devices():
            try:
                dev = InputDevice(path)
                caps = dev.capabilities()
                if ecodes.EV_KEY in caps:
                    keys = set(caps[ecodes.EV_KEY])
                    # Accept keyboards and Bluetooth AVRCP media key devices
                    if (
                        ecodes.KEY_ENTER in keys
                        or ecodes.KEY_ESC in keys
                        or ecodes.KEY_PLAYPAUSE in keys
                        or ecodes.KEY_NEXTSONG in keys
                    ):
                        self._devices.append(dev)
                    else:
                        dev.close()
                else:
                    dev.close()
            except OSError:
                continue

    def filenos(self) -> list[int]:
        fds: list[int] = []
        for dev in self._devices:
            try:
                fds.append(dev.fd)
            except OSError:
                pass
        return fds

    def poll(self) -> list[InputEvent]:
        ec = self._ecodes
        events: list[InputEvent] = []

        # Check if ESC has been held past long-press threshold
        if self._esc_down_at is not None and not self._esc_long_fired:
            if time.monotonic() - self._esc_down_at >= ESC_LONG_PRESS_SEC:
                self._esc_long_fired = True
                events.append(InputEvent(Action.QUIT))

        for dev in list(self._devices):
            try:
                while True:
                    ev = dev.read_one()
                    if ev is None:
                        break
                    if ev.type != ec.EV_KEY:
                        continue
                    mapped = self._map_evdev_key(ev.code, ev.value)
                    if mapped is not None:
                        events.append(mapped)
            except BlockingIOError:
                continue
            except OSError:
                # Device disconnected (e.g. Bluetooth headphones turned off)
                try:
                    dev.close()
                except OSError:
                    pass
                self._devices.remove(dev)
        return events

    def _map_evdev_key(self, code: int, value: int) -> InputEvent | None:
        ec = self._ecodes
        # Handle ESC short-press (BACK) vs long-press (QUIT to APPLaunch)
        if code == ec.KEY_ESC:
            if value == 1:  # key down
                self._esc_down_at = time.monotonic()
                self._esc_long_fired = False
            elif value == 0:  # key up
                was_long = self._esc_long_fired
                self._esc_down_at = None
                self._esc_long_fired = False
                if not was_long:
                    return InputEvent(Action.BACK)
            elif value == 2 and self._esc_down_at is not None and not self._esc_long_fired:
                if time.monotonic() - self._esc_down_at >= ESC_LONG_PRESS_SEC:
                    self._esc_long_fired = True
                    return InputEvent(Action.QUIT)
            return None

        # Only trigger on key press (1) or key repeat (2) for navigation/volume
        if value not in (1, 2):
            return None

        # Bluetooth AVRCP / hardware media keys (bypass pocket lock)
        bt_map = {
            ec.KEY_PLAYPAUSE: Action.PLAY_PAUSE,
            ec.KEY_PLAYCD: Action.PLAY_PAUSE,
            ec.KEY_PAUSECD: Action.PLAY_PAUSE,
            ec.KEY_PLAY: Action.PLAY_PAUSE,
            ec.KEY_PAUSE: Action.PLAY_PAUSE,
            ec.KEY_NEXTSONG: Action.NEXT_CH,
            ec.KEY_PREVIOUSSONG: Action.PREV_CH,
            ec.KEY_VOLUMEUP: Action.VOL_UP,
            ec.KEY_VOLUMEDOWN: Action.VOL_DOWN,
            ec.KEY_MUTE: Action.MUTE,
        }
        if code in bt_map:
            if value == 2 and code not in (ec.KEY_VOLUMEUP, ec.KEY_VOLUMEDOWN):
                return None
            return InputEvent(bt_map[code], from_bt_media=True)

        # Navigation & repeat-friendly keys
        nav_map = {
            ec.KEY_UP: Action.UP,
            ec.KEY_F: Action.UP,
            ec.KEY_DOWN: Action.DOWN,
            ec.KEY_X: Action.DOWN,
            ec.KEY_LEFT: Action.LEFT,
            ec.KEY_Z: Action.LEFT,
            ec.KEY_RIGHT: Action.RIGHT,
            ec.KEY_C: Action.RIGHT,
            ec.KEY_BRIGHTNESSUP: Action.BRIGHT_UP,
            ec.KEY_BRIGHTNESSDOWN: Action.BRIGHT_DOWN,
        }
        if code in nav_map:
            return InputEvent(nav_map[code])

        # Non-repeat single-press keys
        if value != 1:
            return None

        single_map = {
            ec.KEY_ENTER: Action.OK,
            ec.KEY_KPENTER: Action.OK,
            ec.KEY_SPACE: Action.PLAY_PAUSE,
            ec.KEY_TAB: Action.TAB,
            ec.KEY_4: Action.ACT_4,
            ec.KEY_5: Action.ACT_5,
            ec.KEY_6: Action.ACT_6,
            ec.KEY_7: Action.ACT_7,
            ec.KEY_8: Action.ACT_8,
            ec.KEY_Q: Action.PLAY_PAUSE,
            ec.KEY_W: Action.PREV_CH,
            ec.KEY_E: Action.NEXT_CH,
            ec.KEY_A: Action.MUTE,
            ec.KEY_S: Action.VOL_DOWN,
            ec.KEY_D: Action.VOL_UP,
            ec.KEY_U: Action.BRIGHT_DOWN,
            ec.KEY_I: Action.BRIGHT_UP,
            ec.KEY_H: Action.HELP,
            ec.KEY_MINUS: Action.SPEED_DOWN,
            ec.KEY_EQUAL: Action.SPEED_UP,
        }
        act = single_map.get(code)
        return InputEvent(act) if act is not None else None

    def close(self) -> None:
        for dev in self._devices:
            try:
                dev.close()
            except OSError:
                pass
        self._devices.clear()


class SdlInput:
    """Pygame/SDL2 keyboard input for desktop simulation."""

    def __init__(self) -> None:
        import pygame  # type: ignore

        self._pg = pygame
        self._esc_down_at: float | None = None
        self._esc_long_fired: bool = False

    def filenos(self) -> list[int]:
        return []

    def poll(self) -> list[InputEvent]:
        pg = self._pg
        events: list[InputEvent] = []

        if self._esc_down_at is not None and not self._esc_long_fired:
            if time.monotonic() - self._esc_down_at >= ESC_LONG_PRESS_SEC:
                self._esc_long_fired = True
                events.append(InputEvent(Action.QUIT))

        key_map = {
            pg.K_UP: Action.UP,
            pg.K_f: Action.UP,
            pg.K_DOWN: Action.DOWN,
            pg.K_x: Action.DOWN,
            pg.K_LEFT: Action.LEFT,
            pg.K_z: Action.LEFT,
            pg.K_RIGHT: Action.RIGHT,
            pg.K_c: Action.RIGHT,
            pg.K_RETURN: Action.OK,
            pg.K_KP_ENTER: Action.OK,
            pg.K_SPACE: Action.PLAY_PAUSE,
            pg.K_TAB: Action.TAB,
            pg.K_4: Action.ACT_4,
            pg.K_5: Action.ACT_5,
            pg.K_6: Action.ACT_6,
            pg.K_7: Action.ACT_7,
            pg.K_8: Action.ACT_8,
            pg.K_q: Action.PLAY_PAUSE,
            pg.K_w: Action.PREV_CH,
            pg.K_e: Action.NEXT_CH,
            pg.K_a: Action.MUTE,
            pg.K_s: Action.VOL_DOWN,
            pg.K_d: Action.VOL_UP,
            pg.K_h: Action.HELP,
            pg.K_MINUS: Action.SPEED_DOWN,
            pg.K_EQUALS: Action.SPEED_UP,
        }

        for ev in pg.event.get():
            if ev.type == pg.QUIT:
                events.append(InputEvent(Action.QUIT))
            elif ev.type == pg.KEYDOWN:
                if ev.key == pg.K_ESCAPE:
                    self._esc_down_at = time.monotonic()
                    self._esc_long_fired = False
                elif ev.key in key_map:
                    events.append(InputEvent(key_map[ev.key]))
            elif ev.type == pg.KEYUP and ev.key == pg.K_ESCAPE:
                was_long = self._esc_long_fired
                self._esc_down_at = None
                self._esc_long_fired = False
                if not was_long:
                    events.append(InputEvent(Action.BACK))
        return events

    def close(self) -> None:
        pass


class DummyInput:
    """Injectable input backend for automated tests."""

    def __init__(self) -> None:
        self.queue: list[InputEvent] = []

    def push(self, action: Action, from_bt_media: bool = False) -> None:
        self.queue.append(InputEvent(action, from_bt_media=from_bt_media))

    def filenos(self) -> list[int]:
        return []

    def poll(self) -> list[InputEvent]:
        out = list(self.queue)
        self.queue.clear()
        return out

    def close(self) -> None:
        pass
