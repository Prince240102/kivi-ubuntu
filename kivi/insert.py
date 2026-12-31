"""Pasting through a virtual keyboard, and the evdev/uinput plumbing the hotkey shares."""

import ctypes
import fcntl
import os
import re
import struct
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from gi.repository import Gio, GLib

EVENT = struct.Struct("@llHHi")  # struct input_event: seconds, microseconds, type, code, value
EV_SYN, EV_KEY = 0, 1

KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_V = 29, 42, 47
MODIFIERS = frozenset((29, 97, 42, 54, 56, 100, 125, 126))
# No XKB layout gives this key a meaning, so the desktop and applications ignore it.
KEY_UNKNOWN = 240

DEVICE_NAME = "Kivi virtual keyboard"
SETTLE = 0.5            # from creating the device until the compositor surely listens to it
RELEASE_TIMEOUT = 1.0
FOCUS_TIMEOUT = 0.05

_UI_DEV_CREATE = 0x5501
_UI_DEV_SETUP = 0x405C5503
_UI_SET_EVBIT = 0x40045564
_UI_SET_KEYBIT = 0x40045565
_KEY_BYTES = 96         # KEY_MAX / 8
_EVIOCGKEY = 2 << 30 | _KEY_BYTES << 16 | ord("E") << 8 | 0x18


# Physical keyboards

def _is_keyboard(entry):
    # From sysfs, because opening and closing every input device takes about 100 ms.
    device = Path("/sys/class/input", entry, "device")
    try:
        name = (device / "name").read_text().strip()
        keys = int((device / "capabilities/key").read_text().split()[-1], 16)
    except OSError:  # unplugged
        return False
    # The same test as udev: Escape, the digits, and the top letter row are all present.
    return name != DEVICE_NAME and keys & 0xFFFFFFFE == 0xFFFFFFFE


def open_keyboards(known=()):
    """Open every keyboard whose path is not in `known`; returns {path: descriptor}."""
    found, denied = {}, False
    for entry in os.listdir("/dev/input"):
        path = f"/dev/input/{entry}"
        if not entry.startswith("event") or path in known or not _is_keyboard(entry):
            continue
        try:
            found[path] = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        except PermissionError:
            denied = True
        except OSError:  # unplugged
            pass
    if denied and not found and not known:
        raise PermissionError(
            "Kivi isn’t allowed to read the keyboard, so the hotkey can’t work. "
            "Log out and back in; if that doesn’t help, reinstall Kivi.")
    return found


def pressed(fd):
    """The keys that are down on a device right now, according to the kernel."""
    bits = int.from_bytes(fcntl.ioctl(fd, _EVIOCGKEY, bytes(_KEY_BYTES)), "little")
    return {code for code in range(_KEY_BYTES * 8) if bits >> code & 1}


def _wait_for_modifiers():
    keyboards = open_keyboards()
    try:
        deadline = time.monotonic() + RELEASE_TIMEOUT
        while any(_modifiers_down(fd) for fd in keyboards.values()):
            if time.monotonic() > deadline:
                raise TimeoutError("A modifier key is still held down")
            time.sleep(0.01)
    finally:
        for fd in keyboards.values():
            os.close(fd)


def _modifiers_down(fd):
    try:
        return bool(pressed(fd) & MODIFIERS)
    except OSError:  # unplugged
        return False


# The virtual keyboard

class VirtualKeyboard:
    def __init__(self, name=DEVICE_NAME):
        try:
            self.fd = os.open("/dev/uinput", os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
        except PermissionError:
            raise PermissionError(
                "Kivi isn’t allowed to type into other apps. "
                "Log out and back in; if that doesn’t help, reinstall Kivi.") from None
        try:
            fcntl.ioctl(self.fd, _UI_SET_EVBIT, EV_KEY)
            # The main block of a keyboard, which udev needs to see to classify it as one.
            for code in (*range(1, 89), 97, 100, 125, 126, KEY_UNKNOWN):
                fcntl.ioctl(self.fd, _UI_SET_KEYBIT, code)
            setup = struct.pack("@4H80sI", 0x06, 0, 0, 1, name.encode(), 0)  # BUS_VIRTUAL
            fcntl.ioctl(self.fd, _UI_DEV_SETUP, setup)
            fcntl.ioctl(self.fd, _UI_DEV_CREATE)
        except OSError:
            os.close(self.fd)
            raise
        self.ready_at = time.monotonic() + SETTLE

    def press(self, *codes):
        """Press the keys in order and release them in reverse."""
        time.sleep(max(0, self.ready_at - time.monotonic()))
        try:
            for code in codes:
                self._write(code, 1)
        finally:
            for code in reversed(codes):
                self._write(code, 0)

    def _write(self, code, value):
        os.write(self.fd, EVENT.pack(0, 0, EV_KEY, code, value) + EVENT.pack(0, 0, EV_SYN, 0, 0))
        time.sleep(0.005)  # some toolkits miss a modifier that changes in the same instant as the key

    def close(self):
        os.close(self.fd)


_keyboard = None
_lock = threading.Lock()


def _virtual_keyboard():
    global _keyboard
    if _keyboard is None:
        _keyboard = VirtualKeyboard()
    return _keyboard


def prepare():
    """Create the virtual keyboard ahead of its first use. Raises OSError without uinput."""
    with _lock:
        _virtual_keyboard()


def tap_harmless_key():
    with _lock:
        _virtual_keyboard().press(KEY_UNKNOWN)


def paste(shift=False):
    """Send Ctrl+V, or Ctrl+Shift+V. Raises OSError if that is not possible."""
    prepare()
    ctrl, shift_key, v = _paste_keys()
    _wait_for_modifiers()
    with _lock:
        _keyboard.press(ctrl, *([shift_key] if shift else []), v)


# Keyboard layout

class _RuleNames(ctypes.Structure):
    _fields_ = [(name, ctypes.c_char_p) for name in ("rules", "model", "layout", "variant", "options")]


def _input_settings():
    return Gio.Settings.new("org.gnome.desktop.input-sources")


def escape_keys():
    """Escape, and Caps Lock if GNOME is set up to make it another Escape."""
    options = {"caps:escape", "caps:escape_shifted_capslock", "caps:swapescape"}
    return {1, 58} if options.intersection(_input_settings().get_strv("xkb-options")) else {1}


def _current_layout():
    settings = _input_settings()
    # GNOME keeps the most recently used source, which is the active one, at the front of mru-sources.
    sources = settings.get_value("mru-sources").unpack() or settings.get_value("sources").unpack()
    kind, name = sources[0] if sources else ("xkb", "us")
    if kind != "xkb":
        name = "us"  # an IBus engine; those for non-Latin scripts sit on top of a US layout
    layout, _, variant = name.partition("+")
    return layout, variant, ",".join(settings.get_strv("xkb-options"))


def _paste_keys():
    return keys_for(("Control_L", KEY_LEFTCTRL), ("Shift_L", KEY_LEFTSHIFT), ("v", KEY_V),
                    layout=_current_layout())


def keys_for(*wanted, layout):
    """Key codes that produce the given (keysym, fallback) pairs in an XKB (layout, variant, options)."""
    fallbacks = [fallback for _, fallback in wanted]
    try:
        xkb = ctypes.CDLL("libxkbcommon.so.0")
    except OSError:
        return fallbacks
    pointer = ctypes.c_void_p
    xkb.xkb_context_new.restype = pointer
    xkb.xkb_keymap_new_from_names.restype = pointer
    xkb.xkb_keymap_new_from_names.argtypes = pointer, ctypes.POINTER(_RuleNames), ctypes.c_int
    xkb.xkb_keymap_key_get_syms_by_level.argtypes = (
        pointer, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.POINTER(ctypes.c_uint32)))
    xkb.xkb_keymap_unref.argtypes = xkb.xkb_context_unref.argtypes = (pointer,)

    context = xkb.xkb_context_new(0)
    names = _RuleNames(b"evdev", b"pc105", *(part.encode() for part in layout))
    keymap = xkb.xkb_keymap_new_from_names(context, names, 0)
    codes = {}
    if keymap:
        syms = ctypes.POINTER(ctypes.c_uint32)()
        for code in (*range(1, 89), 97, 100, 125, 126):  # the keys the virtual keyboard has
            if xkb.xkb_keymap_key_get_syms_by_level(keymap, code + 8, 0, 0, syms) == 1:
                codes.setdefault(syms[0], code)
        xkb.xkb_keymap_unref(keymap)
    xkb.xkb_context_unref(context)
    return [codes.get(xkb.xkb_keysym_from_name(name.encode(), 0), fallback) for name, fallback in wanted]


# The focused application

@dataclass
class FocusedApp:
    name: str
    is_terminal: bool


_TERMINALS = re.compile(
    r"gnome-terminal|ptyxis|\bkgx\b|gnome\.console|kitty|alacritty|wezterm|ghostty|terminator|tilix|xterm"
    r"|konsole|xfce4-terminal", re.IGNORECASE)
_ACCESSIBLE = "org.a11y.atspi.Accessible"
_STATE_ACTIVE = 1 << 1

_a11y_bus = None


def focused_app():
    """The application that has the keyboard focus, or None if it does not say so in time."""
    deadline = time.monotonic() + FOCUS_TIMEOUT
    # On Wayland the X11 answer covers XWayland windows only, and is empty when another window is active.
    name = _x11_app(deadline) or _a11y_app(deadline)
    return FocusedApp(name, bool(_TERMINALS.search(name))) if name else None


def _x11_app(deadline):
    if "DISPLAY" not in os.environ:
        return None
    window = re.search(r"0x[0-9a-f]+", _xprop(deadline, "-root", "_NET_ACTIVE_WINDOW"))
    if not window or int(window[0], 16) == 0:
        return None
    names = re.findall(r'"([^"]*)"', _xprop(deadline, "-id", window[0], "WM_CLASS"))
    return names[-1] if names else None


def _xprop(deadline, *arguments):
    try:
        return subprocess.run(["xprop", *arguments], capture_output=True, text=True,
                              timeout=max(0, deadline - time.monotonic())).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _a11y_app(deadline):
    try:
        bus = _connect_a11y(deadline)
    except GLib.Error:
        return None
    pending = 0
    names = []

    def ask(target, then, method="GetChildren", interface=_ACCESSIBLE, arguments=None):
        nonlocal pending
        pending += 1
        bus.call(*target, interface, method, arguments, None, Gio.DBusCallFlags.NO_AUTO_START,
                 _milliseconds_left(deadline), None, answered, then)

    def answered(_bus, result, then):
        nonlocal pending
        pending -= 1
        try:
            then(bus.call_finish(result).unpack()[0])
        except GLib.Error:
            pass  # the application hung or quit

    def check(application, window):
        def state(states):
            if states[0] & _STATE_ACTIVE:
                ask(application, names.append, "Get", "org.freedesktop.DBus.Properties",
                    GLib.Variant("(ss)", (_ACCESSIBLE, "Name")))
        ask(window, state, "GetState")

    def search(applications):
        for application in applications:
            ask(application, lambda windows, application=application: [check(application, w) for w in windows])

    # Each application is followed on its own, so that one that hangs does not hold up the others.
    context = GLib.MainContext()
    context.push_thread_default()
    try:
        ask(("org.a11y.atspi.Registry", "/org/a11y/atspi/accessible/root"), search)
        while pending and not names:
            context.iteration(True)
    finally:
        context.pop_thread_default()
    return names[0] if names else None


def _milliseconds_left(deadline):
    return max(1, int((deadline - time.monotonic()) * 1000))


def _connect_a11y(deadline):
    global _a11y_bus
    if _a11y_bus is None or _a11y_bus.is_closed():
        address = Gio.bus_get_sync(Gio.BusType.SESSION).call_sync(
            "org.a11y.Bus", "/org/a11y/bus", "org.a11y.Bus", "GetAddress", None, None,
            Gio.DBusCallFlags.NO_AUTO_START, _milliseconds_left(deadline), None).unpack()[0]
        _a11y_bus = Gio.DBusConnection.new_for_address_sync(
            address, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
            None, None)
        _a11y_bus.set_exit_on_close(False)
    return _a11y_bus
