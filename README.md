# Cornerstone Desktop

The tools behind the Cornerstone bar plugins on Omarchy, by Kush Beaver
Productionz. Run `./install.sh` to link them into place (or
`./install.sh --configure` to also install/update all Cornerstone plugins and
auto-tailor `~/.config/omarchy/shell.json` to your hardware).

| Path | What it is |
|---|---|
| `bin/cornerstone-device` | Auto-discovers this PC (desktop vs laptop, Apple Silicon / AMD / NVIDIA / Intel GPU, display width, capture backend, browsers, services) and prints a JSON or `--human` profile |
| `bin/cornerstone-sync` | Installs/updates all Cornerstone Omarchy plugins and (`--configure`) tailors `shell.json` for the detected device |
| `bin/cornerstone-capture` | Multi-device screen recording & replay-buffer controller (`gpu-screen-recorder` on supported GPUs, Omarchy `wf-recorder` fallback on Apple Silicon / laptops) |
| `bin/omarchy-dictation-cornerstone` (`cornerstone`) | Cornerstone dictation: hold a key, talk, the text lands in the focused window. Speech to text by Mistral Voxtral or the local models (Qwen3-ASR with Whisper as referee), Mistral cleanup, per-app styles, snippets, history. `cornerstone panic` is the emergency stop; recordings stop by themselves after 10 minutes |
| `bin/cornerstone-dictation-dashboard`, `bin/cornerstone-dictation-open`, `dictation/` | Dictation dashboard: a local-only web app (127.0.0.1:29340) that follows the Omarchy theme. `cornerstone dashboard` opens it. See [Dictation](#dictation) |
| `bin/cornerstone-jarvis` + `jarvis/jarvisd.py` | Cornerstone Jarvis: hands-free `"Hey Jarvis"` wake word (`openWakeWord`), local GPU STT, streaming `agy` agent bridge, and Piper British TTS voice replies integrated into the Dynamic Island |
| `bin/cornerstone-gpu-watch` | Warns when dictation uses too much GPU or runs slow |
| `bin/app-summon` | One window per app: brings it to your workspace, closes extra copies, or launches it |
| `bin/discord-ctl`, `bin/muse-ctl`, `bin/cornerstone-hq-open` | Window and action helpers for the Discord, Muse and HQ widgets |
| `bin/webapp-chrome` | Opens a URL as an app window in the first installed Chromium-family browser (Chrome, Chromium, Brave, Vivaldi, Edge) |
| `bin/taskman-end` | End task for Cornerstone Stats: ends every copy of a program, refuses desktop-critical ones |
| `muse-agent/` | Muse quota reader: a Chrome/Chromium/Brave add-on plus its local helper. Load `usage-extension` with Load unpacked in `chrome://extensions` |
| `systemd/` | User services installed selectively based on detected hardware (pass `--all-systemd` to copy everything) |

The plugins themselves: cornerstone-stats, cornerstone-island,
cornerstone-phones, cornerstone-audio, cornerstone-discord, cornerstone-muse,
cornerstone-dictation, cornerstone-hq-widget, cornerstone-gpu,
cornerstone-capture, cornerstone-rig, cornerstone-worktrees, cornerstone-parked.

## Dictation

`./install.sh` seeds `~/.config/omarchy/dictation-cornerstone` (never
overwriting what is there) and starts the dashboard service. On a fresh machine
the engine is Mistral, so no local models are needed, only a Mistral API key.

1. `cornerstone dashboard`, then Settings: paste the Mistral key and press Test.
   The key is stored in `~/.config/omarchy/dictation-cornerstone/api_key`
   (mode 600) and is never sent anywhere but `api.mistral.ai`.
2. Bind keys to `cornerstone start` / `cornerstone stop` (hold to talk) or
   `cornerstone toggle`.

| Dashboard page | What it does |
|---|---|
| Home | Words, words per minute, streak, time saved against typing at 40 wpm, words per day, apps you dictate into |
| History | Every dictation with what was heard and what was typed; search, copy, delete. Kept in `~/.local/state/omarchy-dictation-cornerstone/history.jsonl` (mode 600, newest 2000), switchable off |
| Dictionary | Vocabulary the transcriber should spell your way, and corrections |
| Snippets | Say a short phrase, get a longer text typed |
| Styles | Writing styles for the cleanup step, and rules that pick a style by the focused window |
| Settings | Mistral key and models, engine, behavior switches, log |

The dashboard only answers on 127.0.0.1 and refuses requests that come from
other websites. Tests: `python3 -m unittest tests.test_dictation` (runs the
engine and the dashboard against a stand-in Mistral API; needs `jq`, `perl`,
`curl`).
