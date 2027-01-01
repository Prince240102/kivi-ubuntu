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

# The window is a fixed transparent canvas with the pill at its bottom centre. Resizing an X11 window
# together with its contents flickers, moving the contents inside it does not.
CANVAS_WIDTH, CANVAS_HEIGHT = 640, 140
SHADOW = 14
GAP = 24                    # to the edge of the screen
BUTTON = 32
INSET = 6                   # from a button to the edge of the pill
MESSAGE_WIDTH = 300

FAILED_SECONDS = 2.5
COPYABLE_SECONDS = 5        # long enough to reach the Copy button
INSERTED_SECONDS = 2.5
HOVER_SECONDS = 1.5         # a message stays at least this long after the pointer moved over it
CROSSFADE_SECONDS = 0.2
CLIPBOARD_WAIT_MS = 250

BODY = (0.055, 0.058, 0.055)
CREAM = (0.96, 0.96, 0.94)
LEAF = (0.733, 0.851, 0.529)
RED = (0.988, 0.318, 0.188)
GRAY = (0.45, 0.46, 0.44)

BARS = (0.45, 0.6, 0.8, 1.0, 0.8, 0.6, 0.45)
BAR_WIDTH, BAR_STEP, BAR_REACH = 4, 7, 14
BARS_WIDTH = BAR_STEP * (len(BARS) - 1) + BAR_WIDTH
RIPPLE_FRAMES = 2           # from one bar to the next; the voice enters in the middle and runs outwards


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


class Spring:
    """A value that moves to its target, a little beyond, and back."""

    STIFFNESS, DAMPING = 380, 30

    def __init__(self):
        self.value = self.target = self.speed = 0.0

    def jump(self, value):
        self.value, self.target, self.speed = value, value, 0.0

    def step(self, seconds):
        for _ in range(4):
            self.speed += ((self.target - self.value) * self.STIFFNESS - self.speed * self.DAMPING) * seconds / 4
            self.value += self.speed * seconds / 4
        if self.settled():
            self.jump(self.target)

    def settled(self):
        return abs(self.target - self.value) < 0.004 and abs(self.speed) < 0.05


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
        self._stepped = 0.0
        self._size = 44             # the height of a pill with one line
        self._width = Spring()
        self._height = Spring()
        self._open = Spring()       # 1: with the cancel and finish buttons, 0: with the dot
        self._live = Spring()       # 1: the dot is lit
        self._shown = Spring()
        self._controls = self._inside = False
        self._crossed = 0.0         # when the pointer came in
        self._label = None
        self._previous = None       # the state and label that are fading out
        self._buttons = {}          # name -> (x, y, width, height)
        self._hover = self._pressed = None
        self._copy_clicked = self._copied = False
        self._pointer = Pointer()

        self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
                        | Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.ENTER_NOTIFY_MASK
                        | Gdk.EventMask.LEAVE_NOTIFY_MASK)
        self.connect("draw", self._on_draw)
        self.connect("button-press-event", self._on_press)
        self.connect("button-release-event", self._on_release)
        self.connect("motion-notify-event", self._on_motion)
        self.connect("enter-notify-event", self._on_cross)
        self.connect("leave-notify-event", self._on_cross)
        self.connect("style-updated", lambda _widget: self._layout())
        for signal in ("monitors-changed", "size-changed", "composited-changed"):
            self.get_screen().connect(signal, lambda _screen: self._place())
        self.realize()

    # State

    def show_state(self, state, text=None, level=0.0, copyable=True, controls=None):
        entering = state != self.state
        if entering:
            self._previous = self.state, self._label
            self._controls = False
        if entering or state in ("inserted", "failed"):
            self._set_timer(0, None)
            self._entered = time.monotonic()
            self._levels.extendleft([0.0] * len(self._levels))
            self._pressed = None
            self._copy_clicked = self._copied = False
            self._set_hover(None)
        appearing, self.state = entering and self.state == "hidden", state
        self._copyable = copyable
        self._message = " ".join((text or "").split())
        self._level = min(level, 1.0)
        reshape = controls is not None and controls != self._controls
        if reshape:
            self._controls = controls

        if state == "hidden":
            self._close()
            return
        if state == "failed":
            self._stay(COPYABLE_SECONDS if copyable else FAILED_SECONDS)
        elif state == "inserted":
            self._stay(INSERTED_SECONDS)
        if entering or reshape or state in ("inserted", "failed"):
            if appearing and not self.get_mapped():
                for spring, value in (self._width, self._size), (self._height, self._size), (self._open, 0), \
                        (self._live, 1), (self._shown, 0):
                    spring.jump(value)
            self._layout()
        elif not self._animated():
            self._redraw()
        if appearing:
            self._place()
        self.show()
        if entering:
            self.get_window().raise_()
        self._start_ticking()

    def _close(self):
        """Shrink to a circle and fade."""
        if not self.get_mapped():
            return
        self._buttons, self._inside = {}, False
        self._shape()
        if self._animated():
            self._aim(self._size, self._size, 0, self._live.target, 0)
            self._start_ticking()
        else:
            self._stop_ticking()
            self.hide()

    def copied(self):
        """The clipboard was set; confirm it on the button if that is what asked for it."""
        if self._copy_clicked:
            self._copied = True
            self._layout()
            self._stay(1.2)

    def _stay(self, seconds):
        self._stays = time.monotonic() - self._entered + seconds
        self._set_timer(seconds, self._hide)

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

    # Animation: a tick callback runs only while something moves

    def _animated(self):
        # Without a compositor the window is cut to its final shape, so nothing can move.
        return self.get_settings().get_property("gtk-enable-animations") and self.get_screen().is_composited()

    def _springs(self):
        return self._width, self._height, self._open, self._live, self._shown

    def _aim(self, *targets):
        for spring, target in zip(self._springs(), targets):
            if self._animated():
                spring.target = target
            else:
                spring.jump(target)

    def _moving(self):
        return self._animated() and (
            self.state == "transcribing" or self._level > 0.01 or max(self._levels) > 0.01 or time.monotonic() - self._entered < 0.3
            or not all(spring.settled() for spring in self._springs()))

    def _start_ticking(self):
        if not self._tick and self._moving():
            self._stepped = time.monotonic()
            self._tick = self.add_tick_callback(self._on_tick)

    def _stop_ticking(self):
        if self._tick:
            self.remove_tick_callback(self._tick)
            self._tick = 0

    def _on_tick(self, _widget, _clock):
        now = time.monotonic()
        for spring in self._springs():
            spring.step(min(now - self._stepped, 0.04))
        self._stepped = now
        # Follow every syllable: up almost at once, down within a few frames.
        shown = self._levels[0]
        self._levels.appendleft(shown + (self._level - shown) * (0.7 if self._level > shown else 0.25))
        if self.state == "hidden" and self._shown.value < 0.02:
            self._tick = 0
            self.hide()
            return GLib.SOURCE_REMOVE
        moving = self._moving()
        if not moving:
            self._tick = 0
        self._redraw()
        return moving

    # Geometry

    def _layout(self):
        """Measure the current state, aim the springs at it, and shape the window to where they will settle."""
        if self.state == "hidden":
            return
        size = self._size = height = max(44, self.create_pango_layout("Kivi").get_pixel_size()[1] + 20)
        self._buttons, self._label = {}, None
        opened = self.state == "listening" and (self._controls or self._inside)
        if self.state in ("listening", "transcribing"):
            width = BARS_WIDTH + (2 * (INSET + BUTTON + 14) if opened else 24 + 8 + 18 + 24)
        else:
            self._label = self.create_pango_layout(self._message or "Something went wrong")
            self._label.set_width(MESSAGE_WIDTH * Pango.SCALE)
            self._label.set_height(-2 if self.state == "failed" else -1)
            self._label.set_wrap(Pango.WrapMode.WORD_CHAR)
            self._label.set_ellipsize(Pango.EllipsizeMode.END)
            text_width, text_height = self._label.get_pixel_size()
            width = 20 + 8 + 14 + text_width + (10 + BUTTON + INSET if self._copyable else 22)
            height = max(height, text_height + 20)
        width += width % 2
        left, right = (CANVAS_WIDTH - width) // 2, (CANVAS_WIDTH + width) // 2
        top = CANVAS_HEIGHT - SHADOW - height // 2 - BUTTON // 2
        if opened:
            self._buttons["cancel"] = left + INSET, top, BUTTON, BUTTON
            self._buttons["finish"] = right - INSET - BUTTON, top, BUTTON, BUTTON
        elif self._label and self._copyable:
            self._buttons["copy"] = right - INSET - BUTTON, top, BUTTON, BUTTON
        self._aim(width, height, opened, self.state in ("listening", "failed"), 1)
        self._shape()
        self.queue_draw()
        self._start_ticking()

    def _piece(self, width, height):
        return ((CANVAS_WIDTH - width) / 2, CANVAS_HEIGHT - SHADOW - height, width, height,
                min(height / 2, self._size / 2))

    def _shape(self):
        surface = cairo.ImageSurface(cairo.FORMAT_A1, CANVAS_WIDTH, CANVAS_HEIGHT)
        cr = cairo.Context(surface)
        if self.state != "hidden":
            capsule_path(cr, *self._piece(self._width.target, self._height.target))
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
        # Only the capsule receives clicks, and the rest of a message leads to the window.
        return "open" if self.state in ("inserted", "failed") else None

    def _on_cross(self, _widget, event):
        if event.mode != Gdk.CrossingMode.NORMAL:
            return
        self._inside = event.type == Gdk.EventType.ENTER_NOTIFY
        self._set_hover(self._button_at(event) if self._inside else None)
        if self._inside:
            self._crossed = time.monotonic()
        if self.state == "listening":
            self._layout()

    def _on_motion(self, _widget, event):
        self._set_hover(self._button_at(event))
        if self.state in ("inserted", "failed"):  # someone is on the way to the button; a resting pointer does not count
            self._stay(max(HOVER_SECONDS, self._entered + self._stays - time.monotonic()))

    def _set_hover(self, name):
        if name != self._hover:
            self._hover = name
            self.get_window().set_cursor(Gdk.Cursor.new_from_name(self.get_display(), "pointer") if name else None)
            self._redraw()

    def _on_press(self, _widget, event):
        if event.button == 1 and event.type == Gdk.EventType.BUTTON_PRESS:
            # A click on the way in must not hit a button that is only just appearing.
            surprise = self.state == "listening" and not self._controls and time.monotonic() - self._crossed < 0.25
            self._pressed = None if surprise else self._button_at(event)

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
        half = math.ceil(max(self._width.value, self._width.target) / 2) + SHADOW + 12
        height = math.ceil(max(self._height.value, self._height.target)) + 2 * SHADOW + 6
        self.queue_draw_area(CANVAS_WIDTH // 2 - half, CANVAS_HEIGHT - height, 2 * half, height)

    def _on_draw(self, _widget, cr):
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        elapsed = time.monotonic() - self._entered
        cr.push_group()
        capsule = x, y, width, height, _radius = self._piece(max(self._width.value, 1), max(self._height.value, 1))
        middle = y + height / 2
        self._draw_capsule(cr, capsule)
        capsule_path(cr, *capsule)
        cr.clip()
        opened = min(1.0, max(0.0, self._open.value))
        if opened < 1:
            live = min(1.0, max(0.0, self._live.value))
            cr.set_source_rgba(*(a + (b - a) * live for a, b in zip(GRAY, RED)), 1 - opened)
            cr.arc(x + (24 if self._label is None else 20) + 4, middle, 4, 0, 2 * math.pi)
            cr.fill()
        if opened:
            self._draw_button(cr, "cancel", x + INSET + BUTTON / 2, middle, opened)
            self._draw_button(cr, "finish", x + width - INSET - BUTTON / 2, middle, opened)
        fade = min(1.0, elapsed / CROSSFADE_SECONDS) if self._animated() else 1.0
        if fade < 1 and self._previous:
            self._draw_contents(cr, *self._previous, capsule, opened, elapsed, max(0.0, 1 - 2 * fade))
        # A pill that goes away keeps what it showed.
        state, label = self._previous if self.state == "hidden" and self._previous else (self.state, self._label)
        self._draw_contents(cr, state, label, capsule, opened, elapsed, fade)
        cr.pop_group_to_source()
        cr.paint_with_alpha(min(1.0, max(0.0, self._shown.value)))
        return True

    def _draw_contents(self, cr, state, label, capsule, opened, elapsed, alpha):
        x, y, width, height, _radius = capsule
        middle = y + height / 2
        cr.push_group()
        if state in ("listening", "transcribing"):
            left = x + 24 + 8 + 18
            left += (x + (width - BARS_WIDTH) / 2 - left) * opened
            self._draw_bars(cr, left, middle, elapsed, state == "transcribing")
        elif label and state != "hidden":
            self._draw_label(cr, label, x + 20 + 8 + 14, middle)
            if "copy" in self._buttons:
                self._draw_button(cr, "copy", x + width - INSET - BUTTON / 2, middle, 1)
        cr.pop_group_to_source()
        cr.paint_with_alpha(alpha)

    def _draw_capsule(self, cr, capsule):
        x, y, width, height, radius = capsule
        if self.get_screen().is_composited():
            cr.set_source_rgba(0, 0, 0, 0.03)
            for spread in range(SHADOW - 4, 0, -2):
                capsule_path(cr, x - spread, y - spread + 2, width + 2 * spread, height + 2 * spread, radius + spread)
                cr.fill()
        capsule_path(cr, *capsule)
        cr.set_source_rgb(*BODY)
        cr.fill()
        capsule_path(cr, x + 0.5, y + 0.5, width - 1, height - 1, radius - 0.5)
        cr.set_source_rgba(1, 1, 1, 0.13)
        cr.set_line_width(1)
        cr.stroke()

    def _draw_button(self, cr, name, x, middle, shown):
        """`shown` from 0 to 1: the button grows as it appears."""
        cr.push_group()
        cr.translate(x, middle)
        cr.scale(0.5 + 0.5 * shown, 0.5 + 0.5 * shown)
        cr.arc(0, 0, BUTTON / 2, 0, 2 * math.pi)
        hover = name == self._hover
        if name == "finish":
            cr.set_source_rgb(*((0.82, 0.91, 0.67) if hover else LEAF))
        else:
            cr.set_source_rgba(1, 1, 1, 0.26 if hover else 0.15)
        cr.fill()
        cr.set_source_rgb(*(BODY if name == "finish" else CREAM))
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.set_line_width(2)
        if name == "cancel":
            for slope in (-1, 1):
                cr.move_to(-4.5, -4.5 * slope)
                cr.line_to(4.5, 4.5 * slope)
        elif name == "finish" or self._copied:
            cr.move_to(-5.5, 0.5)
            cr.line_to(-1.8, 4.5)
            cr.line_to(5.5, -4.5)
        else:
            cr.set_line_width(1.6)
            capsule_path(cr, -1.8, -1.8, 8, 8, 2)
            cr.new_sub_path()
            cr.move_to(-4, 2)
            cr.curve_to(-5.6, 2, -6.2, 1.4, -6.2, 0)
            cr.line_to(-6.2, -4)
            cr.curve_to(-6.2, -5.6, -5.6, -6.2, -4, -6.2)
            cr.line_to(0, -6.2)
            cr.curve_to(1.4, -6.2, 2, -5.6, 2, -4)
        cr.stroke()
        cr.pop_group_to_source()
        cr.paint_with_alpha(shown)

    def _draw_label(self, cr, layout, x, middle):
        cr.set_source_rgb(*CREAM)
        cr.move_to(round(x), round(middle - layout.get_pixel_size()[1] / 2))
        PangoCairo.show_layout(cr, layout)

    def _draw_bars(self, cr, x, middle, elapsed, waiting):
        animated = self._animated()
        cr.set_source_rgb(*LEAF)
        for i, size in enumerate(BARS):
            if waiting:  # a wave runs through
                swell = 0.5 + 0.5 * math.sin(elapsed * 7 - i * 0.9) if animated else 0.5
                part = 0.12 + 0.5 * swell
            else:
                level = self._level
                if animated:
                    level = self._levels[abs(i - len(BARS) // 2) * RIPPLE_FRAMES]
                    level *= 0.85 + 0.15 * math.sin(elapsed * 11 + i * 2.1)
                part = size * (0.3 + 0.7 * level ** 0.7)  # soft speech should show too
            half = max(BAR_WIDTH / 2, BAR_REACH * part)
            capsule_path(cr, x + i * BAR_STEP, middle - half, BAR_WIDTH, 2 * half, BAR_WIDTH / 2)
            cr.fill()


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
                                 message.get("copyable", True), message.get("controls"))
            self.tray.show_state(message["state"])


def main():
    GLib.set_prgname("kivi-pill")
    helper = Helper()  # noqa: F841 - keeps the clipboard and tray alive
    emit("ready")
    Gtk.main()


if __name__ == "__main__":
    main()
