"""Glue: hotkey -> microphone -> Kivi -> clipboard -> paste -> history."""

import json
import os
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from . import insert  # noqa: E402
from .audio import Recorder  # noqa: E402
from .hotkey import Hotkey  # noqa: E402
from .secrets import Secrets  # noqa: E402
from .service import Service, ServiceError  # noqa: E402
from .store import Settings, Store  # noqa: E402

APP_ID = "io.github.kivi_linux.Kivi"
MIN_SECONDS = 0.3
MAX_SECONDS = 15 * 60
CLIPBOARD_TIMEOUT_MS = 1500
# The compositor needs a moment to offer an X11 clipboard to Wayland apps.
CLIPBOARD_SETTLE = 0.08
SOUNDS = Path("/usr/share/sounds/freedesktop/stereo")


class Pill:
    """The helper process that draws the pill and owns the clipboard."""

    def __init__(self, on_event):
        self._on_event = on_event
        self._process = None

    def send(self, **message):
        if self._process is None or self._process.poll() is not None:
            self._spawn()
        try:
            self._process.stdin.write(json.dumps(message) + "\n")
            self._process.stdin.flush()
        except BrokenPipeError:
            self._process = None

    def close(self):
        if self._process:
            self._process.stdin.close()

    def _spawn(self):
        self._process = subprocess.Popen(
            [sys.executable, "-m", "kivi.pill"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
        threading.Thread(target=self._read, args=(self._process,), daemon=True).start()

    def _read(self, process):
        for line in process.stdout:
            GLib.idle_add(self._on_event, json.loads(line))
        process.wait()


class Dictation:
    """One take, from key down to text at the cursor."""

    def __init__(self, take, seconds_limit):
        self.take = take
        self.pcm = bytearray()
        self.started = time.monotonic()
        self.interim = ""
        self.level = 0.0
        self.limit = seconds_limit

    @property
    def seconds(self):
        return len(self.pcm) / 32000


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.add_main_option("toggle", 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Start or stop hands-free dictation", None)
        self.add_main_option("hidden", 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Start without a window", None)
        self.window = None
        self.current = None
        self.hands_free = False
        self._copies = {}
        self._copy_id = 0
        self._zdr_checked_for = None
        self._last_text = ""

    # Lifecycle

    def do_startup(self):
        Adw.Application.do_startup(self)
        leave = Gio.SimpleAction(name="quit")
        leave.connect("activate", lambda _action, _value: self.quit())
        self.add_action(leave)
        self.set_accels_for_action("app.quit", ["<Control>q"])
        self.hold()
        self.settings = Settings()
        self.store = Store()
        self.service = Service(Secrets())
        self.pill = Pill(self._on_pill)
        self.pill.send(state="hidden")
        self.hotkey_error = None
        self.hotkey = Hotkey(
            self.settings.chord,
            on_down=lambda: GLib.idle_add(self._on_down),
            on_up=lambda cancelled: GLib.idle_add(self._on_up, cancelled),
            on_escape=lambda: GLib.idle_add(self.cancel))
        try:
            self.hotkey.start()
        except PermissionError as error:
            self.hotkey_error = str(error)
        self._restoring = self.service.restore()
        self._then(self._restoring, self._restored)

    def do_command_line(self, command_line):
        options = command_line.get_options_dict()
        if options.contains("toggle"):
            self.toggle()
        elif not options.contains("hidden"):
            self.show_window()
        return 0

    def do_activate(self):
        self.show_window()

    def do_shutdown(self):
        if self.current:
            self.cancel()
        self.hotkey.stop()
        self.pill.close()
        self.service.close()
        Adw.Application.do_shutdown(self)

    def show_window(self):
        if self.window is None:
            from .window import MainWindow
            self.window = MainWindow(self, self.store, self.settings, self.service, self)
            self.window.connect("close-request", self._window_closed)
        self.window.present()
        if self.hotkey_error:
            self._alert("The hotkey isn’t available", self.hotkey_error)
            self.hotkey_error = None

    def _window_closed(self, _window):
        self.window = None
        return False

    def _alert(self, heading, body):
        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("ok", "OK")
        dialog.present(self.window)

    # Dictation

    def _on_down(self):
        if self.current and self.hands_free:
            self.finish()
        elif self.current is None:
            self.begin()

    def _on_up(self, cancelled):
        if self.current is None or self.hands_free:
            return
        if cancelled:
            self.cancel()
        else:
            self.finish()

    def toggle(self):
        if self.current:
            self.finish()
        else:
            self.begin(hands_free=True)

    def begin(self, hands_free=False):
        if self.service.account is None:
            if not self._restoring.done():
                self._then(self._restoring, lambda _account, _error: self.service.account and hands_free and self.begin(True))
                return
            self.pill.send(state="failed", text="Sign in to Kivi to start dictating", copyable=False)
            self.show_window()
            return
        self._ensure_zdr()
        take = self.service.start_take(
            zdr=self.settings.zdr, on_interim=lambda text: GLib.idle_add(self._on_interim, dictation, text))
        dictation = Dictation(take, MAX_SECONDS)
        self.recorder = Recorder(
            on_pcm=lambda pcm: self._on_pcm(dictation, pcm),
            on_level=lambda level: GLib.idle_add(self._on_level, dictation, level),
            on_error=lambda message: GLib.idle_add(self._on_mic_error, dictation, message))
        self.current = dictation
        self.hands_free = self.hotkey.listening = hands_free
        self._show_listening()
        self.recorder.start(self.settings.microphone)
        self._sound("device-added")

    def finish(self):
        dictation, self.current = self.current, None
        self.hotkey.listening = False
        self.recorder.stop()
        self._sound("device-removed")
        if dictation.seconds < MIN_SECONDS:
            dictation.take.cancel()
            self.pill.send(state="hidden")
            return
        self.pill.send(state="transcribing")
        self._then(dictation.take.finish(),
                   lambda result, error: self._transcribed(dictation, result, error))

    def cancel(self):
        if self.current is None:
            return
        dictation, self.current = self.current, None
        self.hotkey.listening = False
        self.recorder.stop()
        dictation.take.cancel()
        self.pill.send(state="hidden")

    def _on_pcm(self, dictation, pcm):
        dictation.pcm += pcm
        dictation.take.push(pcm)

    def _on_level(self, dictation, level):
        if dictation is not self.current:
            return
        dictation.level = level
        if dictation.seconds > dictation.limit:
            self.finish()
        else:
            self.pill.send(state="listening", level=round(level, 3))

    def _on_interim(self, dictation, text):
        dictation.interim = text
        if dictation is self.current:
            self._show_listening()

    def _on_mic_error(self, dictation, message):
        if dictation is not self.current:
            return
        if dictation.seconds >= MIN_SECONDS:  # unplugged halfway: keep what was said
            self.finish()
        else:
            self.cancel()
            self.pill.send(state="failed", text=message, copyable=False)

    def _show_listening(self):
        self.pill.send(state="listening", text=self.current.interim, level=round(self.current.level, 3))

    def _transcribed(self, dictation, result, error):
        if error:
            self._last_text = dictation.interim
            message = error.message if isinstance(error, ServiceError) else "Something went wrong"
            if getattr(error, "code", None) == "no_speech":
                self._show_unless_busy(state="failed", text=message, copyable=False)
                return
            self.store.add(dictation.interim, status="failed", error=message, seconds=dictation.seconds,
                           audio=self._keep_audio(dictation.pcm))
            self._refresh()
            self._show_unless_busy(state="failed", text=message, copyable=bool(dictation.interim))
            if getattr(error, "code", None) == "signed_out":
                self.show_window()
            return
        self._last_text = result.text
        row = self.store.add(result.text, raw=result.raw_text, status="copied", seconds=dictation.seconds)
        self._refresh()
        self._insert(result.text, row)

    def _insert(self, text, row):
        def copied(ok):
            if ok:
                threading.Thread(target=self._paste, args=(row,), daemon=True).start()
            else:
                self._show_unless_busy(state="failed", text="Couldn’t reach the clipboard. Open Kivi to copy the text.")
        self.copy(text, copied)

    def _paste(self, row):
        time.sleep(CLIPBOARD_SETTLE)
        app = insert.focused_app()
        try:
            insert.paste(shift=bool(app and app.is_terminal))
        except OSError:
            GLib.idle_add(self._show_unless_busy_dict, {"state": "failed", "text": "Copied. Press Ctrl+V to paste.", "copyable": False})
            return
        GLib.idle_add(self._inserted, row)

    def _inserted(self, row):
        self.store.update(row, status="inserted")
        self._refresh()
        self._show_unless_busy(state="inserted")

    def _show_unless_busy(self, **message):
        if self.current is None:
            self.pill.send(**message)

    def _show_unless_busy_dict(self, message):
        self._show_unless_busy(**message)

    # Used by the window

    def copy(self, text, done=None):
        self._copy_id += 1
        copy_id = self._copy_id
        self._copies[copy_id] = done or (lambda ok: None)
        self.pill.send(copy=text, id=copy_id)
        GLib.timeout_add(CLIPBOARD_TIMEOUT_MS, self._copied, copy_id, False)

    def _copied(self, copy_id, ok):
        done = self._copies.pop(copy_id, None)
        if done:
            done(ok)
        return GLib.SOURCE_REMOVE

    def retry(self, row_id):
        row = self.store.get(row_id)
        with wave.open(row.audio) as audio:
            pcm = audio.readframes(audio.getnframes())
        take = self.service.start_take(zdr=self.settings.zdr, on_interim=lambda text: None)
        take.push(pcm)
        self._show_unless_busy(state="transcribing")
        self._then(take.finish(), lambda result, error: self._retried(row, result, error))

    def _retried(self, row, result, error):
        if error:
            message = error.message if isinstance(error, ServiceError) else "Something went wrong"
            self._last_text = row.text
            self.store.update(row.id, error=message)
            self._show_unless_busy(state="failed", text=message, copyable=bool(row.text))
        else:
            self._last_text = result.text
            self.store.update(row.id, text=result.text, raw=result.raw_text, status="copied", error=None, audio=None)
            Path(row.audio).unlink(missing_ok=True)
            self.copy(result.text, self._retry_copied)
        self._refresh()

    def _retry_copied(self, ok):
        if ok:
            self._show_unless_busy(state="inserted", text="Copied")
        else:
            self._show_unless_busy(state="failed", text="Transcribed. Open Kivi to copy the text.")

    def capture_chord(self, callback):
        self.hotkey.capture(lambda chord: GLib.idle_add(callback, chord))

    def cancel_capture(self):
        self.hotkey.cancel_capture()

    def apply_settings(self):
        self.hotkey.set_chord(self.settings.chord)
        autostart = Path(GLib.get_user_config_dir()) / "autostart" / f"{APP_ID}.desktop"
        if self.settings.autostart:
            autostart.parent.mkdir(parents=True, exist_ok=True)
            autostart.write_text(
                "[Desktop Entry]\nType=Application\nName=Kivi\nExec=kivi-linux --hidden\n"
                f"Icon={APP_ID}\nNoDisplay=true\n")
        else:
            autostart.unlink(missing_ok=True)

    # Account

    def _restored(self, _account, _error):
        if self.service.account:
            self._ensure_zdr()

    def _ensure_zdr(self):
        """Turn the account's data retention off once per account and run."""
        user = self.service.account.user_id
        if not self.settings.zdr or self._zdr_checked_for == user:
            return
        self._zdr_checked_for = user

        def checked(privacy, error):
            if error:
                self._zdr_checked_for = None
            elif not privacy.zdr and not privacy.retention_off:
                self._then(self.service.set_zdr(True), saved)

        def saved(_privacy, error):
            if error:
                self._zdr_checked_for = None

        self._then(self.service.privacy(), checked)

    # Helpers

    def _on_pill(self, event):
        match event.get("event"):
            case "copied":
                self._copied(event["id"], True)
            case "copy":
                self.copy(self._last_text)
            case "open":
                self.show_window()
            case "cancel":
                self.cancel()
            case "toggle":
                self.toggle()
            case "quit":
                self.quit()

    def _then(self, future, callback):
        """Call callback(result, error) on the main loop."""
        def done(finished):
            error = finished.exception()
            GLib.idle_add(callback, None if error else finished.result(), error)
        future.add_done_callback(done)

    def _keep_audio(self, pcm):
        folder = Path(GLib.get_user_data_dir()) / "kivi" / "failed"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = folder / f"{time.time_ns()}.wav"
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600), "wb") as file, wave.open(file) as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(16000)
            audio.writeframes(pcm)
        return str(path)

    def _refresh(self):
        if self.window:
            self.window.refresh()

    def _sound(self, name):
        if self.settings.sounds:
            Gio.Subprocess.new(["pw-play", "--volume=0.4", str(SOUNDS / f"{name}.oga")],
                               Gio.SubprocessFlags.STDERR_SILENCE)


def main():
    GLib.set_prgname(APP_ID)
    GLib.set_application_name("Kivi")
    return App().run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
