"""Runs the helper as a process on a private Xvfb, never on the user's display."""

import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MIXED = "नमस्ते दुनिया, कैसे हैं आप? 👩🏽‍💻🎙️ “quotes” — தமிழ் اردو\nline two\ttab"

BELOW = """
import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkX11", "3.0")
from gi.repository import Gtk, Gdk, GdkX11
window = Gtk.Window(default_width=1280, default_height=720)
window.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
window.connect("button-press-event", lambda _window, event: print(int(event.x_root), int(event.y_root), flush=True))
window.connect("map-event", lambda *_: print(window.get_window().get_xid(), flush=True))
window.show()
Gtk.main()
"""

TWO_MONITORS = """
import subprocess
from types import SimpleNamespace as Object
from kivi import pill
left = Object(get_workarea=lambda: Object(x=0, y=0, width=640, height=720))
right = Object(get_workarea=lambda: Object(x=640, y=0, width=640, height=600))
window = pill.Pill()
window.get_display = lambda: Object(get_primary_monitor=lambda: left,
                                    get_monitor_at_point=lambda x, y: right if x >= 640 else left)
for x in "100", "900":
    window.show_state("hidden")
    subprocess.run(["xdotool", "mousemove", x, "300"], check=True)
    window.show_state("listening")
    x, y = window.get_position()
    print(x + pill.CANVAS_WIDTH // 2, y + pill.CANVAS_HEIGHT - pill.SHADOW)
"""


class PillTest(unittest.TestCase):
    screens = "-screen", "0", "1280x720x24"
    environment = {}
    settings = ""

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        read, write = os.pipe()
        xvfb = subprocess.Popen(["Xvfb", "-displayfd", str(write), *self.screens, "-nolisten", "tcp", "-noreset"],
                                pass_fds=[write], stderr=subprocess.DEVNULL)
        self.addCleanup(xvfb.wait)
        self.addCleanup(xvfb.terminate)
        os.close(write)
        with os.fdopen(read) as pipe:
            display = pipe.readline().strip()
        config = Path(home.name, "config", "gtk-3.0")
        config.mkdir(parents=True)
        (config / "settings.ini").write_text("[Settings]\n" + self.settings)
        self.env = {
            "PATH": os.environ["PATH"], "LANG": "C.UTF-8", "DISPLAY": f":{display}", "HOME": home.name,
            "XDG_CONFIG_HOME": f"{home.name}/config", "XDG_DATA_HOME": f"{home.name}/data",
            "XDG_CACHE_HOME": f"{home.name}/cache", "XDG_RUNTIME_DIR": home.name, "GSETTINGS_BACKEND": "memory",
            "DBUS_SESSION_BUS_ADDRESS": "disabled:", "NO_AT_BRIDGE": "1", "PYTHONDONTWRITEBYTECODE": "1",
            **self.environment}
        self.prepare()
        self.log = open(Path(home.name, "stderr"), "w+")
        self.addCleanup(self.log.close)
        self.pill = subprocess.Popen([sys.executable, "-m", "kivi.pill"], cwd=ROOT, env=self.env, bufsize=0,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log)
        self.addCleanup(self.stop)
        self.pending = b""
        self.assertEqual(self.event(), {"event": "ready"})

    def prepare(self):
        """Runs before the helper starts, with the display up."""

    def stop(self):
        self.pill.kill()
        self.pill.wait()
        self.pill.stdin.close()
        self.pill.stdout.close()

    def send(self, **message):
        self.raw(json.dumps(message).encode() + b"\n")

    def raw(self, data):
        view = memoryview(data)
        while view:
            view = view[self.pill.stdin.write(view):]

    def event(self, timeout=10):
        end = time.monotonic() + timeout
        while b"\n" not in self.pending:
            if not select.select([self.pill.stdout], [], [], max(0, end - time.monotonic()))[0]:
                return None
            data = os.read(self.pill.stdout.fileno(), 65536)
            if not data:
                self.log.seek(0)
                self.fail("the helper exited: " + self.log.read())
            self.pending += data
        line, self.pending = self.pending.split(b"\n", 1)
        return json.loads(line)

    def x(self, *command, check=True, env=None):
        return subprocess.run(command, env=env or self.env, cwd=ROOT, check=check,
                              capture_output=True, timeout=20).stdout

    def window(self):
        """The mapped pill window as x, y, width, height, or None."""
        for line in self.x("xwininfo", "-root", "-tree").decode().splitlines():
            found = re.search(r'(0x\w+) "Kivi".* (\d+)x(\d+)\+\S+ +\+(-?\d+)\+(-?\d+)$', line)
            if found and b"IsViewable" in self.x("xwininfo", "-id", found[1]):
                self.xid = found[1]
                width, height, x, y = map(int, found.groups()[1:])
                return x, y, width, height
        return None

    def wait(self, condition, timeout=5):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if condition():
                return
            time.sleep(0.03)
        self.fail("timed out")

    def show(self, **message):
        self.send(**message)
        self.wait(self.window)
        time.sleep(0.15)

    def capsule(self):
        """The input shape on the screen as left, top, right, bottom."""
        text = self.x("xwininfo", "-shape", "-id", self.xid).decode()
        width, height, x, y = map(int, re.search(
            r"Window shape extents:\s+(\d+)x(\d+)\+(\d+)\+(\d+)", text).groups())
        left, top, _width, _height = self.window()
        return left + x, top + y, left + x + width, top + y + height

    def click(self, x, y):
        self.x("xdotool", "mousemove", str(x), str(y), "click", "1")

    def cpu(self, seconds):
        def used():
            fields = Path(f"/proc/{self.pill.pid}/stat").read_text().rsplit(")", 1)[1].split()
            return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
        before = used()
        time.sleep(seconds)
        return used() - before


class ProtocolTest(PillTest):
    def test_copy(self):
        cases = {"plain": "Hello", "unicode": MIXED,
                 "large": "a line of dictation\n" * 52500, "large Hindi": MIXED * 9000}
        for number, (name, text) in enumerate(cases.items(), 1):
            with self.subTest(name):
                self.send(copy=text, id=number)
                self.assertEqual(self.event(), {"event": "copied", "id": number})
                for target in "UTF8_STRING", "text/plain;charset=utf-8":
                    pasted = self.x("xclip", "-o", "-selection", "clipboard", "-t", target).decode()
                    self.assertTrue(pasted == text, f"{len(pasted)} of {len(text)} characters")
        self.show(state="listening")
        self.send(state="hidden")
        self.wait(lambda: not self.window())
        self.assertEqual(self.x("xclip", "-o", "-selection", "clipboard").decode(), MIXED * 9000)

    def test_only_plain_text_and_not_primary(self):
        self.send(copy="Hello", id=1)
        self.event()
        targets = set(self.x("xclip", "-o", "-selection", "clipboard", "-t", "TARGETS").decode().split())
        self.assertEqual(targets, {"TIMESTAMP", "TARGETS", "MULTIPLE", "UTF8_STRING", "STRING", "TEXT",
                                   "text/plain", "text/plain;charset=utf-8"})
        self.assertEqual(self.x("xclip", "-o", "-selection", "primary", check=False), b"")

    def test_malformed_input_is_ignored(self):
        for line in (b"", b"{", b"\xff\xfe", b"[]", b"7", b"null", b'"copy"', b"{}", b'{"state": "dancing"}',
                     b'{"state": []}', b'{"state": "listening", "level": "loud"}', b'{"state": "failed", "text": 3}',
                     b'{"state": "listening", "level": NaN}', b'{"copy": null, "id": 1}', b'{"copy": "\\ud800"}',
                     b"[" * 100000):
            self.raw(line + b"\n")
        self.send(copy="still here", id=2)
        self.assertEqual(self.event(), {"event": "copied", "id": 2})
        self.assertIsNone(self.window())

    def test_split_and_joined_lines(self):
        self.raw('{"copy": "न'.encode()[:-1])
        time.sleep(0.1)
        self.raw('न"'.encode()[2:] + b', "id": 1}\n{"copy": "b", "id": 2}\n')
        self.assertEqual([self.event()["id"], self.event()["id"]], [1, 2])

    def test_exits_when_stdin_closes(self):
        self.show(state="transcribing")
        self.pill.stdin.close()
        self.assertEqual(self.pill.wait(3), 0)
        self.log.seek(0)
        self.assertNotIn("Traceback", self.log.read())


class WindowTest(PillTest):
    def test_placement_and_input_shape(self):
        for message in ({"state": "listening"}, {"state": "listening", "text": MIXED}, {"state": "transcribing"},
                        {"state": "failed", "text": MIXED * 9}):
            self.show(**message)
            left, top, right, bottom = self.capsule()
            self.assertLessEqual(abs((left + right) / 2 - 640), 1)
            self.assertEqual(bottom, 720 - 24)
            self.assertLess(right - left, 620)
            self.assertLess(bottom - top, 80)

    def test_focus_is_not_taken(self):
        below = subprocess.Popen([sys.executable, "-c", BELOW], env=self.env, stdout=subprocess.PIPE, text=True)
        self.addCleanup(below.stdout.close)
        self.addCleanup(below.wait)
        self.addCleanup(below.kill)
        xid = below.stdout.readline().strip()
        self.x("xdotool", "windowfocus", "--sync", xid)
        self.show(state="listening", controls=True)
        left, top, right, bottom = self.capsule()
        self.click(left + 22, (top + bottom) // 2)
        self.assertEqual(self.event(), {"event": "cancel"})
        self.click(right - 22, (top + bottom) // 2)
        self.assertEqual(self.event(), {"event": "finish"})
        self.click(left - 6, bottom - 10)  # inside the pill's window, beside its capsule
        self.click(left + 1, top + 1)      # outside the rounded corner
        # GTK hands a toplevel each event twice.
        clicks = {below.stdout.readline() for _ in range(4)}
        self.assertEqual(clicks, {f"{left - 6} {bottom - 10}\n", f"{left + 1} {top + 1}\n"})
        self.assertEqual(self.x("xdotool", "getwindowfocus").decode().strip(), xid)
        self.assertIn(b"Override Redirect State: yes", self.x("xwininfo", "-id", self.xid))

    def test_buttons(self):
        self.show(state="failed", text="You are offline")
        left, top, right, bottom = self.capsule()
        middle = (top + bottom) // 2
        self.click(left - 5, middle)
        self.assertIsNone(self.event(0.3))
        self.click(right - 22, middle)
        self.assertEqual(self.event(), {"event": "copy"})
        self.assertTrue(self.window())
        self.show(state="failed", text="You are offline")
        self.click(left + 40, middle)
        self.assertEqual(self.event(), {"event": "open"})
        self.wait(lambda: not self.window())

    def test_no_copy_button_without_text(self):
        self.show(state="failed", text="You are offline")
        left, _, right, _ = self.capsule()
        self.show(state="failed", text="You are offline", copyable=False)
        narrow_left, top, narrow_right, bottom = self.capsule()
        self.assertLess(narrow_right - narrow_left, right - left - 20)
        self.click(narrow_right - 40, (top + bottom) // 2)
        self.assertEqual(self.event(), {"event": "open"})

    def test_messages_go_away_by_themselves(self):
        self.show(state="inserted", text="Hello")
        time.sleep(1.8)
        self.assertTrue(self.window())
        self.wait(lambda: not self.window(), 1.5)
        self.show(state="failed", text="No speech was heard", copyable=False)
        time.sleep(1.8)
        self.assertTrue(self.window())
        self.wait(lambda: not self.window(), 1.5)
        self.show(state="failed", text="You are offline")
        time.sleep(4)
        self.assertTrue(self.window())
        self.wait(lambda: not self.window(), 2)
        self.assertIsNone(self.event(0.1))

    def test_a_new_take_replaces_the_timer_of_the_last(self):
        self.show(state="inserted")
        self.send(state="listening")
        time.sleep(3)
        self.assertTrue(self.window())

    def test_pointing_at_it(self):
        self.show(state="listening")
        left, top, right, bottom = self.capsule()
        middle = (top + bottom) // 2
        self.click(left + 22, middle)           # shows the buttons, and there is nothing to click yet
        self.assertIsNone(self.event(0.3))
        wide_left, _, wide_right, _ = self.capsule()
        self.assertGreater(wide_right - wide_left, right - left + 20)
        self.click(wide_right - 22, middle)
        self.assertEqual(self.event(), {"event": "finish"})
        self.send(state="inserted", text="Hello")
        for step in range(16):                  # stays while the pointer moves over it
            self.x("xdotool", "mousemove", str(630 + step), str(middle))
            time.sleep(0.2)
        self.assertTrue(self.window())
        self.wait(lambda: not self.window(), 2.5)

    def test_no_cpu_when_nothing_moves(self):
        time.sleep(1)
        self.assertLessEqual(self.cpu(2), 0.02)
        self.show(state="listening", level=0.7)
        self.show(state="transcribing")
        self.send(state="hidden")
        self.wait(lambda: not self.window())
        self.assertLessEqual(self.cpu(2), 0.02)


@unittest.skipUnless(shutil.which("picom"), "needs picom")
class CompositedTest(PillTest):
    """With a compositor, as on a real desktop, the pill moves."""

    def prepare(self):
        compositor = subprocess.Popen(["picom", "--backend", "xrender", "--config", "/dev/null"], env=self.env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(compositor.wait)
        self.addCleanup(compositor.terminate)
        time.sleep(0.5)

    def test_moves_only_while_visible(self):
        self.show(state="listening", level=0.7)
        self.assertGreater(self.cpu(2), 0)
        self.send(state="transcribing")
        self.send(state="inserted")
        self.wait(lambda: not self.window(), 4)
        self.assertLessEqual(self.cpu(1.5), 0.02)
        self.show(state="failed", text="You are offline")
        time.sleep(1)
        self.assertLessEqual(self.cpu(1.5), 0.02)

    def test_a_take_during_the_farewell(self):
        self.show(state="listening")
        self.send(state="hidden")
        time.sleep(0.05)
        self.show(state="listening", controls=True)
        time.sleep(0.6)
        self.assertTrue(self.window())
        self.click(587, 674)
        self.assertEqual(self.event(), {"event": "cancel"})


class NoAnimationTest(PillTest):
    settings = "gtk-enable-animations=0\n"

    def test_nothing_animates(self):
        self.show(state="transcribing")
        self.assertLessEqual(self.cpu(1.5), 0.02)
        self.show(state="listening", level=0.7)
        self.assertLessEqual(self.cpu(1.5), 0.02)


class ScaleTest(PillTest):
    screens = "-screen", "0", "2560x1440x24"
    environment = {"GDK_SCALE": "2"}

    def test_scale_two(self):
        self.show(state="listening")
        left, top, right, bottom = self.capsule()
        self.assertEqual(bottom, 1440 - 48)
        self.assertLessEqual(abs((left + right) / 2 - 1280), 2)
        self.assertGreaterEqual(bottom - top, 80)


class WaylandTest(PillTest):
    environment = {"XDG_SESSION_TYPE": "wayland"}

    def test_copied_waits_for_the_compositor(self):
        self.send(copy="one", id=1)
        self.assertIsNone(self.event(0.1))
        self.x("xclip", "-o", "-selection", "clipboard", "-t", "TARGETS")
        self.assertEqual(self.event(0.1), {"event": "copied", "id": 1})
        self.send(copy="two", id=2)
        self.assertEqual(self.event(1), {"event": "copied", "id": 2})


class MonitorTest(PillTest):
    """Xvfb has one monitor, so GDK's list of monitors is replaced by a primary one and one right of it."""

    def bottom_center(self, session):
        return self.x(sys.executable, "-c", TWO_MONITORS, env={**self.env, "XDG_SESSION_TYPE": session}).decode()

    def test_follows_the_pointer_at_each_take(self):
        self.assertEqual(self.bottom_center("x11"), "320 696\n960 576\n")

    def test_primary_when_xwayland_does_not_see_the_pointer(self):
        self.assertEqual(self.bottom_center("wayland"), "320 696\n320 696\n")


class TrayTest(PillTest):
    """A tray host on a private bus."""

    def prepare(self):
        from gi.repository import Gio, GLib
        self.context = GLib.MainContext.default()
        config = Path(self.env["HOME"], "bus.conf")
        config.write_text("<busconfig><type>session</type><listen>unix:tmpdir=/tmp</listen><policy context='default'>"
                          "<allow send_destination='*' eavesdrop='true'/><allow eavesdrop='true'/>"
                          "<allow own='*'/></policy></busconfig>")
        daemon = subprocess.Popen(["dbus-daemon", f"--config-file={config}", "--nofork", "--print-address"],
                                  stdout=subprocess.PIPE, text=True)
        self.addCleanup(daemon.stdout.close)
        self.addCleanup(daemon.wait)
        self.addCleanup(daemon.terminate)
        address = self.env["DBUS_SESSION_BUS_ADDRESS"] = daemon.stdout.readline().strip()
        flags = Gio.DBusConnectionFlags
        self.bus = Gio.DBusConnection.new_for_address_sync(
            address, flags.AUTHENTICATION_CLIENT | flags.MESSAGE_BUS_CONNECTION, None, None)
        self.items = []

        def called(_bus, sender, _path, _interface, _method, arguments, invocation):
            self.items.append((sender, arguments.unpack()[0]))
            invocation.return_value(None)
        node = Gio.DBusNodeInfo.new_for_xml(
            "<node><interface name='org.kde.StatusNotifierWatcher'><method name='RegisterStatusNotifierItem'>"
            "<arg type='s' direction='in'/></method>"
            "<property name='IsStatusNotifierHostRegistered' type='b' access='read'/></interface></node>")
        self.bus.register_object("/StatusNotifierWatcher", node.interfaces[0], called,
                                 lambda *_: GLib.Variant("b", True), None)

    def appear(self):
        from gi.repository import Gio
        Gio.bus_own_name_on_connection(self.bus, "org.kde.StatusNotifierWatcher",
                                       Gio.BusNameOwnerFlags.NONE, None, None)

    def call(self, path, interface, method, signature, *arguments):
        from gi.repository import Gio, GLib
        return self.bus.call_sync(self.items[0][0], path, interface, method, GLib.Variant(signature, arguments),
                                  None, Gio.DBusCallFlags.NONE, 3000, None).unpack()

    def labels(self):
        _revision, (_id, _properties, children) = self.call(
            self.menu, "com.canonical.dbusmenu", "GetLayout", "(iias)", 0, -1, [])
        return {properties["label"]: number for number, properties, _children in children if "label" in properties}

    def registered(self):
        self.context.iteration(False)
        return self.items

    def test_host_that_appears_later(self):
        time.sleep(1)
        self.appear()
        self.wait(self.registered)

    def test_menu(self):
        self.appear()
        self.wait(self.registered)
        path = self.items[0][1]
        [properties] = self.call(path, "org.freedesktop.DBus.Properties", "GetAll", "(s)", "org.kde.StatusNotifierItem")
        self.assertEqual((properties["IconName"], properties["Status"]),
                         ("io.github.kivi_linux.Kivi-symbolic", "Active"))
        self.menu = properties["Menu"]
        labels = self.labels()
        self.assertEqual(list(labels), ["Open Kivi", "Start dictation", "Quit"])
        from gi.repository import GLib
        for label, event in ("Open Kivi", "open"), ("Start dictation", "toggle"), ("Quit", "quit"):
            self.call(self.menu, "com.canonical.dbusmenu", "Event", "(isvu)", labels[label], "clicked",
                      GLib.Variant("i", 0), 0)
            self.assertEqual(self.event(), {"event": event})
        self.send(state="listening")
        self.wait(lambda: "Stop dictation" in self.labels())


if __name__ == "__main__":
    unittest.main()
