import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kivi.store import Settings, Store


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


class Home(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        patch = mock.patch.dict(os.environ, XDG_DATA_HOME=f"{self.home}/data", XDG_CONFIG_HOME=f"{self.home}/config")
        patch.start()
        self.addCleanup(patch.stop)


class StoreTest(Home):
    def setUp(self):
        super().setUp()
        self.store = Store()
        self.addCleanup(self.store.close)

    def texts(self, *args, **kwargs):
        return [row.text for row in self.store.list(*args, **kwargs)]

    def test_files_are_private(self):
        self.store.add("secret")
        self.assertEqual(mode(self.home / "data/kivi"), 0o700)
        self.assertEqual(mode(self.home / "data/kivi/history.db"), 0o600)

    def test_wide_permissions_are_narrowed(self):
        database = self.home / "data/kivi/history.db"
        database.chmod(0o644)
        database.parent.chmod(0o755)
        Store().close()
        self.assertEqual((mode(database), mode(database.parent)), (0o600, 0o700))

    def test_add_get_update(self):
        id = self.store.add("hello", raw="helo", status="failed", error="Offline", seconds=1.5, audio="/x.wav")
        row = self.store.get(id)
        self.assertEqual((row.text, row.raw, row.status, row.error, row.seconds, row.audio),
                         ("hello", "helo", "failed", "Offline", 1.5, "/x.wav"))
        self.store.update(id, status="copied", error=None, audio=None)
        row = self.store.get(id)
        self.assertEqual((row.text, row.status, row.error, row.audio), ("hello", "copied", None, None))
        with self.assertRaises(TypeError):
            self.store.update(id, colour="red")

    def test_kept_between_runs(self):
        self.store.add("kept")
        again = Store()
        self.addCleanup(again.close)
        self.assertEqual([row.text for row in again.list()], ["kept"])

    def test_pages_newest_first(self):
        ids = [self.store.add(f"take {n}") for n in range(5)]
        self.assertEqual(self.texts(limit=2), ["take 4", "take 3"])
        self.assertEqual(self.texts(limit=2, before=ids[3]), ["take 2", "take 1"])

    def test_search_ignores_case_in_any_script(self):
        self.store.add("Meeting at STRASSE")
        self.store.add("Кофе в 100% случаев")
        self.store.add("मुझे सड़क पर मिलो")
        self.store.add("நாளை சந்திப்போம்")
        self.assertEqual(self.texts("meeting"), ["Meeting at STRASSE"])
        self.assertEqual(self.texts("straße"), ["Meeting at STRASSE"])
        self.assertEqual(self.texts("КОФЕ"), ["Кофе в 100% случаев"])
        self.assertEqual(self.texts("சந்தி"), ["நாளை சந்திப்போம்"])
        # The same letter as one code point and as letter plus nukta.
        self.assertEqual(self.texts("स\u095cक"), ["मुझे सड़क पर मिलो"])
        self.assertEqual(self.texts("स\u0921\u093cक"), ["मुझे सड़क पर मिलो"])
        self.assertEqual(self.texts("0%"), ["Кофе в 100% случаев"])
        self.assertEqual(self.texts("_"), [])
        self.assertEqual(len(self.texts("  ")), 4)

    def test_delete_and_clear_remove_audio(self):
        audio = [self.home / f"{n}.wav" for n in range(3)]
        ids = []
        for path in audio:
            path.touch()
            ids.append(self.store.add("", status="failed", audio=str(path)))
        self.store.delete(ids[0])
        self.assertEqual([path.exists() for path in audio], [False, True, True])
        self.assertIsNone(self.store.get(ids[0]))
        audio[1].unlink()
        self.store.clear()
        self.assertFalse(audio[2].exists())
        self.assertEqual(self.store.list(), [])


class SettingsTest(Home):
    defaults = (True, "ctrl+super", None, False, True)

    def values(self):
        s = Settings()
        return s.zdr, s.chord, s.microphone, s.autostart, s.sounds

    def write(self, content):
        (self.home / "config/kivi").mkdir(parents=True, exist_ok=True)
        (self.home / "config/kivi/settings.json").write_bytes(content)

    def test_defaults(self):
        self.assertEqual(self.values(), self.defaults)

    def test_saved_privately(self):
        settings = Settings()
        settings.zdr, settings.chord, settings.microphone = False, "right_alt", "माइक"
        settings.save()
        self.assertEqual(self.values(), (False, "right_alt", "माइक", False, True))
        folder = self.home / "config/kivi"
        self.assertEqual((mode(folder), mode(folder / "settings.json")), (0o700, 0o600))
        self.assertEqual(os.listdir(folder), ["settings.json"])

    def test_broken_files(self):
        for content in b"", b"{\"zdr\": fal", b"[1]", b"null", b"\xff\xfe\x00":
            with self.subTest(content):
                self.write(content)
                self.assertEqual(self.values(), self.defaults)

    def test_wrong_types_and_unknown_keys(self):
        self.write(json.dumps({"zdr": "no", "chord": 5, "microphone": 1, "sounds": False, "new": 1}).encode())
        self.assertEqual(self.values(), (True, "ctrl+super", None, False, False))

    def test_failed_write_keeps_the_old_file(self):
        settings = Settings()
        settings.chord = "right_alt"
        settings.save()
        settings.chord = "ctrl+space"
        with mock.patch("os.replace", side_effect=OSError), self.assertRaises(OSError):
            settings.save()
        self.assertEqual(self.values()[1], "right_alt")
        self.assertEqual(os.listdir(self.home / "config/kivi"), ["settings.json"])


if __name__ == "__main__":
    unittest.main()
