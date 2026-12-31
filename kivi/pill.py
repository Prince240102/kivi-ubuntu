"""The floating pill, the clipboard owner and the tray icon. Speaks JSON lines on stdin and stdout.

Runs on X11 even in a Wayland session: only X11 clients may place themselves, stay on top,
and own the clipboard without having the keyboard focus.
"""

import ctypes
import json
import math
import os
import sys
import time
from collections import deque
from pathlib import Path

ON_WAYLAND = os.environ.get("XDG_SESSION_TYPE") == "wayland" or "WAYLAND_DISPLAY" in os.environ
os.environ["GDK_BACKEND"] = "x11"

import cairo  # noqa: E402
import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("GdkX11", "3.0")
gi.require_version("PangoCairo", "1.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3 as Indicator  # noqa: E402
from gi.repository import Gdk, GdkX11, GLib, Gtk, Pango, PangoCairo  # noqa: E402

STATES = ("listening", "transcribing", "inserted", "failed", "hidden")
ICON = "io.github.kivi_linux.Kivi-symbolic"
SOURCE_ICONS = Path(__file__).resolve().parent.parent / "packaging" / "icons"

# The window is a fixed transparent canvas; the capsule sits at its bottom centre. Resizing an
# X11 window together with its contents flickers, moving the capsule inside it does not.
CANVAS_WIDTH, CANVAS_HEIGHT = 640, 140
SHADOW = 14
GAP = 24
INTERIM_WIDTH = 270
MESSAGE_WIDTH = 270

FAILED_SECONDS = 2.5
COPYABLE_SECONDS = 5        # long enough to reach the Copy button
INSERTED_SECONDS = 0.8
FADE_SECONDS = 0.25
CLIPBOARD_WAIT_MS = 250

FOREST = (0.094, 0.188, 0.059)
CREAM = (0.914, 0.906, 0.867)
MUTED = (0.62, 0.68, 0.57)
LEAF = (0.733, 0.851, 0.529)
AMBER = (0.973, 0.659, 0.424)

# The outline of a spoken word: the voice enters at the tallest bar and runs outwards from there.
BARS = (0.2, 0.55, 1.0, 0.55, 0.3, 0.55, 0.3, 0.55, 0.3, 0.2)
TALLEST = 2
BAR_WIDTH, BAR_STEP, BAR_REACH = 4, 7, 15
BARS_WIDTH = BAR_STEP * (len(BARS) - 1) + BAR_WIDTH
RIPPLE_FRAMES = 2           # from one bar to the next


def emit(event, **fields):
    try:
        print(json.dumps({"event": event, **fields}), flush=True)
    except BrokenPipeError:
        os._exit(0)


def parse(line):
    """The message in a line of input, or None when it is malformed."""
    try:
        message = json.loads(line)
        if not isinstance(message, dict):
            return None
        for key in ("text", "copy"):
            message.get(key, "").encode()  # also refuses lone surrogates
        if "copy" in message:
            return message
        if message.get("state") in STATES and 0 <= message.get("level", 0.0) <= math.inf:
            return message
    except (ValueError, TypeError, AttributeError, RecursionError):
        pass
    return None


class Clipboard:
    """Owns CLIPBOARD through a window of its own, so it does not depend on the pill being shown."""

    def __init__(self):
        self.text = ""
        self._waiting = None
        self._owner = Gtk.Invisible()
        self._owner.realize()
        self._owner.get_window().set_events(Gdk.EventMask.PROPERTY_CHANGE_MASK)
        for target in ("UTF8_STRING", "text/plain;charset=utf-8", "text/plain", "STRING", "TEXT"):
            Gtk.selection_add_target(self._owner, Gdk.SELECTION_CLIPBOARD, Gdk.Atom.intern(target, False), 0)
        self._owner.connect("selection-get", self._on_get)
        self._owner.connect("selection-request-event", self._on_request)

    def copy(self, text, done):
        self._answer()
        self.text = text
        now = GdkX11.x11_get_server_time(self._owner.get_window())
        if not Gtk.selection_owner_set(self._owner, Gdk.SELECTION_CLIPBOARD, now):
            return
        self._owner.get_display().sync()
        if ON_WAYLAND:
            # The compositor offers the text to Wayland apps only after asking us for the targets;
            # a paste before that would insert the previous clipboard.
            self._waiting = done, GLib.timeout_add(CLIPBOARD_WAIT_MS, self._answer)
        else:
            done()

    def _answer(self):
        if self._waiting:
            (done, timer), self._waiting = self._waiting, None
            GLib.source_remove(timer)
            done()
        return GLib.SOURCE_REMOVE

    def _on_get(self, _widget, data, _info, _time):
        # Not set_text(): for text/plain that turns every newline into CR LF.
        if data.get_target().name() == "STRING":
            data.set(Gdk.SELECTION_TYPE_STRING, 8, self.text.encode("latin-1", "replace"))
        else:
            data.set(Gdk.Atom.intern("UTF8_STRING", False), 8, self.text.encode())

    def _on_request(self, _widget, event):
        if event.target.name() == "TARGETS":
            GLib.idle_add(self._answer)
        return False


class Pointer:
    """Where the pointer is, in device pixels, or None when XWayland cannot know.

    XWayland sees the pointer only over X11 windows and reports a stale position elsewhere;
    then no child of the root window contains it. GDK does not expose that.
    """

    def __init__(self):
        self._x = ctypes.CDLL("libX11.so.6")
        self._x.XOpenDisplay.restype = ctypes.c_void_p
        self._x.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        self._x.XDefaultRootWindow.restype = ctypes.c_ulong
        self._x.XQueryPointer.argtypes = [ctypes.c_void_p, ctypes.c_ulong] + [ctypes.c_void_p] * 7
        self._display = self._x.XOpenDisplay(None)
        self._root = self._x.XDefaultRootWindow(self._display)

    def position(self):
        root, child = ctypes.c_ulong(), ctypes.c_ulong()
        x, y, unused = ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
        mask = ctypes.c_uint()
        same_screen = self._x.XQueryPointer(
            self._display, self._root, ctypes.byref(root), ctypes.byref(child), ctypes.byref(x), ctypes.byref(y),
            ctypes.byref(unused), ctypes.byref(unused), ctypes.byref(mask))
        if not same_screen or (ON_WAYLAND and not child.value):
            return None
        return x.value, y.value


def capsule_path(cr, x, y, width, height, radius):
    cr.new_sub_path()
    cr.arc(x + width - radius, y + radius, radius, -math.pi / 2, 0)
    cr.arc(x + width - radius, y + height - radius, radius, 0, math.pi / 2)
    cr.arc(x + radius, y + height - radius, radius, math.pi / 2, math.pi)
    cr.arc(x + radius, y + radius, radius, math.pi, 3 * math.pi / 2)
    cr.close_path()


class Pill(Gtk.Window):
    def __init__(self):
        super().__init__(type=Gtk.WindowType.POPUP, title="Kivi", accept_focus=False, focus_on_map=False,
                         decorated=False, resizable=False, app_paintable=True,
                         type_hint=Gdk.WindowTypeHint.NOTIFICATION)
        self.set_visual(self.get_screen().get_rgba_visual() or self.get_screen().get_system_visual())
        self.set_size_request(CANVAS_WIDTH, CANVAS_HEIGHT)
        self.state = "hidden"
        self._message = ""
        self._level = 0.0
        self._levels = deque([0.0] * (RIPPLE_FRAMES * len(BARS)), RIPPLE_FRAMES * len(BARS))  # shown, newest first
        self._entered = 0.0         # when the state was entered; animations count from here
        self._stays = 0.0           # how long after that it fades
        self._timer = 0
        self._tick = 0
        self._capsule = None        # x, y, width, height, radius
        self._buttons = {}          # name -> (x, y, width, height)
        self._hover = self._pressed = None
        self._copy_clicked = self._copied = False
        self._pointer = Pointer()

        self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
                        | Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK)
        self.connect("draw", self._on_draw)
        self.connect("button-press-event", self._on_press)
        self.connect("button-release-event", self._on_release)
        self.connect("motion-notify-event", lambda _widget, event: self._set_hover(self._button_at(event)))
        self.connect("leave-notify-event", lambda _widget, _event: self._set_hover(None))
        self.connect("style-updated", lambda _widget: self._layout())
        for signal in ("monitors-changed", "size-changed", "composited-changed"):
            self.get_screen().connect(signal, lambda _screen: self._place())
        self.realize()

    # State

    def show_state(self, state, text=None, level=0.0, copyable=True):
        entering = state != self.state
        if entering or state in ("inserted", "failed"):
            self._set_timer(0, None)
            self._entered = time.monotonic()
            self._message = ""
            self._levels.extendleft([0.0] * len(self._levels))
            self._pressed = None
            self._copy_clicked = self._copied = False
            self._set_hover(None)
        was_hidden, self.state = self.state == "hidden", state
        self._copyable = copyable
        message = self._message if text is None else " ".join(text.split())
        changed, self._message = entering or message != self._message, message
        self._level = min(level, 1.0)

        if state == "hidden":
            self._stop_ticking()
            self.hide()
            return
        if state == "failed":
            self._stay(COPYABLE_SECONDS if copyable else FAILED_SECONDS)
        elif state == "inserted":
            self._stay(INSERTED_SECONDS)
        if changed or state == "failed":  # a repeated failure starts with a fresh Copy button
            self._layout()
        else:
            self._redraw()
        if was_hidden or (entering and state == "listening"):
            self._place()
        self.show()
        if entering:
            self.get_window().raise_()
        self._start_ticking()

    def copied(self):
        """The clipboard was set; confirm it on the button if that is what asked for it."""
        if self._copy_clicked:
            self._copied = True
            self._layout()
            self._stay(1.2)

    def _stay(self, seconds):
        self._stays = time.monotonic() - self._entered + seconds
        self._set_timer(seconds, self._fade)

    def _set_timer(self, seconds, action):
        if self._timer:
            GLib.source_remove(self._timer)
        self._timer = GLib.timeout_add(int(seconds * 1000), self._on_timer, action) if action else 0

    def _on_timer(self, action):
        self._timer = 0
        action()
        return GLib.SOURCE_REMOVE

    def _hide(self):
        self.show_state("hidden")

    def _fade(self):
        if self._animated() and self.get_screen().is_composited():
            self._set_timer(FADE_SECONDS, self._hide)
            self._start_ticking()
        else:
            self._hide()

    # Animation: a tick callback runs only while something moves

    def _animated(self):
        return self.get_settings().get_property("gtk-enable-animations")

    def _moving(self):
        if not self._animated():
            return False
        elapsed = time.monotonic() - self._entered
        match self.state:
            case "listening":
                return self._level > 0.01 or max(self._levels) > 0.01
            case "transcribing":
                return True
            case "inserted":
                return elapsed < 0.3 or elapsed >= self._stays
            case "failed":
                return elapsed >= self._stays
        return False

    def _start_ticking(self):
        if not self._tick and self._moving():
            self._tick = self.add_tick_callback(self._on_tick)

    def _stop_ticking(self):
        if self._tick:
            self.remove_tick_callback(self._tick)
            self._tick = 0

    def _on_tick(self, _widget, _clock):
        # Follow every syllable: up almost at once, down within a few frames.
        shown = self._levels[0]
        self._levels.appendleft(shown + (self._level - shown) * (0.7 if self._level > shown else 0.25))
        moving = self._moving()
        if not moving:
            self._tick = 0
        self._redraw()
        return moving

    # Geometry

    def _last_words(self, text):
        words = text[-200:].split(" ")
        layout = self.create_pango_layout(" ".join(words))
        while len(words) > 1 and layout.get_pixel_size()[0] > INTERIM_WIDTH:
            words.pop(0)
            layout.set_text("… " + " ".join(words), -1)
        layout.set_ellipsize(Pango.EllipsizeMode.START)  # for a single word that is too long
        layout.set_width(INTERIM_WIDTH * Pango.SCALE)
        return layout

    def _layout(self):
        """Measure the current state, and shape the window to its capsule."""
        if self.state == "hidden":
            return
        self._buttons = {}
        line = self.create_pango_layout("Kivi").get_pixel_size()[1]
        height = max(44, line + 20)
        labels = {}
        match self.state:
            case "listening":
                self._label = None
                width = 18 + BARS_WIDTH + 10 + 26 + 8
                if self._message:
                    self._label = self._last_words(self._message)
                    width += INTERIM_WIDTH + 12
            case "transcribing":
                width = 18 + BARS_WIDTH + 18
            case "inserted":
                self._label = self.create_pango_layout(self._message or "Inserted")
                width = 14 + 20 + 6 + self._label.get_pixel_size()[0] + 20
            case "failed":
                others = 20 + 7 + 10 + 20
                if self._copyable:
                    labels["copy"] = self.create_pango_layout("Copied" if self._copied else "Copy")
                    # Keep the room for the longer label, so that nothing jumps under the pointer.
                    button_width = self.create_pango_layout("Copied").get_pixel_size()[0] + 24
                    others += button_width - 6
                self._label = self.create_pango_layout(self._message or "Something went wrong")
                self._label.set_width(min(MESSAGE_WIDTH, CANVAS_WIDTH - 2 * SHADOW - others) * Pango.SCALE)
                self._label.set_height(-2)
                self._label.set_wrap(Pango.WrapMode.WORD_CHAR)
                self._label.set_ellipsize(Pango.EllipsizeMode.END)
                text_width, text_height = self._label.get_pixel_size()
                width = others + text_width
                height = max(height, text_height + 20)
        self._button_labels = labels
        x = (CANVAS_WIDTH - width) // 2
        y = CANVAS_HEIGHT - SHADOW - height
        self._capsule = x, y, width, height, min(height / 2, 24)

        right = x + width - 8
        middle = y + height // 2
        if self.state == "listening":
            self._buttons["cancel"] = right - 26, middle - 13, 26, 26
        elif labels:
            self._buttons["copy"] = right - button_width, middle - (line + 10) // 2, button_width, line + 10
        self._shape()
        self.queue_draw()

    def _shape(self):
        surface = cairo.ImageSurface(cairo.FORMAT_A1, CANVAS_WIDTH, CANVAS_HEIGHT)
        cr = cairo.Context(surface)
        capsule_path(cr, *self._capsule)
        cr.fill()
        region = Gdk.cairo_region_create_from_surface(surface)
        self.get_window().input_shape_combine_region(region, 0, 0)
        # Without a compositor there is no transparency, so cut the window itself.
        self.get_window().shape_combine_region(None if self.get_screen().is_composited() else region, 0, 0)

    def _place(self):
        if self.state == "hidden":
            return
        self._shape()
        display = self.get_display()
        position = self._pointer.position()
        if position:
            scale = self.get_scale_factor()
            monitor = display.get_monitor_at_point(position[0] // scale, position[1] // scale)
        else:
            monitor = display.get_primary_monitor() or display.get_monitor(0)
        area = monitor.get_workarea()
        self.move(area.x + (area.width - CANVAS_WIDTH) // 2, area.y + area.height - GAP - CANVAS_HEIGHT + SHADOW)

    # Pointer

    def _button_at(self, event):
        for name, (x, y, width, height) in self._buttons.items():
            if x <= event.x < x + width and y <= event.y < y + height:
                return name
        # Only the capsule receives clicks, and all of a failure leads to the window.
        return "open" if self.state == "failed" else None

    def _set_hover(self, name):
        if name != self._hover:
            self._hover = name
            self.get_window().set_cursor(Gdk.Cursor.new_from_name(self.get_display(), "pointer") if name else None)
            self._redraw()

    def _on_press(self, _widget, event):
        if event.button == 1 and event.type == Gdk.EventType.BUTTON_PRESS:
            self._pressed = self._button_at(event)

    def _on_release(self, _widget, event):
        name, self._pressed = self._pressed, None
        if event.button != 1 or name is None or name != self._button_at(event):
            return
        if name == "copy":
            self._copy_clicked = True
        elif name == "open":
            self._hide()
        emit(name)

    # Drawing

    def _redraw(self):
        x, y, width, height, _radius = self._capsule
        self.queue_draw_area(x - SHADOW, y - SHADOW, width + 2 * SHADOW, height + 2 * SHADOW)

    def _on_draw(self, _widget, cr):
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        if self._capsule is None:
            return True
        elapsed = time.monotonic() - self._entered
        cr.push_group()
        self._draw_capsule(cr)
        x, y, _width, height, _radius = self._capsule
        middle = y + height / 2
        match self.state:
            case "listening":
                self._draw_bars(cr, x + 18, middle, elapsed)
                if self._label:
                    self._draw_label(cr, self._label, x + 18 + BARS_WIDTH + 12, middle)
            case "transcribing":
                self._draw_wave(cr, x + 18, middle, elapsed)
            case "inserted":
                self._draw_check(cr, x + 14 + 10, middle, elapsed)
                self._draw_label(cr, self._label, x + 14 + 20 + 6, middle)
            case "failed":
                cr.set_source_rgb(*AMBER)
                cr.arc(x + 20 + 3.5, middle, 3.5, 0, 2 * math.pi)
                cr.fill()
                self._draw_label(cr, self._label, x + 20 + 7 + 10, middle)
        self._draw_buttons(cr)
        cr.pop_group_to_source()
        fading = self.state in ("inserted", "failed") and self._animated() and self.get_screen().is_composited()
        cr.paint_with_alpha(max(0.0, 1 - max(0.0, elapsed - self._stays) / FADE_SECONDS) if fading else 1.0)
        return True

    def _draw_capsule(self, cr):
        x, y, width, height, radius = self._capsule
        if self.get_screen().is_composited():
            cr.set_source_rgba(0, 0, 0, 0.035)
            for spread in range(SHADOW - 3, 0, -2):
                capsule_path(cr, x - spread, y - spread + 2, width + 2 * spread, height + 2 * spread, radius + spread)
                cr.fill()
        capsule_path(cr, x, y, width, height, radius)
        cr.set_source_rgb(*FOREST)
        cr.fill()
        capsule_path(cr, x + 0.5, y + 0.5, width - 1, height - 1, radius - 0.5)
        cr.set_source_rgba(*LEAF, 0.22)
        cr.set_line_width(1)
        cr.stroke()

    def _draw_label(self, cr, layout, x, middle, color=CREAM):
        cr.set_source_rgb(*color)
        cr.move_to(x, round(middle - layout.get_pixel_size()[1] / 2))
        PangoCairo.show_layout(cr, layout)

    def _draw_bars(self, cr, x, middle, elapsed):
        animated = self._animated()
        for i, size in enumerate(BARS):
            level = self._level
            if animated:
                level = self._levels[abs(i - TALLEST) * RIPPLE_FRAMES] * (0.85 + 0.15 * math.sin(elapsed * 11 + i * 2.1))
            self._draw_bar(cr, x, middle, i, size * level ** 0.7)  # soft speech should show too

    def _draw_wave(self, cr, x, middle, elapsed):
        for i, size in enumerate(BARS):
            swell = 0.5 + 0.5 * math.sin(elapsed * 6 - i * 0.7) if self._animated() else 0.5
            self._draw_bar(cr, x, middle, i, size * (0.2 + 0.3 * swell), 0.4 + 0.6 * swell)

    def _draw_bar(self, cr, x, middle, i, size, alpha=1.0):
        half = max(BAR_WIDTH / 2, BAR_REACH * size)
        capsule_path(cr, x + i * BAR_STEP, middle - half, BAR_WIDTH, 2 * half, BAR_WIDTH / 2)
        cr.set_source_rgba(*LEAF, alpha)
        cr.fill()

    def _draw_check(self, cr, x, middle, elapsed):
        progress = min(1.0, elapsed / 0.25) if self._animated() else 1.0
        cr.set_source_rgb(*LEAF)
        cr.set_line_width(2.2)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        first, second = min(1.0, progress * 3), max(0.0, progress * 1.5 - 0.5)
        cr.move_to(x - 4.5, middle + 0.3)
        cr.line_to(x - 4.5 + 3.1 * first, middle + 0.3 + 3.2 * first)
        if second:
            cr.line_to(x - 1.4 + 6.2 * second, middle + 3.5 - 7 * second)
        cr.stroke()

    def _draw_buttons(self, cr):
        for name, (x, y, width, height) in self._buttons.items():
            hover = name == self._hover
            label = self._button_labels.get(name)
            if label or hover:
                capsule_path(cr, x, y, width, height, height / 2)
                cr.set_source_rgba(*LEAF, 0.32 if hover and label else 0.18)
                cr.fill()
            if label:
                self._draw_label(cr, label, x + (width - label.get_pixel_size()[0]) / 2, y + height / 2)
                continue
            cr.set_source_rgb(*(CREAM if hover else MUTED))
            cr.set_line_width(1.8)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            center_x, center_y = x + width / 2, y + height / 2
            for slope in (-1, 1):
                cr.move_to(center_x - 4, center_y - 4 * slope)
                cr.line_to(center_x + 4, center_y + 4 * slope)
            cr.stroke()


class Tray:
    def __init__(self):
        self._indicator = Indicator.Indicator.new("kivi-linux", ICON, Indicator.IndicatorCategory.APPLICATION_STATUS)
        if SOURCE_ICONS.is_dir():  # running from a checkout
            self._indicator.set_icon_theme_path(str(SOURCE_ICONS))
        self._indicator.set_title("Kivi")
        self._indicator.set_icon_full(ICON, "Kivi dictation")
        menu = Gtk.Menu()
        self._add(menu, "Open Kivi", "open")
        self._toggle = self._add(menu, "Start dictation", "toggle")
        menu.append(Gtk.SeparatorMenuItem())
        self._add(menu, "Quit", "quit")
        menu.show_all()
        self._indicator.set_menu(menu)
        self._indicator.set_status(Indicator.IndicatorStatus.ACTIVE)

    @staticmethod
    def _add(menu, label, event):
        item = Gtk.MenuItem(label=label)
        item.connect("activate", lambda _item: emit(event))
        menu.append(item)
        return item

    def show_state(self, state):
        label = "Stop dictation" if state == "listening" else "Start dictation"
        if self._toggle.get_label() != label:
            self._toggle.set_label(label)


class Helper:
    def __init__(self):
        self.pill = Pill()
        self.clipboard = Clipboard()
        self.tray = Tray()
        self._buffer = b""
        GLib.unix_fd_add_full(GLib.PRIORITY_DEFAULT, sys.stdin.fileno(),
                              GLib.IOCondition.IN | GLib.IOCondition.HUP, self._on_input)

    def _on_input(self, fd, _condition):
        data = os.read(fd, 1 << 20)
        if not data:
            Gtk.main_quit()
            return GLib.SOURCE_REMOVE
        *lines, self._buffer = (self._buffer + data).split(b"\n")
        for line in lines:
            message = parse(line)
            if message:
                self._handle(message)
        return GLib.SOURCE_CONTINUE

    def _handle(self, message):
        if "copy" in message:
            def done():
                emit("copied", id=message.get("id"))
                self.pill.copied()
            self.clipboard.copy(message["copy"], done)
        else:
            self.pill.show_state(message["state"], message.get("text"), message.get("level", 0.0),
                                 message.get("copyable", True))
            self.tray.show_state(message["state"])


def main():
    GLib.set_prgname("kivi-pill")
    helper = Helper()  # noqa: F841 - keeps the clipboard and tray alive
    emit("ready")
    Gtk.main()


if __name__ == "__main__":
    main()
