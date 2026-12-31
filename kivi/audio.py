"""Microphone capture through libpulse, which PipeWire serves on Ubuntu.

libpulse comes with every Ubuntu desktop, connects in milliseconds, and its asynchronous API lets a stalled
microphone be noticed; the simpler pa_simple_read would block for ever, and GStreamer takes longer to start.
"""

import array
import ctypes
import math
import threading
import time
from ctypes import POINTER, byref, c_char_p, c_int, c_size_t, c_uint8, c_uint32, c_uint64, c_void_p
from dataclasses import dataclass

RATE = 16000
BYTES_PER_SECOND = RATE * 2
FRAGMENT = BYTES_PER_SECOND // 50           # 20 ms
LEVEL_SAMPLES = RATE // 40
STALL_TIMEOUT = 3.0
FLUSH_LIMIT = 0.4
SILENCE_DB = -75

_S16LE = 3
_READY, _FAILED, _TERMINATED = 2, 3, 4      # stream states
_CONTEXT_READY, _CONTEXT_FAILED = 4, 5
_NO_AUTOSPAWN = 1
# INTERPOLATE_TIMING | AUTO_TIMING_UPDATE | DONT_MOVE | ADJUST_LATENCY. Without DONT_MOVE an unplugged microphone is
# replaced by whatever is left, possibly the monitor of an output, and the rest of the take is silence.
_STREAM_FLAGS = 0x2 | 0x8 | 0x200 | 0x2000
_INVALID = 0xFFFFFFFF


class _SampleSpec(ctypes.Structure):
    _fields_ = [("format", c_int), ("rate", c_uint32), ("channels", c_uint8)]


class _ChannelMap(ctypes.Structure):
    _fields_ = [("channels", c_uint8), ("map", c_int * 32)]


class _Volume(ctypes.Structure):
    _fields_ = [("channels", c_uint8), ("values", c_uint32 * 32)]


class _BufferAttr(ctypes.Structure):
    _fields_ = [(name, c_uint32) for name in ("maxlength", "tlength", "prebuf", "minreq", "fragsize")]


class _SourceInfo(ctypes.Structure):        # the leading fields of pa_source_info
    _fields_ = [("name", c_char_p), ("index", c_uint32), ("description", c_char_p), ("sample_spec", _SampleSpec),
                ("channel_map", _ChannelMap), ("owner_module", c_uint32), ("volume", _Volume), ("mute", c_int),
                ("monitor_of_sink", c_uint32)]


class _ServerInfo(ctypes.Structure):        # the leading fields of pa_server_info
    _fields_ = [("user_name", c_char_p), ("host_name", c_char_p), ("server_version", c_char_p),
                ("server_name", c_char_p), ("sample_spec", _SampleSpec), ("default_sink", c_char_p),
                ("default_source", c_char_p)]


_SourceCallback = ctypes.CFUNCTYPE(None, c_void_p, POINTER(_SourceInfo), c_int, c_void_p)
_ServerCallback = ctypes.CFUNCTYPE(None, c_void_p, POINTER(_ServerInfo), c_void_p)

_pulse = ctypes.CDLL("libpulse.so.0")
for _name, _result, *_arguments in (
    ("pa_mainloop_new", c_void_p),
    ("pa_mainloop_free", None, c_void_p),
    ("pa_mainloop_get_api", c_void_p, c_void_p),
    ("pa_mainloop_prepare", c_int, c_void_p, c_int),
    ("pa_mainloop_poll", c_int, c_void_p),
    ("pa_mainloop_dispatch", c_int, c_void_p),
    ("pa_mainloop_wakeup", None, c_void_p),
    ("pa_context_new", c_void_p, c_void_p, c_char_p),
    ("pa_context_connect", c_int, c_void_p, c_char_p, c_int, c_void_p),
    ("pa_context_get_state", c_int, c_void_p),
    ("pa_context_disconnect", None, c_void_p),
    ("pa_context_unref", None, c_void_p),
    ("pa_context_get_source_info_list", c_void_p, c_void_p, _SourceCallback, c_void_p),
    ("pa_context_get_source_info_by_name", c_void_p, c_void_p, c_char_p, _SourceCallback, c_void_p),
    ("pa_context_get_server_info", c_void_p, c_void_p, _ServerCallback, c_void_p),
    ("pa_operation_get_state", c_int, c_void_p),
    ("pa_operation_unref", None, c_void_p),
    ("pa_stream_new", c_void_p, c_void_p, c_char_p, POINTER(_SampleSpec), c_void_p),
    ("pa_stream_connect_record", c_int, c_void_p, c_char_p, POINTER(_BufferAttr), c_int),
    ("pa_stream_get_state", c_int, c_void_p),
    ("pa_stream_get_device_name", c_char_p, c_void_p),
    ("pa_stream_get_latency", c_int, c_void_p, POINTER(c_uint64), POINTER(c_int)),
    ("pa_stream_peek", c_int, c_void_p, POINTER(c_void_p), POINTER(c_size_t)),
    ("pa_stream_drop", c_int, c_void_p),
    ("pa_stream_disconnect", c_int, c_void_p),
    ("pa_stream_unref", None, c_void_p),
):
    _function = getattr(_pulse, _name)
    _function.restype, _function.argtypes = _result, _arguments


@dataclass
class Device:
    id: str
    name: str
    default: bool


class MicrophoneError(Exception):
    """The message is fit to show to the user."""


class _Connection:
    """A libpulse context with its own main loop, driven by the calling thread."""

    def __init__(self):
        self.loop = _pulse.pa_mainloop_new()
        self.context = _pulse.pa_context_new(_pulse.pa_mainloop_get_api(self.loop), b"Kivi")

    def open(self):
        _pulse.pa_context_connect(self.context, None, _NO_AUTOSPAWN, None)
        self.wait(lambda: _pulse.pa_context_get_state(self.context) == _CONTEXT_READY)

    def step(self, seconds):
        """Handle what is pending, waiting for it up to `seconds`."""
        _pulse.pa_mainloop_prepare(self.loop, int(seconds * 1_000_000))
        _pulse.pa_mainloop_poll(self.loop)
        _pulse.pa_mainloop_dispatch(self.loop)
        if _pulse.pa_context_get_state(self.context) >= _CONTEXT_FAILED:
            raise MicrophoneError("Kivi can’t reach the sound system. Log out and back in, then try again.")

    def wait(self, done):
        deadline = time.monotonic() + STALL_TIMEOUT
        while not done():
            if time.monotonic() > deadline:
                raise MicrophoneError("The sound system isn’t responding. Log out and back in, then try again.")
            self.step(0.1)

    def finish(self, operation):
        self.wait(lambda: _pulse.pa_operation_get_state(operation) != 0)
        _pulse.pa_operation_unref(operation)

    def disconnect(self):
        _pulse.pa_context_disconnect(self.context)
        _pulse.pa_context_unref(self.context)


class Recorder:
    """Calls back on its own thread. A recorder can be started again after stop()."""

    def __init__(self, on_pcm, on_level, on_error):
        self._on_pcm, self._on_level, self._on_error = on_pcm, on_level, on_error
        self._thread = None

    def start(self, device=None):
        """Start capturing from a device id, or from the default microphone."""
        self._stopping = threading.Event()
        self._connection = _Connection()
        self._samples = array.array("h")
        self._meter = Meter()
        self._thread = threading.Thread(target=self._run, args=(device,), name="recorder", daemon=True)
        self._thread.start()

    def stop(self):
        """Deliver everything said up to now, then release the microphone."""
        if self._thread is None:
            return
        self._stopping.set()
        _pulse.pa_mainloop_wakeup(self._connection.loop)
        self._thread.join()
        self._thread = None
        _pulse.pa_mainloop_free(self._connection.loop)  # not earlier: stop() may have to wake it

    @staticmethod
    def devices():
        """The microphones and other inputs. Empty if the sound system is unreachable."""
        found, default = [], []

        @_SourceCallback
        def source(_context, info, end, _data):
            if not end and info[0].monitor_of_sink == _INVALID:
                found.append((info[0].name.decode(), info[0].description.decode()))

        @_ServerCallback
        def server(_context, info, _data):
            default.append((info[0].default_source or b"").decode())

        connection = _Connection()
        try:
            connection.open()
            connection.finish(_pulse.pa_context_get_server_info(connection.context, server, None))
            connection.finish(_pulse.pa_context_get_source_info_list(connection.context, source, None))
        except MicrophoneError:
            return []
        finally:
            connection.disconnect()
            _pulse.pa_mainloop_free(connection.loop)
        return [Device(name, description, name == default[0]) for name, description in found]

    def _run(self, device):
        connection = self._connection
        stream = None
        try:
            connection.open()
            stream = _pulse.pa_stream_new(connection.context, b"Dictation", byref(_SampleSpec(_S16LE, RATE, 1)), None)
            self._record(connection, stream, device)
        except MicrophoneError as error:
            self._on_error(str(error))
        finally:
            if stream:
                _pulse.pa_stream_disconnect(stream)
                _pulse.pa_stream_unref(stream)
            connection.disconnect()

    def _record(self, connection, stream, device):
        attributes = _BufferAttr(_INVALID, _INVALID, _INVALID, _INVALID, FRAGMENT)
        _pulse.pa_stream_connect_record(stream, device and device.encode(), byref(attributes), _STREAM_FLAGS)
        last_data = time.monotonic()
        checked = False
        while not self._stopping.is_set():
            connection.step(0.25)
            state = _pulse.pa_stream_get_state(stream)
            if state >= _FAILED:
                raise MicrophoneError(
                    "The microphone was disconnected." if checked else
                    "The selected microphone isn’t available. Choose another one in Kivi’s settings." if device else
                    "No microphone was found. Connect one and try again.")
            if state == _READY and not checked:
                checked = True
                self._check_source(connection, _pulse.pa_stream_get_device_name(stream))
            if self._deliver(stream):
                last_data = time.monotonic()
            elif time.monotonic() - last_data > STALL_TIMEOUT:
                raise MicrophoneError("The microphone isn’t sending any sound. Check that it’s connected.")
        if checked:
            self._flush(connection, stream)

    def _check_source(self, connection, name):
        problems = []

        @_SourceCallback
        def source(_context, info, end, _data):
            if end:
                return
            if info[0].monitor_of_sink != _INVALID:  # what the server falls back to without a microphone
                problems.append("No microphone was found. Connect one and try again.")
            elif info[0].mute:
                problems.append("Your microphone is muted. Turn it on in Settings, under Sound.")

        connection.finish(_pulse.pa_context_get_source_info_by_name(connection.context, name, source, None))
        if problems:
            raise MicrophoneError(problems[0])

    def _flush(self, connection, stream):
        """Read on until the audio that was still on its way when stop() was called has arrived."""
        latency, negative = c_uint64(), c_int()
        if _pulse.pa_stream_get_latency(stream, byref(latency), byref(negative)) < 0:
            latency.value = 100_000
        owed = 0 if negative else min(latency.value / 1_000_000, FLUSH_LIMIT) * BYTES_PER_SECOND
        deadline = time.monotonic() + FLUSH_LIMIT
        while owed > 0 and time.monotonic() < deadline:
            connection.step(0.02)
            owed -= self._deliver(stream)

    def _deliver(self, stream):
        """Pass on everything that has arrived; returns the number of bytes."""
        total = 0
        if _pulse.pa_stream_get_state(stream) != _READY:
            return total
        data, size = c_void_p(), c_size_t()
        while _pulse.pa_stream_peek(stream, byref(data), byref(size)) == 0 and size.value:
            # A null pointer with a size is a gap in the recording.
            pcm = ctypes.string_at(data, size.value) if data else bytes(size.value)
            _pulse.pa_stream_drop(stream)
            total += len(pcm)
            self._on_pcm(pcm)
            self._measure(pcm)
        return total

    def _measure(self, pcm):
        self._samples.frombytes(pcm)
        while len(self._samples) >= LEVEL_SAMPLES:
            block, self._samples = self._samples[:LEVEL_SAMPLES], self._samples[LEVEL_SAMPLES:]
            self._on_level(self._meter.level(loudness(block)))


def loudness(samples):
    """In decibels below full scale."""
    mean_square = math.sumprod(samples, samples) / len(samples) / 32768 ** 2
    return max(SILENCE_DB, 10 * math.log10(mean_square)) if mean_square else SILENCE_DB


class Meter:
    """Turns loudness into 0..1 between the noise of the room and the loudest recent speech.

    Microphones differ by 40 dB in how loud they deliver the same voice, so no fixed scale suits them all.
    """

    GATE = 6                # above the noise before anything is shown
    RANGE = 20              # from there to 1, at least; otherwise it would amplify noise
    DRIFT = 6 / 40          # per block, 6 dB a second

    def __init__(self):
        self._floor = -50   # until the first pause, assume a fairly quiet room
        self._peak = SILENCE_DB

    def level(self, decibels):
        self._floor = min(decibels, self._floor + self.DRIFT)
        bottom = self._floor + self.GATE
        self._peak = max(decibels, self._peak - self.DRIFT)
        return max(0.0, (decibels - bottom) / max(self.RANGE, self._peak - bottom))
