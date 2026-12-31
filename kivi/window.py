"""The main window: sign-in, history and preferences."""

import functools
import threading
from datetime import datetime, timedelta
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango  # noqa: E402

PAGE = 50
LINES = 4
WEBSITE = "https://heykivi.ai"
USAGE_DELAY_MS = 1500       # after a dictation, until the server has surely counted it

LIGHT = {"page": "#fafafa", "side": "#f3f3f3", "raised": "#ffffff", "fill": "#eeeeee", "hairline": "#e4e4e5",
         "ink": "#06070e", "ink2": "#636368", "accent_text": "#254922", "danger": "#c64129"}
DARK = {"page": "#0a0a0a", "side": "#191919", "raised": "#1f1f1f", "fill": "#262626", "hairline": "#242424",
        "ink": "#f5f5f5", "ink2": "#b3b3b3", "accent_text": "#bbd987", "danger": "#fc5130"}


@functools.cache
def install_style(display):
    colors = Gtk.CssProvider()

    def follow(manager, _property=None):
        palette = DARK if manager.get_dark() else LIGHT
        colors.load_from_string("".join(f"@define-color kivi_{name} {value};" for name, value in palette.items()))

    follow(Adw.StyleManager.get_default())
    Adw.StyleManager.get_default().connect("notify::dark", follow)
    style = Gtk.CssProvider()
    style.load_from_path(str(Path(__file__).with_name("style.css")))
    for provider in colors, style:
        Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)


def chord_label(chord):
    return " + ".join(key.replace("_", " ").title() for key in chord.split("+"))


def day_label(created):
    day, today = datetime.fromtimestamp(created).date(), datetime.now().date()
    if day == today:
        return "Today"
    if day == today - timedelta(days=1):
        return "Yesterday"
    return f"{day:%A}, {day.day} {day:%B}" + (f" {day.year}" if day.year != today.year else "")


def time_label(created):
    twelve = Gio.Settings.new("org.gnome.desktop.interface").get_string("clock-format") == "12h"
    return datetime.fromtimestamp(created).strftime("%-I:%M %p" if twelve else "%H:%M")


def error_text(error):
    return getattr(error, "message", None) or "Something went wrong. Try again."


def name_widget(widget, label):
    widget.update_property([Gtk.AccessibleProperty.LABEL], [label])


def icon_button(icon, label, **properties):
    button = Gtk.Button(icon_name=icon, tooltip_text=label, **properties)
    name_widget(button, label)
    return button


def quit_button():
    return icon_button("system-shutdown-symbolic", "Quit Kivi", action_name="app.quit")


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app, store, settings, service, controller):
        super().__init__(application=app, title="Kivi", default_width=560, default_height=680,
                         width_request=360, height_request=360)
        self.store = store
        self.settings = settings
        self.service = service
        self.controller = controller
        self._closed = False
        self._user = None
        self._preferences = None
        self.connect("close-request", self._on_close)

        self._usage_timer = 0
        install_style(self.get_display())

        self.sign_in = SignInPage(self)
        self.history = HistoryPage(self)
        loading = Adw.ToolbarView(content=Gtk.Spinner(spinning=True, halign=Gtk.Align.CENTER,
                                                      width_request=32, height_request=32))
        loading.add_top_bar(Adw.HeaderBar())
        name_widget(loading, "Signing in")
        self.pages = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.pages.add_named(loading, "loading")
        self.pages.add_named(self.sign_in, "sign-in")
        self.pages.add_named(self.history, "history")
        self.toasts = Adw.ToastOverlay(child=self.pages)
        self.set_content(self.toasts)

        for name, shortcut, handler in (
                ("preferences", "<Control>comma", self.open_preferences),
                ("search", "<Control>f", self.history.focus_search),
                ("close-window", "<Control>w", self.close)):
            action = Gio.SimpleAction(name=name)
            action.connect("activate", lambda _action, _value, handler=handler: handler())
            self.add_action(action)
            app.set_accels_for_action(f"win.{name}", [shortcut])

        self._sync_account()
        if self._user is None:
            self.pages.set_visible_child_name("loading")
            self.then(service.restore(), self._restored)

    def refresh(self):
        """Show the current account and history; called whenever either changes."""
        self._sync_account()
        self.history.refresh()
        if self._user and not self._usage_timer:
            self._usage_timer = GLib.timeout_add(USAGE_DELAY_MS, self._load_usage)

    def _load_usage(self):
        self._usage_timer = 0
        if self._user and not self._closed:
            self.then(self.service.usage(), self.history.usage.set_usage)
        return GLib.SOURCE_REMOVE

    def then(self, future, callback):
        """Call callback(result, error) on the main loop, unless the window closed or the account changed."""
        user = self._user

        def deliver():
            if self._closed or future.cancelled():
                return
            self._sync_account()
            if self._user == user:
                error = future.exception()
                callback(None if error else future.result(), error)

        future.add_done_callback(lambda _future: GLib.idle_add(deliver))

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=text, use_markup=False, timeout=3))

    def open_url(self, url):
        def opened(launcher, result):
            try:
                launcher.launch_finish(result)
            except GLib.Error:
                self.toast("Couldn’t open the browser")

        Gtk.UriLauncher(uri=url).launch(self, None, opened)

    def open_preferences(self):
        if self._user is not None and self._preferences is None:
            self._preferences = Preferences(self)
            self._preferences.connect("closed", self._preferences_closed)
            self._preferences.present(self)

    def _preferences_closed(self, _dialog):
        self._preferences = None

    def _restored(self, _account, error):
        # Reached only when nobody is signed in: with an account the page has already changed.
        self.pages.set_visible_child_name("sign-in")
        if error:
            self.sign_in.show_error(error_text(error))

    def _sync_account(self):
        account = self.service.account
        user = account.user_id if account else None
        if user == self._user:
            return
        self._user = user
        if self._preferences:
            self._preferences.force_close()
        self.sign_in.reset()
        self.history.refresh()
        self.history.usage.set_visible(False)
        self._load_usage()
        self.pages.set_visible_child_name("history" if account else "sign-in")

    def _on_close(self, _window):
        self._closed = True
        self.sign_in.cancel()
        return False


class SignInPage(Adw.Bin):
    def __init__(self, window):
        super().__init__()
        self.window = window
        self._pending = None

        self.google = Gtk.Button(label="Continue with Google", css_classes=["pill", "suggested-action"])
        self.google.connect("clicked", lambda _button: self._run(
            window.service.sign_in_google(self._open_browser), "Continue in your browser"))

        self.email = Adw.EntryRow(title="Email", input_purpose=Gtk.InputPurpose.EMAIL)
        self.password = Adw.PasswordEntryRow(title="Password")
        for row in self.email, self.password:
            row.connect("changed", lambda _row: self._update())
            row.connect("entry-activated", lambda _row: self.submit.activate())
        fields = Gtk.ListBox(css_classes=["boxed-list"], selection_mode=Gtk.SelectionMode.NONE)
        fields.append(self.email)
        fields.append(self.password)
        self.submit = Gtk.Button(label="Sign in", css_classes=["pill"])
        self.submit.connect("clicked", self._sign_in_password)
        self.request = Gtk.Button(label="Email me a code", css_classes=["flat"], halign=Gtk.Align.CENTER)
        self.request.connect("clicked", self._request_code)

        separator = Gtk.Box(spacing=12)
        separator.append(Gtk.Separator(hexpand=True, valign=Gtk.Align.CENTER))
        separator.append(Gtk.Label(label="or", css_classes=["dim-label"]))
        separator.append(Gtk.Separator(hexpand=True, valign=Gtk.Align.CENTER))

        start = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for widget in self.google, separator, fields, self.submit, self.request:
            start.append(widget)

        self.sent = Gtk.Label(wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, justify=Gtk.Justification.CENTER)
        self.code = Adw.EntryRow(title="Code", input_purpose=Gtk.InputPurpose.DIGITS)
        self.code.connect("changed", lambda _row: self._update())
        self.code.connect("entry-activated", lambda _row: self.confirm.activate())
        code_field = Gtk.ListBox(css_classes=["boxed-list"], selection_mode=Gtk.SelectionMode.NONE)
        code_field.append(self.code)
        self.confirm = Gtk.Button(label="Sign in", css_classes=["pill", "suggested-action"])
        self.confirm.connect("clicked", self._submit_code)
        self.back = Gtk.Button(label="Back", css_classes=["flat"], halign=Gtk.Align.CENTER)
        self.back.connect("clicked", lambda _button: self._show_step("start"))
        code = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for widget in self.sent, code_field, self.confirm, self.back:
            code.append(widget)

        self.steps = Gtk.Stack(vhomogeneous=False)
        self.steps.add_named(start, "start")
        self.steps.add_named(code, "code")

        self.error = Gtk.Label(wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, justify=Gtk.Justification.CENTER,
                               css_classes=["error"], visible=False, accessible_role=Gtk.AccessibleRole.ALERT)
        self.progress_text = Gtk.Label(wrap=True, accessible_role=Gtk.AccessibleRole.STATUS)
        stop = Gtk.Button(label="Cancel", css_classes=["flat"])
        stop.connect("clicked", lambda _button: self.cancel())
        self.progress = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER, visible=False)
        self.spinner = Gtk.Spinner()
        for widget in self.spinner, self.progress_text, stop:
            self.progress.append(widget)

        form = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for widget in self.error, self.progress, self.steps:
            form.append(widget)
        page = Adw.StatusPage(
            title="Sign in to Kivi",
            description="This is an unofficial client. It signs in to your Sarvam Kivi account.",
            child=Adw.Clamp(maximum_size=360, child=form))
        view = Adw.ToolbarView(content=page)
        header = Adw.HeaderBar(show_title=False)
        header.pack_end(quit_button())
        view.add_top_bar(header)
        self.set_child(view)
        self._update()

    def reset(self):
        self._pending = None
        self.email.set_text("")
        self._show_step("start")
        self._update()

    def cancel(self):
        if self._pending:
            self._pending.cancel()
            self._pending = None
            self._update()

    def show_error(self, text):
        self.error.set_label(text)
        self.error.set_visible(True)

    def _open_browser(self, url):
        # The service calls this from its own thread.
        GLib.idle_add(self.window.open_url, url)

    def _sign_in_password(self, _button):
        self._run(self.window.service.sign_in_password(self.email.get_text().strip(), self.password.get_text()),
                  "Signing in…")

    def _request_code(self, _button):
        email = self.email.get_text().strip()

        def sent():
            self.sent.set_label(f"Enter the code sent to {email}")
            self._show_step("code")
            self.code.grab_focus()

        self._run(self.window.service.request_code(email), "Sending the code…", sent)

    def _submit_code(self, _button):
        self._run(self.window.service.submit_code(self.code.get_text().strip()), "Signing in…")

    def _run(self, future, progress, done=lambda: None):
        # A successful sign-in changes the account, which makes the window leave this page.
        def finished(_result, error):
            if self._pending is not future:
                return
            self._pending = None
            self._update()
            if error:
                self.show_error(error_text(error))
            else:
                done()

        self._pending = future
        self.progress_text.set_label(progress)
        self._update()
        self.window.then(future, finished)

    def _show_step(self, name):
        self.steps.set_visible_child_name(name)
        self.password.set_text("")
        self.code.set_text("")
        self.error.set_visible(False)

    def _update(self):
        busy = self._pending is not None
        email = "@" in self.email.get_text()
        self.steps.set_sensitive(not busy)
        self.progress.set_visible(busy)
        self.spinner.set_spinning(busy)
        self.submit.set_sensitive(email and bool(self.password.get_text()))
        self.request.set_sensitive(email)
        self.confirm.set_sensitive(bool(self.code.get_text().strip()))
        if busy:
            self.error.set_visible(False)


class HistoryPage(Adw.Bin):
    def __init__(self, window):
        super().__init__()
        self.window = window
        self.rows = {}
        self._more = False
        self._load_queued = False

        self.search = Gtk.SearchEntry(placeholder_text="Search history", hexpand=True)
        name_widget(self.search, "Search history")
        self.search.connect("search-changed", lambda _entry: self._search_changed())
        self.search.connect("stop-search", lambda entry: entry.set_text(""))
        preferences = icon_button("emblem-system-symbolic", "Preferences", action_name="win.preferences")
        header = Adw.HeaderBar(title_widget=Adw.Clamp(maximum_size=360, child=self.search, hexpand=True))
        header.pack_start(Gtk.Label(label="Kivi", css_classes=["wordmark"]))
        header.pack_end(quit_button())
        header.pack_end(preferences)

        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["takes"])
        name_widget(self.list, "Dictation history")
        self.list.set_sort_func(lambda a, b: b.take.id - a.take.id)
        self.list.set_header_func(self._day_header)
        self.scroller = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            child=Adw.Clamp(maximum_size=720, margin_bottom=16, margin_start=12, margin_end=12, child=self.list))
        for signal in "changed", "value-changed":
            self.scroller.get_vadjustment().connect(signal, lambda _adjustment: self._queue_load())

        self.empty = Adw.StatusPage(icon_name="audio-input-microphone-symbolic")
        self.no_results = Adw.StatusPage(icon_name="system-search-symbolic", title="No results",
                                         description="Try a different search")
        self.views = Gtk.Stack()
        self.views.add_named(self.scroller, "list")
        self.views.add_named(self.empty, "empty")
        self.views.add_named(self.no_results, "no-results")
        self.usage = UsageStrip()
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        content.append(Adw.Clamp(maximum_size=720, margin_start=24, margin_end=24, child=self.usage))
        content.append(self.views)
        self.views.set_vexpand(True)
        view = Adw.ToolbarView(content=content)
        view.add_top_bar(header)
        self.set_child(view)

    def refresh(self):
        """Bring the rows already shown up to date, keeping scroll position, focus and expanded texts."""
        query = self.search.get_text()
        takes = self.window.store.list(query, limit=max(PAGE, len(self.rows) + 1))
        self._more = len(takes) >= PAGE
        for id in self.rows.keys() - {take.id for take in takes}:
            self.list.remove(self.rows.pop(id))
        self._show(takes)
        self.list.invalidate_headers()
        self.empty.set_title(f"Hold {chord_label(self.window.settings.chord)} and speak")
        self.empty.set_description("Release the keys and your words are typed at the cursor. "
                                   "Every dictation is also kept here, on this computer.")
        self.views.set_visible_child_name("list" if self.rows else "no-results" if query.strip() else "empty")

    def focus_search(self):
        self.search.grab_focus()

    def copy(self, take):
        self.window.controller.copy(
            take.text, lambda ok: self.window.toast("Copied" if ok else "Couldn’t copy the text"))

    def delete(self, take):
        self.window.store.delete(take.id)
        self.refresh()
        self.window.toast("Deleted")

    def _search_changed(self):
        self.list.remove_all()
        self.rows.clear()
        self.refresh()
        self.scroller.get_vadjustment().set_value(0)

    def _show(self, takes):
        for take in takes:
            if take.id in self.rows:
                self.rows[take.id].show_take(take)
            else:
                self.rows[take.id] = TakeRow(self, take)
                self.list.append(self.rows[take.id])

    def _queue_load(self):
        # The adjustment changes during layout, when rows must not be added.
        if self._more and not self._load_queued:
            self._load_queued = True
            GLib.idle_add(self._load_older)

    def _load_older(self):
        self._load_queued = False
        position = self.scroller.get_vadjustment()
        left = position.get_upper() - position.get_page_size() - position.get_value()
        if self._more and self.rows and position.get_page_size() and left < position.get_page_size():
            takes = self.window.store.list(self.search.get_text(), limit=PAGE, before=min(self.rows))
            self._more = len(takes) == PAGE
            self._show(takes)

    def _day_header(self, row, before):
        day = day_label(row.take.created)
        if before and day_label(before.take.created) == day:
            row.set_header(None)
        else:
            row.set_header(Gtk.Label(label=day, xalign=0, css_classes=["heading", "day"] + ([] if before else ["first"]),
                                     accessible_role=Gtk.AccessibleRole.HEADING))


class UsageStrip(Gtk.Box):
    """The words used, and how many are left when there is a limit."""

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8, css_classes=["usage"], visible=False)
        self.words = Gtk.Label(css_classes=["words"], valign=Gtk.Align.BASELINE_FILL)
        self.period = Gtk.Label(css_classes=["quiet"], xalign=0, hexpand=True, valign=Gtk.Align.BASELINE_FILL,
                                ellipsize=Pango.EllipsizeMode.END)
        self.left = Gtk.Label(css_classes=["quiet"], valign=Gtk.Align.BASELINE_FILL)
        line = Gtk.Box(spacing=8)
        for label in self.words, self.period, self.left:
            line.append(label)
        self.bar = Gtk.ProgressBar()
        name_widget(self.bar, "Words used")
        self.append(line)
        self.append(self.bar)

    def set_usage(self, usage, error):
        if error:  # keep the last numbers
            return
        weekly = usage.week_words is not None
        words = usage.week_words if weekly else usage.words
        self.words.set_label(f"{words:,}")
        self.period.set_label(f"{'word' if words == 1 else 'words'} this {'week' if weekly else usage.period}")
        limited = usage.limit is not None
        if limited:
            left = f"{max(0, usage.limit - usage.words):,} of {usage.limit:,} left"
            # The limit may be for another period than the words shown.
            self.left.set_label(f"{left} this {usage.period}" if weekly and usage.period != "week" else left)
        else:
            self.left.set_label("No word limit")
        fraction = min(1.0, usage.words / usage.limit) if usage.limit else 1.0
        self.bar.set_fraction(fraction)
        self.bar.set_visible(limited)
        (self.bar.add_css_class if fraction >= 0.9 else self.bar.remove_css_class)("high")
        self.set_visible(True)


class TakeRow(Gtk.ListBoxRow):
    def __init__(self, page, take):
        super().__init__(activatable=False, css_classes=["take"])
        # With a layout manager GTK would not call do_size_allocate.
        self.set_layout_manager(None)
        self.take = take
        self._expanded = False

        self.text = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, selectable=True,
                              ellipsize=Pango.EllipsizeMode.END, lines=LINES,
                              css_classes=["text"])
        self.status_icon = Gtk.Image(valign=Gtk.Align.START)
        self.status = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)
        self.status_box = Gtk.Box(spacing=6, css_classes=["caption"])
        self.status_box.append(self.status_icon)
        self.status_box.append(self.status)

        self.time = Gtk.Label(css_classes=["time", "numeric"], valign=Gtk.Align.START,
                              width_chars=8 if len(time_label(0)) > 5 else 5, xalign=0)
        self.expand = Gtk.Button(label="Show more", css_classes=["small"], visible=False)
        self.expand.connect("clicked", lambda _button: self._toggle_expanded())
        self.retry = Gtk.Button(label="Retry", css_classes=["small"])
        self.retry.connect("clicked", self._retry)
        self.copy = icon_button("edit-copy-symbolic", "Copy", css_classes=["flat", "circular"])
        self.copy.connect("clicked", lambda _button: page.copy(self.take))
        menu = Gio.Menu()
        menu.append("Delete", "take.delete")
        more = Gtk.MenuButton(icon_name="view-more-symbolic", tooltip_text="More", menu_model=menu,
                              css_classes=["flat", "circular"])
        name_widget(more, "More")

        delete = Gio.SimpleAction(name="delete")
        delete.connect("activate", lambda _action, _value: page.delete(self.take))
        actions = Gio.SimpleActionGroup()
        actions.add_action(delete)
        self.insert_action_group("take", actions)
        self._controller = page.window.controller

        self.footer = Gtk.Box(spacing=6)
        for button in self.retry, self.expand:
            self.footer.append(button)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, hexpand=True)
        for widget in self.text, self.status_box, self.footer:
            body.append(widget)
        box = Gtk.Box(spacing=12)
        box.append(self.time)
        box.append(body)
        actions_box = Gtk.Box(valign=Gtk.Align.START, css_classes=["actions"])
        for button in self.copy, more:
            actions_box.append(button)
        box.append(actions_box)
        self.set_child(box)
        self.show_take(take)

    def show_take(self, take):
        self.take = take
        if self.text.get_label() != take.text:
            self.text.set_label(take.text)
        self.text.set_visible(bool(take.text))
        self.copy.set_visible(bool(take.text))
        self.time.set_label(time_label(take.created))
        failed = take.status == "failed"
        status = (take.error or "Couldn’t transcribe") if failed else "Copied, not typed"
        self.status_box.set_visible(take.status != "inserted")
        self.status.set_label(status)
        self.status_icon.set_from_icon_name("dialog-warning-symbolic" if failed else "edit-copy-symbolic")
        for style, on in ("error", failed), ("dim-label", not failed):
            (self.status_box.add_css_class if on else self.status_box.remove_css_class)(style)
        self.retry.set_visible(failed and bool(take.audio))
        self.retry.set_sensitive(True)
        self.retry.set_label("Retry")
        self._update_footer()
        spoken = [take.text[:200], self.time.get_label()] + ([] if take.status == "inserted" else [status])
        name_widget(self, ", ".join(filter(None, spoken)))

    def do_get_request_mode(self):
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, orientation, for_size):
        return self.get_child().measure(orientation, for_size)

    def do_size_allocate(self, width, height, baseline):
        self.get_child().allocate(width, height, baseline, None)
        # Whether the text is cut off is known only now, too late to change the layout.
        if not self._expanded and self.text.get_layout().is_ellipsized() != self.expand.get_visible():
            GLib.idle_add(self._update_expand)

    def _update_expand(self):
        if not self._expanded:
            self.expand.set_visible(self.text.get_layout().is_ellipsized())
            self._update_footer()

    def _update_footer(self):
        self.footer.set_visible(self.retry.get_visible() or self.expand.get_visible())

    def _toggle_expanded(self):
        self._expanded = not self._expanded
        self.text.set_ellipsize(Pango.EllipsizeMode.NONE if self._expanded else Pango.EllipsizeMode.END)
        self.text.set_lines(-1 if self._expanded else LINES)
        self.expand.set_label("Show less" if self._expanded else "Show more")

    def _retry(self, _button):
        # The refresh after the retry enables the button again.
        self.retry.set_sensitive(False)
        self.retry.set_label("Retrying…")
        self._controller.retry(self.take.id)


class Preferences(Adw.PreferencesDialog):
    def __init__(self, window):
        super().__init__(title="Preferences")
        self.window = window
        self.settings = window.settings
        self._closed = False
        self._capture = None
        self._devices = []
        self._zdr_asked = False
        self.connect("closed", self._on_closed)
        page = Adw.PreferencesPage()
        for group in self._dictation(), self._privacy(), self._account():
            page.add(group)
        self.add(page)

        self._load_microphones()
        window.then(window.service.privacy(), self._privacy_loaded)
        window.then(window.service.usage(), self._show_usage)

    def _on_closed(self, _dialog):
        self._closed = True
        self._capture = None

    def _save(self, name, value):
        setattr(self.settings, name, value)
        self.settings.save()
        self.window.controller.apply_settings()

    # Dictation

    def _dictation(self):
        group = Adw.PreferencesGroup(title="Dictation")
        self.shortcut = Adw.ActionRow(title="Shortcut")
        self.chord = Gtk.Label(label=chord_label(self.settings.chord), css_classes=["chord"], valign=Gtk.Align.CENTER)
        self.change = Gtk.Button(label="Change", valign=Gtk.Align.CENTER)
        self.change.connect("clicked", lambda _button: self._stop_capture() if self._capture else self._start_capture())
        self.shortcut.add_suffix(self.chord)
        self.shortcut.add_suffix(self.change)
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)
        self._stop_capture()

        self.microphone = Adw.ComboRow(title="Microphone")
        self._fill_microphones()
        self.microphone.connect("notify::selected", self._microphone_chosen)
        self.sounds = self._switch("Sounds", "When dictation starts and stops", "sounds")
        self.autostart = self._switch("Start at login", "", "autostart")
        for row in self.shortcut, self.microphone, self.sounds, self.autostart:
            group.add(row)
        return group

    def _switch(self, title, subtitle, name):
        row = Adw.SwitchRow(title=title, subtitle=subtitle, active=getattr(self.settings, name))
        row.connect("notify::active", lambda row, _property: self._save(name, row.get_active()))
        return row

    def _start_capture(self):
        self._capture = capture = object()

        def captured(chord):
            if self._capture is capture:
                self._save("chord", chord)
                self._stop_capture()
                self.window.history.refresh()

        self.shortcut.set_subtitle("Press the new shortcut, or Esc to cancel")
        self.chord.set_visible(False)
        self.change.set_label("Cancel")
        self.window.controller.capture_chord(captured)

    def _stop_capture(self):
        self._capture = None
        self.window.controller.cancel_capture()
        self.shortcut.set_subtitle("Hold to dictate, release to insert")
        self.chord.set_label(chord_label(self.settings.chord))
        self.chord.set_visible(True)
        self.change.set_label("Change")

    def _on_key(self, _controller, key, _code, _modifiers):
        # The new shortcut must not press buttons in this dialog.
        if self._capture is None:
            return False
        if key == Gdk.KEY_Escape:
            self._stop_capture()
        return True

    def _load_microphones(self):
        def load():
            try:
                from .audio import Recorder
                devices = Recorder.devices()
            except Exception:
                devices = None
            GLib.idle_add(show, devices)

        def show(devices):
            if self._closed:
                return
            if devices is None:
                self.microphone.set_subtitle("Couldn’t list the microphones")
            else:
                self._devices = devices
                self._fill_microphones()

        threading.Thread(target=load, daemon=True).start()

    def _fill_microphones(self):
        saved = self.settings.microphone
        self._microphone_ids = [None] + [device.id for device in self._devices]
        names = ["System default"] + [device.name for device in self._devices]
        if saved not in self._microphone_ids:
            self._microphone_ids.append(saved)
            names.append("Saved microphone (not connected)")
        self._filling = True
        self.microphone.set_model(Gtk.StringList.new(names))
        self.microphone.set_selected(self._microphone_ids.index(saved))
        self._filling = False

    def _microphone_chosen(self, row, _property):
        if not self._filling:
            self._save("microphone", self._microphone_ids[row.get_selected()])

    # Privacy

    def _privacy(self):
        group = Adw.PreferencesGroup(title="Privacy")
        self.zdr = Adw.SwitchRow(title="Zero data retention", active=self.settings.zdr)
        self._zdr_changed = self.zdr.connect("notify::active", self._zdr_toggled)
        self._describe_zdr("Checking with Kivi…")
        clear = Gtk.Button(label="Clear…", valign=Gtk.Align.CENTER)
        clear.connect("clicked", self._confirm_clear)
        history = Adw.ActionRow(title="Clear history", subtitle="Your dictations are stored only on this computer")
        history.add_suffix(clear)
        group.add(self.zdr)
        group.add(history)
        return group

    def _describe_zdr(self, state):
        self.zdr.set_subtitle("Audio is still sent to Kivi for transcription, but Kivi is asked not to keep it "
                              f"or the text.\n{state}")

    def _set_zdr_switch(self, on):
        with self.zdr.handler_block(self._zdr_changed):
            self.zdr.set_active(on)

    def _privacy_loaded(self, privacy, error):
        if not self._zdr_asked:
            self._show_privacy(privacy, error)

    def _show_privacy(self, privacy, error):
        zdr = privacy.zdr if privacy else None
        retention_off = privacy.retention_off if privacy else None
        if privacy and privacy.enforced_by_org:
            self._set_zdr_switch(zdr is True)
            self.zdr.set_sensitive(False)
            self._describe_zdr("Set by your organization." + (" Active, confirmed by Kivi." if zdr else ""))
        elif zdr:
            self._describe_zdr("Active, confirmed by Kivi.")
        elif self.settings.zdr:
            self._describe_zdr("Sent as incognito. " + (
                "Retention is off for your account." if retention_off
                else "Couldn’t confirm that retention is off for your account."))
        else:
            self._describe_zdr("Not sent as incognito. " + {
                True: "Retention is off for your account.",
                False: "Retention is on for your account.",
                None: "Couldn’t confirm the retention setting of your account."}[retention_off])

    def _zdr_toggled(self, row, _property):
        wanted = row.get_active()

        def done(privacy, error):
            changed = not error and privacy.retention_off is wanted
            if changed:
                self._save("zdr", wanted)
            if self._closed:
                return
            row.set_sensitive(True)
            self._set_zdr_switch(self.settings.zdr)
            self._show_privacy(privacy, error)
            if not changed:
                self.add_toast(Adw.Toast(title=error_text(error) if error else "Kivi didn’t confirm the change",
                                         use_markup=False))

        self._zdr_asked = True
        row.set_sensitive(False)
        self._describe_zdr("Changing…")
        self.window.then(self.window.service.set_zdr(wanted), done)

    def _confirm_clear(self, _button):
        dialog = Adw.AlertDialog(heading="Clear history?",
                                 body="All dictations stored on this computer will be deleted. This can’t be undone.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("clear", "Clear")
        dialog.set_response_appearance("clear", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.connect("response::clear", self._clear)
        dialog.present(self)
        self.clear_dialog = dialog

    def _clear(self, _dialog, _response):
        self.window.store.clear()
        self.window.history.refresh()
        self.add_toast(Adw.Toast(title="History cleared"))

    # Account

    def _account(self):
        group = Adw.PreferencesGroup(title="Account")
        self.email = Adw.ActionRow(title=self.window.service.account.email, use_markup=False, title_lines=1)
        self.sign_out = Gtk.Button(label="Sign out", valign=Gtk.Align.CENTER)
        self.sign_out.connect("clicked", self._sign_out)
        self.email.add_suffix(self.sign_out)
        self.plan = Adw.ActionRow(title="Plan", subtitle="Loading…", use_markup=False)
        self.website = Adw.ActionRow(title="Kivi website", subtitle=WEBSITE.removeprefix("https://"), activatable=True)
        self.website.add_suffix(Gtk.Image(icon_name="adw-external-link-symbolic"))
        self.website.connect("activated", lambda _row: self.window.open_url(WEBSITE))
        for row in self.email, self.plan, self.website:
            group.add(row)
        return group

    def _show_usage(self, usage, error):
        if error:
            self.plan.set_subtitle("Couldn’t load your plan")
            return
        of = f" of {usage.limit:,}" if usage.limit is not None else ""
        self.plan.set_title(f"{usage.plan} plan" if usage.plan else "Plan")
        self.plan.set_subtitle(f"{usage.words:,}{of} words used this {usage.period}")

    def _sign_out(self, button):
        def done(_result, error):
            button.set_sensitive(True)
            if error:
                self.add_toast(Adw.Toast(title=error_text(error), use_markup=False))

        button.set_sensitive(False)
        self.window.then(self.window.service.sign_out(), done)
