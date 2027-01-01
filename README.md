# Kivi for Ubuntu GNOME

A small, unofficial client for Sarvam's Kivi dictation service. Hold a hotkey, speak, release: the text is typed at
the cursor. It is an independent project, not made by or affiliated with Sarvam, and contains none of their binaries
or artwork. You need a Kivi account.

## Install

Needs Ubuntu 24.04 or newer with GNOME, on Wayland or X11.

With the package, `kivi-linux_<version>_all.deb`, from the folder it is in:

    sudo apt install ./kivi-linux_*_all.deb

From the source, which builds the package in `dist/` and installs it:

    ./install.sh

Then open Kivi from the app grid. To update, install the newer package the same way, then quit and reopen Kivi.

The package lets **every program you run while logged in at this computer read your key presses, passwords included,
and send its own**: Wayland offers no hold-to-talk hotkey and no way to paste into another app, so Kivi reads the
keyboard devices and pastes through `/dev/uinput`. The access is for the user logged in at the screen only, and
`packaging/60-kivi.rules` is the rule that gives it.

`./uninstall.sh` removes the package. Your history (`~/.local/share/kivi`) and settings (`~/.config/kivi`) are kept.

## Use

Open Kivi and sign in. Then, in any app:

- **Hold Ctrl+Super**, speak, and release. Change the shortcut in the preferences.
- **Escape** cancels. Point at the pill for a cross that does the same, and a check mark that inserts the text.
- **Quit** with the power button in the window, Ctrl+Q, or the menu of the icon in the top bar. Closing the window
  leaves Kivi running.
- **Hands-free:** choose *Start dictation* in the tray menu, or run `kivi-linux --toggle`, which you can bind to a key
  in Settings → Keyboard → Custom Shortcuts. Do the same again to stop.

The pill at the bottom of the screen shows what is happening. The text is also left on the clipboard, and every
dictation is in the history window. If a dictation fails, its recording is kept so that you can retry it there.

## Privacy

- Your voice is sent to Sarvam to be transcribed.
- Zero data retention (ZDR) is on by default: each dictation is sent as incognito, and your account's data retention
  setting is turned off. The preferences show what the server confirms, not just what was asked for.
- History stays on this computer. Audio is written to disk only for dictations that failed, for Retry.
- No telemetry, screen contents or window titles are sent. Your sign-in is stored in the GNOME keyring.

## Troubleshooting

- **The hotkey does nothing:** log out and back in, then check that `getfacl /dev/uinput` lists your user. Access is
  given only to the session at the screen, not over SSH or remote desktop.
- **Nothing is pasted:** the text is on the clipboard; press Ctrl+V, or Ctrl+Shift+V in a terminal.
- **No icon in the top bar:** run `gnome-extensions enable ubuntu-appindicators@ubuntu.com`. Everything else works
  without it.
- **The microphone is silent:** check the input device in Settings → Sound and in Kivi's preferences.
- **Anything else:** quit Kivi, run `kivi-linux` in a terminal, and read what it prints.

## Limits

- The pasted text replaces what was on the clipboard.
- Terminals need a different paste shortcut, and recognizing them is best effort.
- On Wayland the pill cannot always tell which monitor you are using; it then appears on the primary one.
- The service belongs to Sarvam. It can change, and this client can stop working, at any time.

## Development

    python3 -m kivi.app                             # run from the checkout
    python3 -m unittest tests.test_pill             # tests use a private Xvfb (xvfb, xclip, xdotool, x11-utils)

To release, raise `__version__` in `kivi/__init__.py`, commit it on `main`, and run `./release.sh`. It runs the tests,
builds the package, pushes `main` with a version tag, and creates a GitHub release with the package attached.
`./release.sh --dry-run` stops before publishing.
