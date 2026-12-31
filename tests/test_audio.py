"""Recorder tests against a private PipeWire without hardware, so that no real microphone is ever opened."""

import array
import math
import os
import queue
import shutil
import subprocess
import tempfile
import time
import unittest
import wave
from pathlib import Path

from kivi import audio
from kivi.audio import Recorder

SOURCE = "kivi-test-source"
NODE = ("{{ factory.name=support.null-audio-sink node.name={} node.description=\"Test microphone\" "
        "media.class=Audio/Source/Virtual audio.position=[MONO] }}")
SERVERS = ("pipewire", "pipewire-pulse", "wireplumber", "pw-cli", "pw-cat", "pw-link", "wpctl", "dbus-run-session")


class LevelTest(unittest.TestCase):
    def test_range(self):
        def tone(amplitude):
            return array.array("h", (int(amplitude * math.sin(i / 5)) for i in range(800)))
        self.assertEqual(audio.loudness(array.array("h", bytes(1600))), audio.SILENCE_DB)
        self.assertAlmostEqual(audio.loudness(tone(32767)), -3, delta=0.1)
        self.assertAlmostEqual(audio.loudness(tone(327.67)), -43, delta=0.2)

    def levels(self, *loudness):
        meter = audio.Meter()
        return [meter.level(decibels) for decibels in loudness]

    def test_syllables_show_on_loud_and_quiet_microphones(self):
        for loud in (-10, -25, -40, -50):
            speech = [loud, loud - 4, loud - 14, loud - 22, loud - 28] * 40
            levels = self.levels(*[loud - 30] * 20, *speech)[-50:]
            self.assertGreater(max(levels), 0.85, loud)
            self.assertLess(min(levels), 0.1, loud)

    def test_steady_noise_settles_to_nothing(self):
        for noise in (-70, -50, -35):
            levels = self.levels(*(noise + wobble for wobble in [0, 1.5, -1.5, 2, -2] * 60))
            self.assertEqual(max(levels[-50:]), 0, noise)


class Captured:
    def __init__(self):
        self.pcm, self.levels, self.errors = bytearray(), [], queue.Queue()
        self.first = None
        self.recorder = Recorder(on_pcm=self.add, on_level=self.levels.append, on_error=self.errors.put)

    def add(self, pcm):
        self.first = self.first or time.monotonic()
        self.pcm += pcm


@unittest.skipUnless(all(map(shutil.which, SERVERS)), "needs PipeWire's tools")
class RecorderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.folder.cleanup)
        root = Path(cls.folder.name)
        for folder, monitors in {"main": ("alsa", "v4l2", "libcamera"), "bluetooth": ("bluez", "bluez_midi")}.items():
            path = root / f"wireplumber/{folder}.lua.d/51-no-hardware.lua"
            path.parent.mkdir(parents=True)
            path.write_text("".join(f"{monitor}_monitor.enabled = false\n" for monitor in monitors))
        # The same for WirePlumber 0.5.
        path = root / "wireplumber/wireplumber.conf.d/51-no-hardware.conf"
        path.parent.mkdir()
        path.write_text("wireplumber.profiles = { main = { hardware.audio = disabled hardware.bluetooth = disabled "
                        "hardware.video-capture = disabled } }\n")
        cls.env = {"PATH": os.environ["PATH"], "HOME": str(root), "XDG_RUNTIME_DIR": str(root),
                   "XDG_CONFIG_HOME": str(root), "XDG_STATE_HOME": str(root)}
        # WirePlumber needs a session bus; this one cannot start any other service.
        bus = root / "bus.conf"
        bus.write_text('<busconfig><type>session</type><listen>unix:tmpdir=/tmp</listen><policy context="default">'
                       '<allow send_destination="*"/><allow eavesdrop="true"/><allow own="*"/></policy></busconfig>')
        servers = subprocess.Popen(
            ["dbus-run-session", f"--config-file={bus}", "sh", "-c", "pipewire & sleep .3; wireplumber & pipewire-pulse & wait"],
            env=cls.env, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def stop():
            os.killpg(servers.pid, 15)
            servers.wait()
        cls.addClassCleanup(stop)

        previous = os.environ.get("PULSE_SERVER")
        os.environ["PULSE_SERVER"] = f"unix:{root}/pulse/native"
        cls.addClassCleanup(lambda: os.environ.pop("PULSE_SERVER") if previous is None
                            else os.environ.update(PULSE_SERVER=previous))
        deadline = time.monotonic() + 10
        while not (root / "pulse/native").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(1)

    def plug(self, name=SOURCE):
        node = subprocess.Popen(["pw-cli", "-m", "create-node", "adapter", NODE.format(name)], env=self.env,
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def unplug():
            node.terminate()
            node.wait()
            node.stdin.close()
        self.addCleanup(unplug)
        deadline = time.monotonic() + 5
        while name not in [device.id for device in Recorder.devices() if device.default]:
            self.assertLess(time.monotonic(), deadline, "the test source did not appear")
            time.sleep(0.05)
        return unplug

    def test_devices_leave_out_monitors(self):
        self.assertEqual(Recorder.devices(), [])
        self.plug()
        self.assertEqual(Recorder.devices(), [audio.Device(SOURCE, "Test microphone", True)])

    def test_timing_levels_and_restart(self):
        self.plug()
        captured = Captured()
        for device in (SOURCE, None):
            captured.pcm.clear()
            captured.levels.clear()
            captured.first = None
            started = time.monotonic()
            captured.recorder.start(device)
            self.assertLess(time.monotonic() - started, 0.05)
            time.sleep(1)
            stopped = time.monotonic()
            captured.recorder.stop()
            self.assertLess(time.monotonic() - stopped, 0.45)
            size = len(captured.pcm)
            self.assertLess(captured.first - started, 0.3)
            self.assertAlmostEqual(size / 32000, 1, delta=0.2)
            self.assertAlmostEqual(len(captured.levels), 40, delta=8)
            time.sleep(0.1)
            self.assertEqual(len(captured.pcm), size, "audio arrived after stop()")
        captured.recorder.stop()
        self.assertTrue(captured.errors.empty())

    def test_stop_right_after_start(self):
        self.plug()
        captured = Captured()
        for _ in range(20):
            captured.recorder.start()
            captured.recorder.stop()
        self.assertTrue(captured.errors.empty())

    def test_sound_up_to_stop_is_delivered(self):
        """A tone played into the source is still sounding at stop(); the capture must end with it."""
        self.plug()
        tone = Path(self.folder.name, "tone.wav")
        with wave.open(str(tone), "wb") as file:
            file.setparams((1, 2, 16000, 0, "NONE", ""))
            file.writeframes(array.array("h", (int(8000 * math.sin(i / 5)) for i in range(48000))).tobytes())
        captured = Captured()
        captured.recorder.start(SOURCE)
        time.sleep(0.3)
        player = subprocess.Popen(["pw-cat", "-p", "--target", "0", str(tone)], env=self.env)
        self.link("pw-cat:output_MONO", f"{SOURCE}:input_MONO")
        time.sleep(1.5)
        captured.recorder.stop()
        player.terminate()
        player.wait()
        samples = array.array("h", captured.pcm)
        self.assertGreater(audio.loudness(samples[-800:]), -25)
        self.assertGreater(max(samples), 7000)
        self.assertGreater(max(captured.levels), 0.7)

    def link(self, output, target):
        deadline = time.monotonic() + 3
        while subprocess.run(["pw-link", output, target], env=self.env, stderr=subprocess.DEVNULL).returncode:
            self.assertLess(time.monotonic(), deadline, "could not play into the test source")
            time.sleep(0.05)

    def test_selected_microphone_is_gone(self):
        self.plug()
        captured = Captured()
        captured.recorder.start("unplugged")
        self.assertIn("selected microphone", captured.errors.get(timeout=5))
        captured.recorder.stop()

    def test_no_microphone(self):
        captured = Captured()
        captured.recorder.start()
        self.assertRegex(captured.errors.get(timeout=5), "No microphone|isn’t sending")
        captured.recorder.stop()

    def test_muted_microphone(self):
        self.plug()
        self.wpctl("1")
        captured = Captured()
        captured.recorder.start()
        self.assertIn("muted", captured.errors.get(timeout=5))
        captured.recorder.stop()
        self.wpctl("0")

    def wpctl(self, mute):
        subprocess.run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SOURCE@", mute], env=self.env, check=True, timeout=5)
        time.sleep(0.2)

    def test_unplugged_while_recording(self):
        unplug = self.plug()
        captured = Captured()
        captured.recorder.start()
        time.sleep(0.5)
        unplug()
        self.assertRegex(captured.errors.get(timeout=6), "disconnected|isn’t sending")
        captured.recorder.stop()
        self.assertGreater(len(captured.pcm), 8000)

    def test_no_sound_server(self):
        server = os.environ["PULSE_SERVER"]
        os.environ["PULSE_SERVER"] = "unix:/nonexistent"
        try:
            self.assertEqual(Recorder.devices(), [])
            captured = Captured()
            captured.recorder.start()
            self.assertIn("sound system", captured.errors.get(timeout=5))
            captured.recorder.stop()
        finally:
            os.environ["PULSE_SERVER"] = server


if __name__ == "__main__":
    unittest.main()
