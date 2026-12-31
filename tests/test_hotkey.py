"""Hotkey tests on synthetic events. Nothing here opens a real keyboard or types into the session."""

import fcntl
import os
import queue
import time
import unittest
from unittest import mock

from kivi import insert
from kivi.hotkey import SYN_DROPPED, Hotkey, format_chord, parse_chord
from kivi.insert import EV_KEY, EV_SYN, EVENT

ESC, A, F9, LEFT = 1, 30, 67, 105
CTRL, RCTRL, SHIFT, RALT, SUPER, RSUPER = 29, 97, 42, 100, 125, 126
EVIOCGRAB = 0x40044590


class Harness(unittest.TestCase):
    chord = "ctrl+super"

    def setUp(self):
        self.reported = queue.Queue()
        self.taps = 0
        self.kernel = {}        # descriptor -> what EVIOCGKEY would answer
        self.plugged = {}       # path -> read end

        def open_keyboards(known=()):
            return {path: fd for path, fd in self.plugged.items() if path not in known}

        def tap():
            self.taps += 1

        for name, replacement in {"open_keyboards": open_keyboards, "tap_harmless_key": tap,
                                  "prepare": lambda: None, "escape_keys": lambda: {ESC},
                                  "pressed": lambda fd: self.kernel[fd]}.items():
            patch = mock.patch.object(insert, name, replacement)
            patch.start()
            self.addCleanup(patch.stop)
        self.first = self.plug("first")
        self.hotkey = Hotkey(self.chord, on_down=lambda: self.reported.put("down"),
                             on_up=lambda cancelled: self.reported.put("cancelled" if cancelled else "up"),
                             on_escape=lambda: self.reported.put("escape"))
        self.hotkey.start()
        self.addCleanup(self.hotkey.stop)

    def plug(self, path):
        read, write = os.pipe()
        self.plugged[path] = read
        self.kernel[read] = set()
        self.addCleanup(self.close, path, write)
        return write

    def close(self, path, fd):
        self.plugged.pop(path, None)
        try:
            os.close(fd)
        except OSError:
            pass

    def send(self, *events, to=None):
        """+code presses and -code releases."""
        read = self.plugged["first"] if to is None else to[0]
        write = self.first if to is None else to[1]
        for event in events:
            (self.kernel[read].add if event > 0 else self.kernel[read].discard)(abs(event))
            os.write(write, EVENT.pack(0, 0, EV_KEY, abs(event), int(event > 0)) + EVENT.pack(0, 0, EV_SYN, 0, 0))

    def expect(self, *names):
        self.assertEqual([self.reported.get(timeout=2) for _ in names], list(names))

    def expect_nothing_more(self):
        time.sleep(0.05)
        self.assertTrue(self.reported.empty())


class HoldTest(Harness):
    def test_either_order_and_either_side(self):
        for first, second in ((CTRL, SUPER), (SUPER, CTRL), (RCTRL, RSUPER), (RSUPER, CTRL)):
            self.send(first, second)
            self.expect("down")
            self.send(-second)
            self.expect("up")
            self.send(-first)
        self.expect_nothing_more()
        self.assertEqual(self.taps, 0)

    def test_key_repeat_does_not_retrigger(self):
        self.send(CTRL, SUPER)
        os.write(self.first, EVENT.pack(0, 0, EV_KEY, SUPER, 2) * 5)
        self.send(-CTRL, -SUPER)
        self.expect("down", "up")
        self.expect_nothing_more()

    def test_another_key_cancels_once(self):
        self.send(CTRL, SUPER, LEFT, -LEFT, LEFT, -LEFT, -SUPER, -CTRL)
        self.expect("down", "cancelled")
        self.expect_nothing_more()

    def test_no_trigger_when_another_key_is_already_down(self):
        self.send(SHIFT, CTRL, SUPER, -SHIFT, -SUPER, -CTRL)
        self.expect_nothing_more()

    def test_events_split_across_reads(self):
        self.send(CTRL)
        time.sleep(0.02)
        self.send(SUPER)
        self.expect("down")

    def test_escape_while_held(self):
        self.send(CTRL, SUPER, ESC, -ESC, -SUPER, -CTRL)
        self.expect("down", "escape", "cancelled")
        self.expect_nothing_more()

    def test_escape_only_while_listening(self):
        self.send(ESC, -ESC)
        self.expect_nothing_more()
        self.hotkey.listening = True
        self.send(ESC, -ESC)
        self.expect("escape")

    def test_chord_across_two_keyboards(self):
        second = self.plug("second")
        self.hotkey._add_devices()
        self.send(CTRL)
        self.send(SUPER, to=(self.plugged["second"], second))
        self.expect("down")

    def test_unplugging_releases(self):
        self.send(CTRL, SUPER)
        self.expect("down")
        del self.plugged["first"]
        os.close(self.first)
        self.expect("up")

    def test_lost_key_up_is_noticed(self):
        self.send(CTRL, SUPER)
        self.expect("down")
        self.kernel[self.plugged["first"]].clear()
        self.expect("up")

    def test_dropped_events_resync(self):
        self.send(CTRL, SUPER)
        self.expect("down")
        self.kernel[self.plugged["first"]].discard(SUPER)
        start = time.monotonic()
        os.write(self.first, EVENT.pack(0, 0, EV_SYN, SYN_DROPPED, 0))
        self.expect("up")
        self.assertLess(time.monotonic() - start, 0.1)

    def test_stop_and_set_chord_end_the_hold(self):
        self.send(CTRL, SUPER)
        self.expect("down")
        self.hotkey.set_chord("f9")
        self.expect("cancelled")
        self.send(-CTRL, -SUPER, F9)
        self.expect("down")
        self.hotkey.stop()
        self.expect("cancelled")


class OtherChordsTest(Harness):
    def test_single_keys_and_modifier_plus_key(self):
        for chord, keys, wrong in (("f9", [F9], CTRL), ("right alt", [RALT], 56), ("ctrl+shift+a", [CTRL, SHIFT, A], F9)):
            self.hotkey.set_chord(chord)
            self.send(wrong, -wrong, *keys)
            self.expect("down")
            self.send(*(-key for key in keys))
            self.expect("up")
        self.expect_nothing_more()

    def test_super_alone_suppresses_the_overview(self):
        self.hotkey.set_chord("super")
        self.send(SUPER, -SUPER)
        self.expect("down", "up")
        self.assertEqual(self.taps, 1)

    def test_parse_and_format(self):
        for text in ("ctrl+super", "f9", "right alt", "ctrl+alt+shift+super+space", "ctrl+-", "key 555", "left ctrl"):
            codes = {min(part) for part in parse_chord(text)}
            self.assertEqual(format_chord(codes), text)
        with self.assertRaises(ValueError):
            parse_chord("ctrl+nonsense")

    def test_key_names_match_the_kernel(self):
        for name, code in {"enter": 28, "a": 30, "`": 41, "\\": 43, "/": 53, "space": 57, "f10": 68, "scrolllock": 70,
                           "f12": 88, "delete": 111, "pause": 119, "menu": 127, "f13": 183, "f24": 194}.items():
            self.assertEqual(parse_chord(name), [{code}], name)


class CaptureTest(Harness):
    def capture(self, *events):
        self.hotkey.capture(self.reported.put)
        self.send(*events)

    def test_reports_once_and_ignores_the_normal_chord(self):
        self.capture(CTRL, SUPER, -SUPER, -CTRL)
        self.expect("ctrl+super")
        self.expect_nothing_more()
        self.send(CTRL, SUPER)
        self.expect("down")

    def test_lone_modifier_keeps_its_side(self):
        self.capture(RALT, -RALT)
        self.expect("right alt")

    def test_typing_is_not_a_chord(self):
        self.capture(A, -A, SHIFT, A, -A, -SHIFT, F9, -F9)
        self.expect("f9")

    def test_cancel(self):
        self.capture(CTRL)
        time.sleep(0.05)
        self.hotkey.cancel_capture()
        self.send(-CTRL)
        self.expect_nothing_more()
        self.send(CTRL, SUPER)
        self.expect("down")

    def test_escape_keeps_the_current_chord(self):
        self.capture(ESC, -ESC)
        self.expect("ctrl+super")

    def test_super_alone_suppresses_the_overview(self):
        self.capture(SUPER, -SUPER)
        self.expect("left super")
        self.assertEqual(self.taps, 1)


@unittest.skipUnless(os.access("/dev/uinput", os.W_OK), "needs /dev/uinput")
class RealDeviceTest(unittest.TestCase):
    def test_hotplug_hold_and_unplug(self):
        """A uinput keyboard whose events only this test sees: Hotkey reads through the grabbing descriptor."""
        name = f"kivi hotkey test {os.getpid()}"
        reported = queue.Queue()

        def only_ours(known=()):
            found = {}
            for entry in os.listdir("/sys/class/input"):
                path = f"/dev/input/{entry}"
                try:
                    with open(f"/sys/class/input/{entry}/device/name") as file:
                        ours = entry.startswith("event") and file.read().strip() == name
                    if ours and path not in known:
                        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                        fcntl.ioctl(fd, EVIOCGRAB, 1)
                        found[path] = fd
                        reported.put("plugged")
                except OSError:
                    pass
            return found

        with mock.patch.object(insert, "open_keyboards", only_ours), mock.patch.object(insert, "prepare"), \
                mock.patch.object(insert, "tap_harmless_key"):
            hotkey = Hotkey("ctrl+super", lambda: reported.put("down"),
                            lambda cancelled: reported.put(cancelled), lambda: None)
            hotkey.start()
            self.addCleanup(hotkey.stop)
            keyboard = insert.VirtualKeyboard(name)
            self.assertEqual(reported.get(timeout=3), "plugged")
            keyboard.press(CTRL, SUPER)
            self.assertEqual([reported.get(timeout=3) for _ in range(2)], ["down", False])
            keyboard._write(CTRL, 1)
            keyboard._write(SUPER, 1)
            self.assertEqual(reported.get(timeout=3), "down")
            time.sleep(0.6)     # several EVIOCGKEY checks must not end a real hold
            self.assertTrue(reported.empty())
            keyboard.close()
            self.assertIs(reported.get(timeout=3), False)


class PermissionTest(unittest.TestCase):
    def test_unreadable_keyboards(self):
        with mock.patch.object(insert, "_is_keyboard", lambda entry: True), \
                mock.patch.object(insert.os, "open", side_effect=PermissionError):
            with self.assertRaisesRegex(PermissionError, "allowed to read the keyboard"):
                Hotkey("f9", None, None, None).start()


if __name__ == "__main__":
    unittest.main()
