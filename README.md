# Cornerstone Desktop

![Cornerstone Desktop](assets/banner.png)

Desktop tools for [Omarchy](https://github.com/omacom/omarchy): voice dictation,
an optional "Hey Jarvis" voice assistant, screen-recording controls, and the
helpers behind the Cornerstone bar widgets.

This is a personal project that is being shared as it is. Some parts need
hardware or accounts you may not have. Each one is marked below.

## Start here

Check what your PC can run before you install anything. This changes nothing:

```sh
./bin/cornerstone-device --check
```

It prints what works, what is missing (with the Arch package that provides
it), and what is optional.

## What it does

| Part | What it is | Needs |
|---|---|---|
| `cornerstone` (`bin/omarchy-dictation-cornerstone`) | Dictation: press a key, speak, the text is typed or pasted. `cornerstone panic` is the emergency stop. Recordings stop by themselves after 10 minutes. | `wl-clipboard`, `wtype`, `pipewire` (for `pw-record`), `jq`, `curl`, and a Mistral API key (see Configure) |
| `cornerstone-jarvis` and `jarvis/` | "Hey Jarvis" wake word, spoken replies, and a command bridge to a local agent CLI. | A Python environment with the packages in `jarvis/requirements.txt`. Optional. See "Hey Jarvis" below. |
| `cornerstone-device` | Looks at this PC (GPU, monitors, browsers, optional hardware) and reports what will work. | Nothing extra |
| `cornerstone-capture` | Screen recording and a replay buffer. | `gpu-screen-recorder` or `wf-recorder` |
| `cornerstone-sync` | Installs and updates the Cornerstone Omarchy bar plugins from GitHub. | The `omarchy` command |
| `android-bridge/` | A small service that lets the Cornerstone Keyboard app on Android use this PC's speech pipeline over Tailscale. | `tailscale`, and a phone on the same tailnet. Optional. |
| `muse-agent/` | A Chromium extension and helper that show your Muse usage in the bar. | Chrome, Chromium, Brave, Vivaldi or Edge, and a Muse account. Optional. |
| `bin/app-summon`, `bin/webapp-chrome`, `bin/taskman-end`, `bin/discord-ctl`, `bin/muse-ctl`, `bin/cornerstone-hq-open` | Window and action helpers for the bar widgets. | `hyprctl` (Hyprland), `notify-send` (`libnotify`) |
| `bin/cornerstone-gpu-watch` | Warns when GPU use is high or dictation runs slowly. | A discrete GPU and `systemd` user timers |
| `systemd/` | User services. `install.sh` copies only the ones this PC can use. | `systemd` user session |

## Install

The tools target Omarchy (Arch Linux with Hyprland). Install the packages you
want first. Names are Arch package names:

```sh
sudo pacman -S --needed jq curl wl-clipboard wtype libnotify gpu-screen-recorder
```

Use `wf-recorder` instead of `gpu-screen-recorder` on Apple Silicon or on a PC
without a supported GPU. `tailscale` is only needed for the Android bridge.
`pipewire` (which provides `pw-record`) and `hyprland` (which provides
`hyprctl`) come with Omarchy.

Then:

```sh
git clone https://github.com/KushBeaverTTV/cornerstone-desktop.git
cd cornerstone-desktop
./install.sh --dry-run   # shows what would change, changes nothing
./install.sh             # installs
```

`install.sh` reports what it installed, what it skipped and why, and then runs
the same check as above. It never runs `sudo`. It does not overwrite a service
file you already have. Run it again at any time.

Options:

- `--plugins`: also install and update the Cornerstone Omarchy bar plugins.
- `--configure`: also set up `~/.config/omarchy/shell.json` for this PC (implies `--plugins`). A backup is made first.
- `--all-systemd`: copy every service, even the ones this PC does not need.
- `--dry-run`, `-h` / `--help`.

Make sure `~/.local/bin` is on your `PATH`.

## Configure

**Dictation.** The default engine is `local`, which needs a local speech server.
That server is not in this repository (see "Not finished"). To use dictation
today, put a Mistral API key in a file or environment variable, then switch the
engine:

```sh
mkdir -p ~/.config/omarchy/dictation-cornerstone
printf '%s\n' 'your-key-here' > ~/.config/omarchy/dictation-cornerstone/api_key
chmod 600 ~/.config/omarchy/dictation-cornerstone/api_key
cornerstone engine mistral
```

`MISTRAL_API_KEY` in the environment works too. Bind a key in your Hyprland
config to `cornerstone toggle`. Other commands: `cornerstone style natural|chat|email|code`,
`cornerstone polish-on|polish-off`, `cornerstone config` (prints the settings).

**Speech server overrides.** The optional speech services read
`~/.config/cornerstone/dictation.env`. See
[`systemd/cornerstone-dictation.env.example`](systemd/cornerstone-dictation.env.example).

**Hey Jarvis.** Create the Python environment the service expects, then start it:

```sh
python3 -m venv ~/.local/share/cornerstone-jarvis/venv
~/.local/share/cornerstone-jarvis/venv/bin/pip install -r jarvis/requirements.txt
systemctl --user enable --now cornerstone-jarvis.service
```

The voice and wake-word models are downloaded separately. The official "Hey Jarvis"
wake-word model is listed as CC BY-NC-SA 4.0, which is non-commercial (see [NOTICE.md](NOTICE.md)).
Extra folders for an agent CLI can go in `~/.config/cornerstone/jarvis.env`.

**Android bridge.** Run it with `android-bridge/android_bridge.py`. The bridge
needs a token file (created on first run) and listens on your Tailscale address.
Details are in [android-bridge/README.md](android-bridge/README.md).

## Troubleshooting

- **A part says "missing".** Run `./bin/cornerstone-device --check`. Install the package it names, then run `./install.sh` again.
- **Dictation does nothing.** Check the engine with `cornerstone config`. If it is `local`, switch to Mistral as shown above. To stop a recording that is stuck, run `cornerstone panic`.
- **Jarvis service does not start.** It is skipped until the Python environment exists. Check `systemctl --user status cornerstone-jarvis`.
- **The Muse meter does not update.** The browser must have been opened once (so its profile folder exists), then `./install.sh` must be run again. Load `muse-agent/usage-extension` with "Load unpacked" in `chrome://extensions`. If you installed an earlier version, run `./install.sh` again and reload the extension there: the helper is now registered as `cornerstone_muse`, and the old `com.kushbeaverttv.muse_usage` manifest is removed.
- **Nothing is installed to `~/.local/bin`.** Add `export PATH="$HOME/.local/bin:$PATH"` to your shell profile.

## Not finished

- The local speech servers (the Whisper and Qwen services in `systemd/`) need
  builds and model files that are not in this repository. Their units are
  skipped until those files exist.
- The Wispr Flow dictation engine is not included in this version.
- `bin/cornerstone-hq-open` opens a local web app on `127.0.0.1:5188`. That app is not in this repository, so the command only helps if you run that app yourself.
- The Android bridge is tested with unit tests. It has not been tested with a
  phone on every network.
- Jarvis is tested for its helper logic only, not for a full voice session on
  a machine other than the author's.

## Where this came from and why

These tools were written for one Omarchy desktop with Hyprland, PipeWire and an
AMD GPU, and they are being shared as they are. Where a part depends on that
setup, the code checks for it and skips the part when it is missing, or it reads
a setting you can change.

Thanks to the projects this builds on:

- [Omarchy](https://github.com/omacom/omarchy), the desktop these tools run on (MIT).
- [openWakeWord](https://github.com/dscripka/openWakeWord), wake-word detection.
- [Piper](https://github.com/rhasspy/piper) and [kokoro-onnx](https://github.com/thewh1teagle/kokoro-onnx), spoken replies.
- [Tailscale](https://tailscale.com), for the Android bridge.

Third-party licences and model terms are listed in [NOTICE.md](NOTICE.md).

## Tests

Run from the repository root. The Jarvis tests need `numpy` in the Python you use.

```sh
python3 -m unittest discover -s android-bridge -p 'test_*.py'
python3 -m unittest tests/test_device.py
python3 tests/test_jarvis.py
(cd jarvis && python3 -m unittest discover -p 'test_*.py')
```

## Licence

MIT. See [LICENSE](LICENSE).
