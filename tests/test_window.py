"""Drives the real window on a private X display, with a fake service and controller.

Set KIVI_SHOTS to a folder to also save screenshots there.
"""

import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from concurrent.futures import Future
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as Object
from unittest import mock

LONG = "This is a long dictation that goes on for quite a while to see how the row behaves. " * 9
HINDI = "नमस्ते, कल सुबह दस बजे की मीटिंग के बारे में बात करनी है। कृपया सभी दस्तावेज़ साथ लेकर आइए।"
# GTK draws a frame of this width when the screen has no compositor.
FRAME = 5
ACCOUNT = Object(email="asha@example.com", name="Asha", user_id="u1")


def setUpModule():
    """Everything that could reach the user's desktop is replaced before GTK is imported."""
    global Adw, Gdk, Gio, GLib, Gtk, MainWindow, Settings, Store, app, xvfb
    home = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(home.cleanup)
    read, write = os.pipe()
    xvfb = subprocess.Popen(["Xvfb", "-displayfd", str(write), "-screen", "0", "900x760x24", "-nolisten", "tcp"],
                            pass_fds=[write], stderr=subprocess.DEVNULL)
    unittest.addModuleCleanup(xvfb.wait)
    unittest.addModuleCleanup(xvfb.terminate)
    os.close(write)
    with os.fdopen(read) as pipe:
        display = pipe.readline().strip()
    environment = mock.patch.dict(os.environ, {
        "DISPLAY": f":{display}", "GDK_BACKEND": "x11", "GSK_RENDERER": "cairo", "HOME": home.name,
        "XDG_DATA_HOME": f"{home.name}/data", "XDG_CONFIG_HOME": f"{home.name}/config",
        "XDG_CACHE_HOME": f"{home.name}/cache", "XDG_RUNTIME_DIR": home.name,
        "GSETTINGS_BACKEND": "memory", "DBUS_SESSION_BUS_ADDRESS": "disabled:", "GTK_A11Y": "none"})
    environment.start()
    unittest.addModuleCleanup(environment.stop)
    os.environ.pop("WAYLAND_DISPLAY", None)

    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gdk, Gio, GLib, Gtk
    from kivi.store import Settings, Store
    from kivi.window import MainWindow
    app = Adw.Application(application_id="io.github.kivi_linux.Test", flags=Gio.ApplicationFlags.NON_UNIQUE)
    app.register()
    app.add_action(Gio.SimpleAction(name="quit"))


def privacy(zdr=False, enforced_by_org=False, retention_off=True):
    return Object(zdr=zdr, enforced_by_org=enforced_by_org, retention_off=retention_off)


def pump(until=None, seconds=5.0):
    context = GLib.MainContext.default()
    end = time.monotonic() + (seconds if until else 0.35)
    while time.monotonic() < end:
        while context.pending():
            context.iteration(False)
        if until and until():
            return
        time.sleep(0.003)
    if until:
        raise AssertionError("timed out")


class ServiceError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


class FakeService:
    """Each call returns a future that the test resolves."""

    def __init__(self, account):
        self.account = account
        self.calls = []

    def __getattr__(self, name):
        def call(*args):
            future = Future()
            self.calls.append((name, args, future))
            return future
        return call

    def named(self, name):
        return [(args, future) for called, args, future in self.calls if called == name]

    def last(self, name):
        return self.named(name)[-1]


class FakeController:
    def __init__(self):
        self.toggled = self.applied = 0
        self.copied, self.retried = [], []
        self.copy_works = True
        self.captured = None

    def toggle(self):
        self.toggled += 1

    def copy(self, text, done=None):
        self.copied.append(text)
        done(self.copy_works)

    def retry(self, id):
        self.retried.append(id)

    def apply_settings(self):
        self.applied += 1

    def capture_chord(self, callback):
        self.captured = callback

    def cancel_capture(self):
        self.capture_cancelled = True


class WindowCase(unittest.TestCase):
    def open(self, account=ACCOUNT, fill=False, width=560):
        Path(os.environ["XDG_CONFIG_HOME"], "kivi/settings.json").unlink(missing_ok=True)
        self.store = Store()
        self.addCleanup(self.store.close)
        self.store.clear()
        if fill:
            self.fill()
        self.settings = Settings()
        self.service = FakeService(account)
        self.controller = FakeController()
        audio = types.ModuleType("kivi.audio")
        audio.Recorder = Object(devices=lambda: [Object(id="usb", name="USB Microphone", default=True),
                                                 Object(id="web", name="Webcam", default=False)])
        patch = mock.patch.dict(sys.modules, {"kivi.audio": audio})
        patch.start()
        self.addCleanup(patch.stop)
        self.window = MainWindow(app, self.store, self.settings, self.service, self.controller)
        self.window.set_default_size(width + 2 * FRAME, 680 + 2 * FRAME)
        self.addCleanup(self.window.destroy)
        self.toasts = []
        self.window.toast = lambda text, show=self.window.toast: (self.toasts.append(text), show(text))
        self.opened = []
        self.window.open_url = self.opened.append
        self.window.present()
        pump(self.window.get_mapped)
        self.history = self.window.history
        return self.window

    def fill(self):
        audio = Path(os.environ["XDG_DATA_HOME"], "kivi/failed.wav")
        audio.touch()
        now = datetime.now().replace(hour=12)
        self.ids = {}
        for name, days, text, extra in (
                ("old", 400, "A note from last year", {}),
                ("hindi", 3, HINDI, {}),
                ("tamil", 1, "நாளை மாலை சந்திப்போம்", {}),
                ("long", 1, LONG, {}),
                ("failed", 0, "Please send the", dict(status="failed", audio=str(audio),
                                                      error="You’re offline. Check your connection and retry.")),
                ("silent", 0, "", dict(status="failed", error="The server took too long to answer.")),
                ("copied", 0, "Lunch at one?", dict(status="copied")),
                ("newest", 0, "Can we move the review to Thursday afternoon?", {})):
            self.ids[name] = self.store.add(text, **extra)
            self.store.update(self.ids[name], created=(now - timedelta(days=days)).timestamp())

    def shot(self, name):
        folder = os.environ.get("KIVI_SHOTS")
        if not folder:
            return
        for style, scheme in ("light", Adw.ColorScheme.FORCE_LIGHT), ("dark", Adw.ColorScheme.FORCE_DARK):
            Adw.StyleManager.get_default().set_color_scheme(scheme)
            pump()
            pump()
            size = f"{self.window.get_width()}x{self.window.get_height()}+{FRAME}+{FRAME}"
            subprocess.run(["import", "-window", "root", "-crop", size, "+repage", f"{folder}/{name}-{style}.png"],
                           check=True, timeout=20)
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.DEFAULT)

    def scroll_down(self, widget):
        if isinstance(widget, Gtk.ScrolledWindow) and widget.get_mapped():
            position = widget.get_vadjustment()
            position.set_value(position.get_upper())
        child = widget.get_first_child()
        while child:
            self.scroll_down(child)
            child = child.get_next_sibling()

    def page(self):
        return self.window.pages.get_visible_child_name()

    def shown(self):
        rows, row = [], self.history.list.get_row_at_index(0)
        while row:
            rows.append(row)
            row = self.history.list.get_row_at_index(len(rows))
        return rows

    def row(self, name):
        return self.history.rows[self.ids[name]]

    def preferences(self, **options):
        self.open(**options)
        self.window.activate_action("win.preferences")
        pump()
        return self.window._preferences


class SignInTest(WindowCase):
    def signed_out(self, **options):
        self.open(account=None, **options)
        self.assertEqual(self.page(), "loading")
        self.service.last("restore")[1].set_result(None)
        pump(lambda: self.page() == "sign-in")
        return self.window.sign_in

    def test_restored_account_skips_sign_in(self):
        self.open(account=None)
        self.service.account = ACCOUNT
        self.service.last("restore")[1].set_result(ACCOUNT)
        pump(lambda: self.page() == "history")

    def test_restore_failure_is_explained(self):
        self.open(account=None)
        self.service.last("restore")[1].set_exception(ServiceError("offline", "You’re offline."))
        pump(lambda: self.page() == "sign-in")
        self.assertEqual(self.window.sign_in.error.get_label(), "You’re offline.")

    def test_password(self):
        page = self.signed_out()
        self.shot("sign-in")
        self.assertFalse(page.submit.get_sensitive())
        page.email.set_text(" asha@example.com ")
        self.assertFalse(page.submit.get_sensitive())
        page.password.set_text("wrong")
        page.submit.emit("clicked")
        args, future = self.service.last("sign_in_password")
        self.assertEqual(args, ("asha@example.com", "wrong"))
        self.assertTrue(page.progress.get_visible())
        self.assertFalse(page.steps.get_sensitive())
        self.shot("sign-in-progress")
        future.set_exception(ServiceError("rejected", "The email or password is wrong."))
        pump(page.error.get_visible)
        self.assertEqual(page.error.get_label(), "The email or password is wrong.")
        self.assertTrue(page.steps.get_sensitive())
        self.assertFalse(page.progress.get_visible())
        self.assertEqual(page.email.get_text(), " asha@example.com ")
        self.shot("sign-in-error")

        page.submit.emit("clicked")
        self.assertFalse(page.error.get_visible())
        self.service.account = ACCOUNT
        self.service.last("sign_in_password")[1].set_result(ACCOUNT)
        pump(lambda: self.page() == "history")
        self.assertEqual(page.password.get_text(), "")
        self.assertTrue(page.steps.get_sensitive())

    def test_email_code(self):
        page = self.signed_out()
        page.email.set_text("asha@example.com")
        page.request.emit("clicked")
        self.service.last("request_code")[1].set_result(None)
        pump(lambda: page.steps.get_visible_child_name() == "code")
        self.shot("sign-in-code")
        page.code.set_text(" 123456 ")
        page.confirm.emit("clicked")
        args, future = self.service.last("submit_code")
        self.assertEqual(args, ("123456",))
        future.set_exception(ServiceError("rejected", "That code is wrong."))
        pump(page.error.get_visible)
        self.assertEqual(page.steps.get_visible_child_name(), "code")
        page.back.emit("clicked")
        self.assertEqual(page.steps.get_visible_child_name(), "start")
        self.assertFalse(page.error.get_visible())

    def test_google_and_cancel(self):
        page = self.signed_out()
        page.google.emit("clicked")
        args, future = self.service.last("sign_in_google")
        args[0]("https://login.example/")
        pump(lambda: self.opened)
        self.assertEqual(self.opened, ["https://login.example/"])
        page.cancel()
        pump()
        self.assertTrue(future.cancelled())
        self.assertFalse(page.error.get_visible())
        self.assertTrue(page.steps.get_sensitive())

    def test_late_results_are_ignored(self):
        page = self.signed_out()
        page.google.emit("clicked")
        future = self.service.last("sign_in_google")[1]
        future.set_running_or_notify_cancel()
        self.window.close()
        future.set_exception(ServiceError("rejected", "Too late"))
        pump()
        self.assertFalse(page.error.get_visible())


class HistoryTest(WindowCase):
    def test_history(self):
        self.open(fill=True)
        self.assertEqual([row.take.id for row in self.shown()], sorted(self.ids.values(), reverse=True))
        days = [row.get_header().get_label() for row in self.shown() if row.get_header()]
        self.assertEqual(days[:2], ["Today", "Yesterday"])
        self.assertEqual(len(days), 4)
        visible = {name: self.row(name).status_box.get_visible() for name in self.ids}
        self.assertEqual([name for name, on in visible.items() if on], ["failed", "silent", "copied"])
        self.assertEqual([name for name in self.ids if self.row(name).retry.get_visible()], ["failed"])
        self.assertFalse(self.row("silent").copy.get_visible())
        self.scroll_down(self.window)
        self.shot("history-end")

    def test_narrow(self):
        self.open(fill=True, width=360)
        self.assertEqual(self.window.get_width(), 360)

    def test_long_text_expands(self):
        self.open(fill=True)
        row = self.row("long")
        pump(row.expand.get_visible)
        self.assertFalse(self.row("newest").expand.get_visible())
        self.assertTrue(row.text.get_selectable())
        pump()
        height = row.get_height()
        row.expand.emit("clicked")
        pump(lambda: row.get_height() > height)
        self.shot("history-expanded")
        self.window.refresh()
        pump()
        self.assertGreater(row.get_height(), height)
        self.assertEqual(row.expand.get_label(), "Show less")
        row.expand.emit("clicked")
        pump(lambda: row.get_height() == height)
        self.assertTrue(row.expand.get_visible())

    def test_copy(self):
        self.open(fill=True)
        self.row("hindi").copy.emit("clicked")
        self.assertEqual(self.controller.copied, [HINDI])
        self.assertEqual(self.toasts, ["Copied"])
        self.shot("history-toast")
        self.controller.copy_works = False
        self.row("long").copy.emit("clicked")
        self.assertEqual(self.toasts[-1], "Couldn’t copy the text")

    def test_search(self):
        self.open(fill=True)
        for query, names in ("REVIEW", ["newest"]), ("मीटिंग", ["hindi"]), ("சந்தி", ["tamil"]), ("zzz", []):
            self.history.search.set_text(query)
            pump(lambda: [row.take.id for row in self.shown()] == [self.ids[name] for name in names])
        self.assertEqual(self.history.views.get_visible_child_name(), "no-results")
        self.shot("history-no-results")
        self.history.search.emit("stop-search")
        pump(lambda: len(self.shown()) == len(self.ids))

    def test_retry(self):
        self.open(fill=True)
        row = self.row("failed")
        row.retry.emit("clicked")
        self.assertEqual(self.controller.retried, [self.ids["failed"]])
        self.assertFalse(row.retry.get_sensitive())
        self.store.update(self.ids["failed"], error="Still offline")
        self.window.refresh()
        self.assertTrue(row.retry.get_sensitive())
        self.assertEqual(row.status.get_label(), "Still offline")
        self.store.update(self.ids["failed"], text="Please send the file", status="inserted", error=None, audio=None)
        self.window.refresh()
        self.assertEqual(row.text.get_label(), "Please send the file")
        self.assertFalse(row.retry.get_visible() or row.status_box.get_visible())

    def test_delete(self):
        self.open(fill=True)
        audio = Path(self.store.get(self.ids["failed"]).audio)
        self.row("failed").activate_action("take.delete")
        self.assertNotIn(self.ids["failed"], [row.take.id for row in self.shown()])
        self.assertFalse(audio.exists())

    def test_live_update_and_empty_state(self):
        self.open()
        self.assertEqual(self.history.views.get_visible_child_name(), "empty")
        self.assertEqual(self.history.empty.get_title(), "Hold Ctrl + Super and speak")
        self.shot("history-empty")
        self.store.add("first")
        self.window.refresh()
        self.store.add("second")
        self.window.refresh()
        self.assertEqual([row.take.text for row in self.shown()], ["second", "first"])
        self.assertEqual(self.history.views.get_visible_child_name(), "list")

    def test_older_rows_load_while_scrolling(self):
        self.open()
        for n in range(170):
            self.store.add(f"take {n}")
        self.window.refresh()
        pump()
        self.assertEqual(len(self.shown()), 50)
        position = self.history.scroller.get_vadjustment()
        for count in 100, 150, 170:
            position.set_value(position.get_upper())
            pump(lambda: len(self.shown()) == count)
        self.assertEqual([row.take.text for row in self.shown()], [f"take {n}" for n in reversed(range(170))])
        scrolled = position.get_value()
        self.window.refresh()
        pump()
        self.assertEqual((len(self.shown()), position.get_value()), (170, scrolled))

    def usage(self, **values):
        self.service.last("usage")[1].set_result(Object(**{"plan": "Free", **values}))
        strip = self.history.usage
        pump(strip.get_visible)
        pump()
        return strip.words.get_label(), strip.period.get_label(), strip.left.get_label()

    def test_weekly_words(self):
        self.open(fill=True)
        self.assertFalse(self.history.usage.get_visible())
        self.assertEqual(self.usage(words=1240, week_words=1240, limit=2000, period="week"),
                         ("1,240", "words this week", "760 of 2,000 left"))
        self.assertAlmostEqual(self.history.usage.bar.get_fraction(), 0.62)
        self.shot("history")
        self.window.set_default_size(360 + 2 * FRAME, 680)
        pump()
        self.shot("history-360")
        self.window.refresh()
        self.window.refresh()
        pump(lambda: len(self.service.named("usage")) == 2)
        self.assertEqual(self.usage(words=2004, week_words=2004, limit=2000, period="week")[2], "0 of 2,000 left")
        self.assertTrue(self.history.usage.bar.has_css_class("high"))

    def test_words_with_other_limits(self):
        for values, texts in (
                (dict(words=900, week_words=1, limit=5000, period="month"),
                 ("1", "word this week", "4,100 of 5,000 left this month")),
                (dict(words=900, week_words=None, limit=5000, period="month"),
                 ("900", "words this month", "4,100 of 5,000 left")),
                (dict(words=900, week_words=80, limit=None, period="month"),
                 ("80", "words this week", "No word limit"))):
            self.open()
            self.assertEqual(self.usage(**values), texts)
            self.assertEqual(self.history.usage.bar.get_visible(), values["limit"] is not None)

    def test_unknown_usage_is_not_shown(self):
        self.open()
        self.service.last("usage")[1].set_exception(ServiceError("offline", "You’re offline."))
        pump()
        self.assertFalse(self.history.usage.get_visible())

    def test_keyboard(self):
        self.open(fill=True)
        surface = self.window.get_surface()

        def keys(*names):
            subprocess.run(["xdotool", "key", "--delay", "40", *names], check=True, timeout=10)
            pump()

        from gi.repository import GdkX11  # noqa: F401
        subprocess.run(["xdotool", "windowfocus", "--sync", str(surface.get_xid())], check=True, timeout=10)
        pump(self.window.is_active)
        keys("ctrl+f")
        self.assertTrue(self.window.get_focus().is_ancestor(self.history.search))
        keys("l", "u", "n", "c", "h")
        pump(lambda: len(self.shown()) == 1)
        reached = []
        for _ in range(8):
            keys("Tab")
            reached.append(self.window.get_focus())
        copy = self.row("copied").copy
        self.assertIn(copy, reached)
        copy.grab_focus()
        keys("Return")
        self.assertEqual(self.controller.copied, ["Lunch at one?"])
        keys("ctrl+f", "Escape")
        pump(lambda: len(self.shown()) == len(self.ids))
        keys("ctrl+comma")
        dialog = self.window._preferences
        self.assertIsNotNone(dialog)
        dialog.change.emit("clicked")
        keys("space", "Return")
        self.assertIsNotNone(dialog._capture)
        keys("Escape")
        self.assertIsNone(dialog._capture)
        self.assertIsNotNone(self.window._preferences)
        keys("Escape")
        pump(lambda: self.window._preferences is None)


class PreferencesTest(WindowCase):
    def test_preferences(self):
        dialog = self.preferences(fill=True)
        self.shot("preferences-loading")
        self.service.last("privacy")[1].set_result(privacy(zdr=True, enforced_by_org=False))
        self.service.last("usage")[1].set_result(Object(words=12345, limit=20000, plan="Free", period="month"))
        pump(lambda: "Active, confirmed by Kivi." in dialog.zdr.get_subtitle())
        self.assertEqual(dialog.plan.get_title(), "Free plan")
        self.assertEqual(dialog.plan.get_subtitle(), "12,345 of 20,000 words used this month")
        self.assertEqual(dialog.email.get_title(), "asha@example.com")
        self.shot("preferences")
        self.scroll_down(dialog)
        self.shot("preferences-end")
        dialog.website.activate()
        self.assertEqual(self.opened, ["https://heykivi.ai"])

    def test_narrow_preferences(self):
        dialog = self.preferences(width=360)
        self.service.last("privacy")[1].set_result(privacy(zdr=True, enforced_by_org=False))
        self.service.last("usage")[1].set_exception(ServiceError("offline", "You’re offline."))
        pump(lambda: "Couldn’t" in dialog.plan.get_subtitle())
        self.shot("preferences-360")

    def test_zdr_change_and_failure(self):
        dialog = self.preferences()
        loading = self.service.last("privacy")[1]
        self.assertTrue(dialog.zdr.get_active())
        dialog.zdr.set_active(False)
        self.assertFalse(dialog.zdr.get_sensitive())
        self.assertTrue(self.settings.zdr)
        args, future = self.service.last("set_zdr")
        self.assertEqual(args, (False,))
        loading.set_result(privacy(zdr=True))
        pump()
        self.assertIn("Changing…", dialog.zdr.get_subtitle())
        future.set_exception(ServiceError("server", "Kivi didn’t accept the change."))
        pump(dialog.zdr.get_sensitive)
        self.assertTrue(dialog.zdr.get_active() and self.settings.zdr)
        self.assertIn("Couldn’t confirm", dialog.zdr.get_subtitle())
        self.assertEqual(len(self.service.named("set_zdr")), 1)
        self.shot("preferences-zdr-failed")

        # An answer that doesn't show the change counts as a failure too.
        dialog.zdr.set_active(False)
        self.service.last("set_zdr")[1].set_result(privacy(retention_off=True))
        pump(dialog.zdr.get_sensitive)
        self.assertTrue(dialog.zdr.get_active() and self.settings.zdr)

        dialog.zdr.set_active(False)
        self.service.last("set_zdr")[1].set_result(privacy(retention_off=False))
        pump(dialog.zdr.get_sensitive)
        self.assertFalse(dialog.zdr.get_active() or self.settings.zdr or Settings().zdr)
        self.assertIn("Retention is on for your account.", dialog.zdr.get_subtitle())

        dialog.zdr.set_active(True)
        self.service.last("set_zdr")[1].set_result(privacy(zdr=False, retention_off=True))
        pump(dialog.zdr.get_sensitive)
        self.assertTrue(dialog.zdr.get_active() and Settings().zdr)
        self.assertIn("Sent as incognito. Retention is off for your account.", dialog.zdr.get_subtitle())
        self.shot("preferences-zdr-retention-off")

    def test_zdr_set_by_organization(self):
        dialog = self.preferences()
        self.service.last("privacy")[1].set_result(privacy(zdr=True, enforced_by_org=True))
        pump(lambda: "Set by your organization" in dialog.zdr.get_subtitle())
        self.assertTrue(dialog.zdr.get_active())
        self.assertFalse(dialog.zdr.get_sensitive())
        self.shot("preferences-zdr-organization")

    def test_zdr_not_confirmed(self):
        for retention_off in False, None:
            dialog = self.preferences()
            self.service.last("privacy")[1].set_result(privacy(zdr=None, retention_off=retention_off))
            pump(lambda: "Couldn’t confirm that retention is off" in dialog.zdr.get_subtitle())
            self.assertTrue(dialog.zdr.get_active() and dialog.zdr.get_sensitive())

    def test_weekly_usage(self):
        dialog = self.preferences()
        self.service.last("usage")[1].set_result(Object(words=1200, limit=None, plan="Pro", period="week"))
        pump(lambda: dialog.plan.get_subtitle() == "1,200 words used this week")

    def test_shortcut(self):
        dialog = self.preferences()
        dialog.change.emit("clicked")
        self.shot("preferences-capture")
        dialog.change.emit("clicked")
        self.assertTrue(self.controller.capture_cancelled)
        self.controller.captured("ctrl+alt")    # was already on its way
        self.assertEqual(self.settings.chord, "ctrl+super")
        dialog.change.emit("clicked")
        self.controller.captured("right_alt")
        self.assertEqual((Settings().chord, self.controller.applied), ("right_alt", 1))
        self.assertEqual(dialog.chord.get_label(), "Right Alt")
        self.assertEqual(self.history.empty.get_title(), "Hold Right Alt and speak")

    def test_microphone_and_switches(self):
        dialog = self.preferences()
        pump(lambda: dialog.microphone.get_model().get_n_items() == 3)
        self.assertEqual(self.controller.applied, 0)
        dialog.microphone.set_selected(2)
        dialog.sounds.set_active(False)
        dialog.autostart.set_active(True)
        saved = Settings()
        self.assertEqual((saved.microphone, saved.sounds, saved.autostart), ("web", False, True))
        self.assertEqual(self.controller.applied, 3)

    def test_unplugged_microphone_is_kept(self):
        self.open()
        self.settings.microphone = "gone"
        self.window.open_preferences()
        dialog = self.window._preferences
        pump(lambda: dialog.microphone.get_model().get_n_items() == 4)
        self.assertEqual(dialog.microphone.get_selected(), 3)
        self.assertEqual(self.settings.microphone, "gone")

    def test_clear_history(self):
        dialog = self.preferences(fill=True)
        dialog._confirm_clear(None)
        pump()
        self.shot("clear-history")
        dialog.clear_dialog.emit("response::cancel", "cancel")
        self.assertEqual(len(self.store.list()), len(self.ids))
        dialog.clear_dialog.emit("response::clear", "clear")
        self.assertEqual((self.store.list(), self.shown()), ([], []))

    def test_sign_out(self):
        dialog = self.preferences()
        usage = self.service.last("usage")[1]
        dialog.sign_out.emit("clicked")
        self.service.account = None
        self.service.last("sign_out")[1].set_result(None)
        pump(lambda: self.page() == "sign-in" and self.window._preferences is None)
        subtitle = dialog.plan.get_subtitle()
        usage.set_result(Object(words=1, limit=None, plan="Pro", period="month"))
        pump()
        self.assertEqual(dialog.plan.get_subtitle(), subtitle)


if __name__ == "__main__":
    unittest.main()
