"""Hold-to-talk hotkey, read passively from the keyboards' evdev devices."""

import ctypes
import os
import re
import selectors
import threading

from . import insert
from .insert import EV_KEY, EV_SYN, EVENT

SYN_DROPPED = 3
RESYNC = 0.25           # seconds between checks for lost key-ups while a key is down

_IN_CREATE, _IN_ATTRIB = 0x100, 0x4

_SIDES = {"ctrl": (29, 97), "alt": (56, 100), "shift": (42, 54), "super": (125, 126)}
_SUPER = frozenset(_SIDES["super"])

_CODES = {f"{side} {name}": code
          for name, codes in _SIDES.items() for side, code in zip(("left", "right"), codes)}
for _first, _names in {
    1: "escape", 2: "1 2 3 4 5 6 7 8 9 0 - = backspace tab",
    16: "q w e r t y u i o p [ ] enter", 30: "a s d f g h j k l ; ' `", 43: "\\ z x c v b n m , . /",
    57: "space capslock f1 f2 f3 f4 f5 f6 f7 f8 f9 f10 numlock scrolllock", 87: "f11 f12",
    99: "printscreen", 102: "home up pageup left right end down pagedown insert delete",
    119: "pause", 127: "menu", 183: "f13 f14 f15 f16 f17 f18 f19 f20 f21 f22 f23 f24",
}.items():
    _CODES.update({name: code for code, name in enumerate(_names.split(), _first)})
_NAMES = {code: name for name, code in _CODES.items()}

# Keys that type or edit text, which make no sense as a chord without ctrl, alt or super.
_TYPING = frozenset((*range(2, 58), *range(71, 84), 96, 98, *range(102, 112))) - insert.MODIFIERS


def parse_chord(text):
    """ "ctrl+f9" -> one set of alternative key codes for each part. """
    parts = []
    for name in text.lower().split("+"):
        name = name.strip()
        if name in _SIDES:
            parts.append(frozenset(_SIDES[name]))
        elif name in _CODES:
            parts.append(frozenset((_CODES[name],)))
        elif match := re.fullmatch(r"key (\d+)", name):
            parts.append(frozenset((int(match[1]),)))
        else:
            raise ValueError(f"Unknown key: {name}")
    return parts


def format_chord(codes):
    names = [name for name, sides in _SIDES.items() if codes.intersection(sides)]
    if len(codes) == 1 and names:
        return _NAMES[min(codes)]  # a lone modifier keeps its side: "right alt"
    return "+".join(names + [_NAMES.get(code, f"key {code}") for code in sorted(codes - insert.MODIFIERS)])


class Hotkey:
    """Calls back on its own thread. Every on_down is followed by exactly one on_up."""

    def __init__(self, chord, on_down, on_up, on_escape):
        self.listening = False      # set during hands-free dictation, so that Escape is reported then too
        self._on_down, self._on_up, self._on_escape = on_down, on_up, on_escape
        self._chord_name, self._chord = chord, parse_chord(chord)
        self._escape = insert.escape_keys()
        self._active = False
        self._on_chord = None
        self._captured = set()
        self._devices = {}          # path -> descriptor
        self._down = {}             # descriptor -> keys that are down
        self._lock = threading.RLock()
        self._thread = None

    def start(self):
        self._devices = insert.open_keyboards()
        self._down = {fd: set() for fd in self._devices.values()}
        try:
            insert.prepare()
        except OSError:
            pass  # the hotkey works without it; paste() reports the problem
        self._inotify = _watch_input_devices()
        self._wake_read, self._wake_write = os.pipe()
        self._selector = selectors.DefaultSelector()
        for fd in (self._inotify, self._wake_read, *self._down):
            self._selector.register(fd, selectors.EVENT_READ)
        self._thread = threading.Thread(target=self._run, name="hotkey", daemon=True)
        self._thread.start()

    def stop(self):
        if self._thread is None:
            return
        os.write(self._wake_write, b"x")
        self._thread.join()
        self._thread = None
        self._selector.close()
        for fd in (self._inotify, self._wake_read, self._wake_write, *self._down):
            os.close(fd)
        self._devices, self._down = {}, {}

    def set_chord(self, chord):
        parsed = parse_chord(chord)
        with self._lock:
            self._end(cancelled=True)
            self._chord_name, self._chord = chord, parsed

    def capture(self, on_chord):
        """Report the next chord once, when its first key is released. Escape reports the current chord."""
        with self._lock:
            self._end(cancelled=True)
            self._captured = set()
            self._on_chord = on_chord

    def cancel_capture(self):
        """Forget a pending capture, so that the normal chord works again."""
        with self._lock:
            self._on_chord = None

    # Reading devices

    def _run(self):
        while True:
            ready = self._selector.select(RESYNC if any(self._down.values()) else None)
            with self._lock:
                for key, _ in ready:
                    if key.fd == self._wake_read:
                        self._end(cancelled=True)
                        return
                    if key.fd == self._inotify:
                        os.read(self._inotify, 4096)
                        self._add_devices()
                    else:
                        self._read(key.fd)
                if not ready:
                    for fd in list(self._down):
                        self._resync(fd)

    def _add_devices(self):
        try:
            added = insert.open_keyboards(self._devices)
        except PermissionError:  # udev has yet to open it up; IN_ATTRIB follows
            return
        for path, fd in added.items():
            self._devices[path] = fd
            self._down[fd] = set()
            self._selector.register(fd, selectors.EVENT_READ)

    def _remove_device(self, fd):
        self._selector.unregister(fd)
        for code in list(self._down[fd]):
            self._key(fd, code, 0)
        del self._down[fd]
        self._devices = {path: other for path, other in self._devices.items() if other != fd}
        os.close(fd)
        self._add_devices()  # its path may have been taken over already

    def _read(self, fd):
        try:
            data = os.read(fd, EVENT.size * 64)
        except OSError:
            data = b""
        if not data:
            self._remove_device(fd)
            return
        for _, _, kind, code, value in EVENT.iter_unpack(data):
            if kind == EV_KEY:
                self._key(fd, code, value)
            elif kind == EV_SYN and code == SYN_DROPPED:
                self._resync(fd)

    def _resync(self, fd):
        """Release keys whose key-up was lost. Missed presses are not made up for."""
        try:
            pressed = insert.pressed(fd)
        except OSError:
            self._remove_device(fd)
            return
        for code in self._down[fd] - pressed:
            self._key(fd, code, 0)

    # Chords

    def _key(self, fd, code, value):
        if code >= 0x100 and code < 0x160:
            return  # mouse and joystick buttons of combined devices
        down = self._down[fd]
        if value == 1 and code not in down:
            down.add(code)
            self._pressed(code, set().union(*self._down.values()))
        elif value == 0 and code in down:
            down.discard(code)
            self._released(set().union(*self._down.values()))

    def _pressed(self, code, held):
        if self._on_chord:
            self._captured.add(code)
            if held <= _SUPER:
                _keep_overview_closed()
            return
        if code in self._escape and (self._active or self.listening):
            self._on_escape()
        if self._active:
            if not self._in_chord(code):
                self._end(cancelled=True)
        elif self._in_chord(code) and self._complete(held) and all(map(self._in_chord, held)):
            self._active = True
            self._on_down()
            if held <= _SUPER:
                _keep_overview_closed()

    def _released(self, held):
        if self._on_chord:
            self._finish_capture()
        elif self._active and not self._complete(held):
            self._end(cancelled=False)

    def _in_chord(self, code):
        return any(code in part for part in self._chord)

    def _complete(self, held):
        return all(part & held for part in self._chord)

    def _end(self, cancelled):
        if self._active:
            self._active = False
            self._on_up(cancelled)

    def _finish_capture(self):
        codes, self._captured = self._captured, set()
        if len(codes) == 1 and codes <= self._escape:
            chord = self._chord_name
        elif not codes or (codes & _TYPING and not codes & insert.MODIFIERS - set(_SIDES["shift"])):
            return  # keep waiting: this chord would fire during normal typing
        else:
            chord = format_chord(codes)
        on_chord, self._on_chord = self._on_chord, None
        on_chord(chord)


def _keep_overview_closed():
    """Keep GNOME from opening the overview when Super is released.

    Mutter opens it when Super goes down with no other modifier held and comes up with no other key event
    in between. So Ctrl then Super is safe (a modifier is held), and so is Super then Ctrl (Ctrl is another
    key event); only a chord of Super alone needs this.
    """
    try:
        insert.tap_harmless_key()
    except OSError:
        pass


def _watch_input_devices():
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
    # udev sets the permissions after creating the node, hence IN_ATTRIB.
    if fd < 0 or libc.inotify_add_watch(fd, b"/dev/input", _IN_CREATE | _IN_ATTRIB) < 0:
        raise OSError(ctypes.get_errno(), "Cannot watch /dev/input")
    return fd
