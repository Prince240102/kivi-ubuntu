# Kivi for Ubuntu GNOME

A small, unofficial client for Sarvam's Kivi dictation service. Hold a hotkey, speak, release: the text is
typed at the cursor. A floating pill shows what is happening. If insertion fails the text is on the
clipboard, and every dictation is in the history window.

Target: Ubuntu 24.04+, GNOME, Wayland (X11 sessions also work). Python 3.12, only packages from Ubuntu's archive.
No Kivi binaries or assets are included.

## Processes

- `kivi` (main): GTK 4 / libadwaita application, native Wayland. Owns hotkey, microphone, network, history, windows.
- `kivi.pill` (helper): GTK 3 forced onto X11 (XWayland), because Wayland lets no client place itself, stay on
  top, or set the clipboard without focus. It draws the pill, owns the clipboard and the tray icon.

## Modules and their interfaces

All callbacks from threads are marshalled by the caller (`app.py`) with `GLib.idle_add`.

### `kivi/service.py`, `kivi/auth.py`, `kivi/secrets.py` (no GTK import)

    class Service:                         # runs an asyncio loop on its own thread; aiohttp
        def __init__(self, secrets, *, endpoints=PRODUCTION)
        account: Account | None            # email, name, user_id
        def restore(self) -> Future[Account | None]
        def sign_in_google(self, open_url) -> Future[Account]
        def sign_in_password(self, email, password) -> Future[Account]
        def request_code(self, email) -> Future[None]
        def submit_code(self, code) -> Future[Account]
        def sign_out(self) -> Future[None]
        def usage(self) -> Future[Usage]   # words, limit (None = unlimited), plan, period: month | week, week_words
        def privacy(self) -> Future[Privacy]            # zdr: bool | None, enforced_by_org, retention_off: bool | None
        def set_zdr(self, on: bool) -> Future[Privacy]
        def start_take(self, *, zdr: bool, on_interim) -> Take
        def close(self)

    class Take:                            # audio pushed before the socket is ready is buffered
        def push(self, pcm: bytes)         # 16 kHz mono s16le, any chunk size, any thread
        def finish(self) -> Future[Result] # text, raw_text, language, zdr_active: bool | None
        def cancel(self)

    class ServiceError(Exception): code, message   # message is fit to show to the user
        codes: signed_out, offline, timeout, quota, no_speech, rejected, server

Futures are `concurrent.futures.Future`. `secrets` has `get(key)`, `set(key, value)`, `delete(key)`; the real one uses
the GNOME keyring (libsecret), tests pass a dict-backed one.

### `kivi/hotkey.py`, `kivi/audio.py`, `kivi/insert.py` (no GTK import)

    class Hotkey:                          # passive evdev reader; never grabs a device
        def __init__(self, chord: str, on_down, on_up, on_escape)    # chord like "ctrl+super"
        def start(self); def stop(self)    # start raises PermissionError when input devices are unreadable
        def set_chord(self, chord)
        def capture(self, on_chord)        # report the next chord pressed, for the settings row
        def cancel_capture(self)
        listening: bool                    # set during hands-free dictation, so that Escape is reported
        on_up(cancelled: bool)             # cancelled when another key was pressed during the hold

    class Recorder:                        # PipeWire/PulseAudio; 16 kHz mono s16le
        def __init__(self, on_pcm, on_level, on_error); def start(self, device=None); def stop(self) -> None
        @staticmethod def devices() -> list[Device]   # id, name, default

    def paste(shift: bool = False) -> None # Ctrl+V, or Ctrl+Shift+V for terminals, through /dev/uinput
    def focused_app() -> FocusedApp | None # name, is_terminal; best effort

### `kivi/store.py`, `kivi/window.py` (GTK 4, Adw)

    class Store:                           # SQLite at $XDG_DATA_HOME/kivi/history.db, mode 0600
        def add(self, text, raw="", status="inserted", error=None, seconds=0.0, audio=None) -> int
        def update(self, id, **fields); def get(self, id); def delete(self, id); def clear(self)
        def list(self, query="", limit=200, before=None) -> list[Row]
        status: inserted | copied | failed      # failed rows may keep `audio` (wav path) so they can be retried

    class Settings:                        # JSON at $XDG_CONFIG_HOME/kivi/settings.json
        zdr = True, chord = "ctrl+super", microphone = None, autostart = False, sounds = True

    class MainWindow(Adw.ApplicationWindow):
        def __init__(self, app, store, settings, service, controller)

`controller` (in `app.py`) offers `toggle()`, `copy(text, done=None)`, `retry(id)`, `apply_settings()`,
`capture_chord(cb)` and `cancel_capture()`.

### `kivi/pill.py` (GTK 3, separate process, JSON lines)

stdin:
`{"state": "listening|transcribing|inserted|failed|hidden", "text": "", "level": 0.0, "copyable": true, "controls": false}`
and `{"copy": "text", "id": 7}`. `controls` shows the cancel and finish buttons while listening; pointing at the pill does
so too. `inserted` shows the text and fades after 2.5 s, `failed` after 2.5 s or 5 s when `copyable`, which adds a copy
button to both. Both stay while the pointer moves over them, and clicking them opens the window.

stdout: `{"event": "ready|copied|copy|open|cancel|finish|toggle|quit", "id": 7}`. `copied` means the clipboard is owned
and serving the text. The helper exits when stdin closes. It never takes keyboard focus.

### `kivi/app.py`

Glue: hotkey down -> recorder + take + pill; up -> finish -> clipboard -> paste -> store. Single instance;
`kivi --toggle` starts or stops hands-free dictation (for a GNOME custom shortcut); `kivi --hidden` for autostart.
A take that fails to transcribe keeps its audio locally for Retry; successful takes never write audio to disk.

## Privacy

ZDR (zero data retention) is on by default: each take is sent as incognito and the account's data retention setting
is turned off. Kivi reports ZDR separately from retention, and never confirms a single take, so the client shows only
what the server says. Audio still goes to Kivi for transcription. History stays on this computer.
Google sign-in returns through Sarvam's own page (`auth/done/windows`), the only return address their server allows.
The client identifies itself as `linux` and sends no telemetry, screen contents or window titles.
