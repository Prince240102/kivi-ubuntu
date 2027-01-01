"""The whole app against the fake server: real network code, pill, clipboard and history on a private X display.

Only the keyboard, the microphone and the Ctrl+V key press are simulated.
"""

import subprocess
import unittest
import unittest.mock
from pathlib import Path

from . import test_window
from .fake_server import EMAIL, FakeServer
from .test_window import pump

SECOND = bytes(32000)


def setUpModule():
    test_window.setUpModule()


class FakeHotkey:
    def __init__(self, chord, on_down, on_up, on_escape):
        self.chord, self.down, self.up, self.escape = chord, on_down, on_up, on_escape
        self.listening = False

    def start(self):
        pass

    stop = cancel_capture = start

    def set_chord(self, chord):
        self.chord = chord


class FakeRecorder:
    speech = SECOND
    problem = None

    def __init__(self, on_pcm, on_level, on_error):
        self.on_pcm, self.on_level, self.on_error = on_pcm, on_level, on_error

    def start(self, device=None):
        if self.problem:
            self.on_error(self.problem)
            return
        for start in range(0, len(self.speech), 640):
            self.on_pcm(self.speech[start:start + 640])
        self.on_level(0.5)

    def stop(self):
        pass

    @staticmethod
    def devices():
        return []


class DictSecrets(dict):
    set = dict.__setitem__

    def delete(self, key):
        self.pop(key, None)


class AppTest(unittest.TestCase):
    signed_in = True

    def setUp(self):
        from kivi import app
        from kivi.service import Service
        self.server = FakeServer()
        self.addCleanup(self.server.close)
        self.pasted = []
        self.sent = []

        def paste(shift=False):
            self.pasted.append((self.clipboard(), shift))

        self.focused = None
        for patch in (
            unittest.mock.patch.object(app, "Hotkey", FakeHotkey),
            unittest.mock.patch.object(app, "Recorder", type("Recorder", (FakeRecorder,), {})),
            unittest.mock.patch.object(app, "Secrets", DictSecrets),
            unittest.mock.patch.object(app, "Service", lambda secrets: Service(secrets, endpoints=self.server.endpoints())),
            unittest.mock.patch.object(app.insert, "paste", paste),
            unittest.mock.patch.object(app.insert, "focused_app", lambda: self.focused),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.module = app
        self.app = app.App()
        self.app.set_flags(self.app.get_flags() | test_window.Gio.ApplicationFlags.NON_UNIQUE)
        self.app.register()
        self.app.settings.sounds = False
        self.app.store.clear()
        self.addCleanup(self.app.do_shutdown)
        self.addCleanup(pump)  # let what is still under way finish first
        send = self.app.pill.send
        self.app.pill.send = lambda **message: (self.sent.append(message), send(**message))
        if self.signed_in:
            self.app.service.sign_in_password(EMAIL, "demo").result(5)

    @staticmethod
    def clipboard():
        return subprocess.run(["xclip", "-o", "-selection", "clipboard", "-t", "UTF8_STRING"],
                              capture_output=True, text=True, timeout=3).stdout

    def states(self):
        states = [message["state"] for message in self.sent if "state" in message]
        return [state for state, before in zip(states, [None, *states]) if state != before]

    def dictate(self):
        self.app.hotkey.down()
        pump(lambda: self.app.current)
        pump(lambda: self.app.current.interim)
        self.app.hotkey.up(False)

    def rows(self):
        return self.app.store.list()

    def test_text_reaches_the_cursor_and_the_history(self):
        self.dictate()
        pump(lambda: "inserted" in self.states())
        self.assertEqual(self.pasted, [("Hello from kivi.", False)])
        self.assertEqual(self.states(), ["listening", "transcribing", "inserted"])
        row, = self.rows()
        self.assertEqual((row.text, row.status, row.seconds, row.audio), ("Hello from kivi.", "inserted", 1.0, None))
        self.assertEqual(self.server.takes[0]["audio"], SECOND)

    def test_zero_retention_by_default(self):
        self.dictate()
        pump(lambda: "inserted" in self.states())
        context, end = self.server.takes[0]["messages"]
        self.assertIs(context["incognito"], True)
        self.assertIs(end["evidence_capture_enabled"], False)
        pump(lambda: self.server.retention is False)

    def test_terminals_get_shift(self):
        self.focused = self.module.insert.FocusedApp("gnome-terminal-server", True)
        self.dictate()
        pump(lambda: "inserted" in self.states())
        self.assertEqual(self.pasted, [("Hello from kivi.", True)])

    def test_failed_paste_leaves_the_text_on_the_clipboard(self):
        with unittest.mock.patch.object(self.module.insert, "paste", side_effect=PermissionError):
            self.dictate()
            pump(lambda: "failed" in self.states())
        self.assertIn("Ctrl+V", self.sent[-1]["text"])
        self.assertEqual(self.clipboard(), "Hello from kivi.")
        self.assertEqual(self.rows()[0].status, "copied")

    def test_failed_transcription_can_be_retried(self):
        self.server.error = "SERVICE_BUSY"
        self.dictate()
        pump(lambda: self.rows())
        row, = self.rows()
        self.assertEqual((row.status, row.text), ("failed", "hello from kivi"))
        pump(lambda: self.sent[-1].get("copyable"))
        self.assertEqual(Path(row.audio).stat().st_mode & 0o777, 0o600)
        self.server.error = None
        self.app.retry(row.id)
        pump(lambda: self.rows()[0].status == "copied")
        self.assertEqual(self.rows()[0].text, "Hello from kivi.")
        self.assertFalse(Path(row.audio).exists())
        self.assertEqual(self.server.takes[-1]["audio"], SECOND)
        pump(lambda: self.clipboard() == "Hello from kivi.")
        pump(lambda: self.sent[-1] == {"state": "inserted", "text": "Copied", "copyable": False})

    def test_pill_copy_button_copies_the_last_text(self):
        self.dictate()
        pump(lambda: "inserted" in self.states())
        subprocess.run(["xclip", "-selection", "clipboard"], input=b"other", stdout=subprocess.DEVNULL)
        self.app._on_pill({"event": "copy"})
        pump(lambda: self.clipboard() == "Hello from kivi.")

    def test_shortcut_with_the_same_keys_cancels(self):
        self.app.hotkey.down()
        pump(lambda: self.app.current)
        self.app.hotkey.up(True)
        pump(lambda: self.states()[-1] == "hidden")
        pump()
        self.assertEqual((self.rows(), self.pasted), ([], []))

    def test_short_tap_is_ignored(self):
        self.module.Recorder.speech = bytes(3200)
        self.app.hotkey.down()
        self.app.hotkey.up(False)
        pump(lambda: self.states() and self.states()[-1] == "hidden")
        self.assertEqual(self.rows(), [])

    def test_hands_free(self):
        self.app.toggle()
        pump(lambda: self.app.current.interim)
        self.assertTrue(self.app.hotkey.listening)
        self.app.toggle()
        pump(lambda: "inserted" in self.states())
        self.assertFalse(self.app.hotkey.listening)
        self.app.toggle()
        self.app.hotkey.escape()
        pump(lambda: self.app.current is None)
        self.assertEqual(len(self.rows()), 1)

    def test_check_button_finishes(self):
        self.app.hotkey.down()
        pump(lambda: self.app.current)
        self.app._on_pill({"event": "finish"})
        self.app._on_pill({"event": "finish"})
        self.app.hotkey.up(False)
        pump(lambda: "inserted" in self.states())
        pump()
        self.assertEqual(len(self.rows()), 1)

    def test_microphone_problem_is_shown(self):
        self.module.Recorder.problem = "Your microphone is muted."
        self.app.hotkey.down()
        pump(lambda: "failed" in self.states())
        self.assertEqual(self.sent[-1]["text"], "Your microphone is muted.")
        self.assertIs(self.sent[-1]["copyable"], False)
        self.assertIsNone(self.app.current)

    def test_unplugged_microphone_keeps_what_was_said(self):
        self.app.hotkey.down()
        pump(lambda: self.app.current)
        self.app.recorder.on_error("The microphone was disconnected.")
        pump(lambda: "inserted" in self.states())
        self.assertEqual(self.rows()[0].text, "Hello from kivi.")

    def test_nothing_said(self):
        self.server.transcript = ""
        self.app.hotkey.down()
        pump(lambda: self.app.current)
        self.app.hotkey.up(False)
        pump(lambda: "failed" in self.states())
        self.assertEqual((self.rows(), self.pasted), ([], []))

    def test_window_shows_new_takes(self):
        self.app.show_window()
        self.dictate()
        pump(lambda: "inserted" in self.states())
        pump()
        self.assertFalse(self.app.window.history.empty.get_mapped())
        self.app.window.close()
        pump(lambda: self.app.window is None)

    def test_quit(self):
        self.app.show_window()
        with unittest.mock.patch.object(self.app, "quit") as leave:
            self.app.window.activate_action("app.quit")
        leave.assert_called_once_with()

    def test_autostart(self):
        entry = Path(test_window.GLib.get_user_config_dir()) / "autostart" / f"{self.module.APP_ID}.desktop"
        self.app.settings.autostart = True
        self.app.apply_settings()
        self.assertIn("kivi-linux --hidden", entry.read_text())
        self.app.settings.autostart = False
        self.app.apply_settings()
        self.assertFalse(entry.exists())


class SignedOutTest(AppTest):
    signed_in = False

    def test_hotkey_asks_to_sign_in(self):
        pump(lambda: self.app._restoring.done())
        self.app.hotkey.down()
        pump(lambda: "failed" in self.states())
        self.assertIn("Sign in", self.sent[-1]["text"])
        self.assertIsNotNone(self.app.window)
        self.assertEqual(self.server.takes, [])


# Only its own test: the inherited ones need an account.
for _name in dir(AppTest):
    if _name.startswith("test_"):
        setattr(SignedOutTest, _name, None)


if __name__ == "__main__":
    unittest.main()
