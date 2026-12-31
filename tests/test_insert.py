"""Insertion tests. The virtual keyboard is always grabbed first, so no key reaches the desktop."""

import ctypes
import fcntl
import os
import subprocess
import threading
import time
import unittest
from unittest import mock

from kivi import insert
from kivi.insert import EV_KEY, EVENT, KEY_UNKNOWN, FocusedApp, VirtualKeyboard, keys_for

CTRL, SHIFT, V, SUPER = 29, 42, 47, 125
EVIOCGRAB = 0x40044590
WANTED = ("Control_L", CTRL), ("Shift_L", SHIFT), ("v", V)


def chord(*codes):
    return [(code, 1) for code in codes] + [(code, 0) for code in reversed(codes)]


@unittest.skipUnless(os.access("/dev/uinput", os.W_OK), "needs /dev/uinput")
class PasteTest(unittest.TestCase):
    def setUp(self):
        name = f"kivi insert test {os.getpid()}"
        self.keyboard = VirtualKeyboard(name)
        self.addCleanup(self.keyboard.close)
        self.reader = self.grab(name)
        self.addCleanup(os.close, self.reader)
        self.held = set()
        for target, replacement in {
            "_keyboard": self.keyboard, "_paste_keys": lambda: [CTRL, SHIFT, V],
            "open_keyboards": lambda: {"fake": os.open(os.devnull, os.O_RDONLY)},
            "pressed": lambda fd: set(self.held),
        }.items():
            patch = mock.patch.object(insert, target, replacement)
            patch.start()
            self.addCleanup(patch.stop)

    def grab(self, name):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            for entry in os.listdir("/sys/class/input"):
                try:
                    with open(f"/sys/class/input/{entry}/device/name") as file:
                        if entry.startswith("event") and file.read().strip() == name:
                            fd = os.open(f"/dev/input/{entry}", os.O_RDONLY | os.O_NONBLOCK)
                            fcntl.ioctl(fd, EVIOCGRAB, 1)
                            return fd
                except OSError:
                    pass
            time.sleep(0.02)
        self.fail("the test keyboard did not appear")

    def keys(self):
        try:
            data = os.read(self.reader, 4096)
        except BlockingIOError:
            return []
        return [(code, value) for _, _, kind, code, value in EVENT.iter_unpack(data) if kind == EV_KEY]

    def test_paste(self):
        insert.paste()
        self.assertEqual(self.keys(), chord(CTRL, V))
        insert.paste(shift=True)
        self.assertEqual(self.keys(), chord(CTRL, SHIFT, V))

    def test_waits_for_the_compositor(self):
        started = time.monotonic()
        insert.paste()
        self.assertGreater(time.monotonic(), self.keyboard.ready_at)
        self.assertLess(time.monotonic() - started, 0.7)

    def test_harmless_key(self):
        insert.tap_harmless_key()
        self.assertEqual(self.keys(), chord(KEY_UNKNOWN))

    def test_waits_for_physical_modifiers(self):
        time.sleep(insert.SETTLE)
        self.held = {CTRL, SUPER}
        paste = threading.Thread(target=insert.paste)
        paste.start()
        time.sleep(0.3)
        self.assertEqual(self.keys(), [])
        self.held = {30}    # a letter does not matter
        paste.join(1)
        self.assertEqual(self.keys(), chord(CTRL, V))

    def test_gives_up_when_a_modifier_stays_down(self):
        self.held = {SUPER}
        started = time.monotonic()
        with self.assertRaises(OSError):
            insert.paste()
        self.assertLess(time.monotonic() - started, 1.3)
        self.assertEqual(self.keys(), [])


class UnavailableTest(unittest.TestCase):
    def test_no_permission(self):
        with mock.patch.object(insert.os, "open", side_effect=PermissionError), \
                mock.patch.object(insert, "_keyboard", None):
            with self.assertRaisesRegex(PermissionError, "allowed to type"):
                insert.paste()


class LayoutTest(unittest.TestCase):
    def test_layouts(self):
        for layout, expected in {
            ("us", "", ""): [CTRL, SHIFT, V],
            ("us", "dvorak", ""): [CTRL, SHIFT, 52],
            ("fr", "bepo", ""): [CTRL, SHIFT, 22],
            ("ru", "", ""): [CTRL, SHIFT, V],
            ("in", "", ""): [CTRL, SHIFT, V],
            ("us", "", "ctrl:swapcaps"): [58, SHIFT, V],
        }.items():
            self.assertEqual(keys_for(*WANTED, layout=layout), expected, layout)


class FocusedAppTest(unittest.TestCase):
    def test_terminals(self):
        for name in ("Gnome-terminal", "gnome-terminal-server", "org.gnome.Ptyxis", "ptyxis", "kgx",
                     "org.gnome.Console", "kitty", "Alacritty", "org.wezfurlong.wezterm", "com.mitchellh.ghostty",
                     "Terminator", "Tilix", "XTerm"):
            self.assertTrue(insert._TERMINALS.search(name), name)
        for name in ("Code", "code", "firefox", "Google Chrome", "gnome-text-editor", "Slack"):
            self.assertFalse(insert._TERMINALS.search(name), name)

    def activate_root_window(self, name):
        """Stand in for a window manager: xprop cannot set a property of type WINDOW."""
        x11 = ctypes.CDLL("libX11.so.6")
        x11.XOpenDisplay.restype = ctypes.c_void_p
        display = ctypes.c_void_p(x11.XOpenDisplay(None))
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        root = ctypes.c_ulong(x11.XDefaultRootWindow(display))
        active = ctypes.c_ulong(x11.XInternAtom(display, b"_NET_ACTIVE_WINDOW", 0))
        x11.XChangeProperty(display, root, active, ctypes.c_ulong(33), 32, 0, ctypes.byref(root), 1)
        x11.XCloseDisplay(display)
        subprocess.run(["xprop", "-root", "-f", "WM_CLASS", "8s", "-set", "WM_CLASS", name], check=True)

    def test_x11_window(self):
        read, write = os.pipe()
        try:
            server = subprocess.Popen(["Xvfb", "-displayfd", str(write), "-nolisten", "tcp", "-noreset"], pass_fds=[write],
                                      stderr=subprocess.DEVNULL)
        except FileNotFoundError:
            self.skipTest("needs Xvfb")
        self.addCleanup(server.wait)
        self.addCleanup(server.terminate)
        os.close(write)
        with os.fdopen(read) as file:
            display = f":{file.readline().strip()}"
        with mock.patch.dict(os.environ, DISPLAY=display), \
                mock.patch.object(insert, "_a11y_app", return_value="Wayland app"):
            self.assertEqual(insert.focused_app(), FocusedApp("Wayland app", False))
            self.activate_root_window("kitty")
            started = time.monotonic()
            self.assertEqual(insert.focused_app(), FocusedApp("kitty", True))
            self.assertLess(time.monotonic() - started, 0.1)


if __name__ == "__main__":
    unittest.main()
