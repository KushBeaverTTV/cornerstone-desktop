# Cornerstone Android bridge

A small Python-standard-library HTTP service that lets an Android companion use
the existing Cornerstone dictation pipeline on the PC. It binds to the PC's
Tailscale IPv4 address by default and never exposes the Qwen, Whisper, or CPU
STT ports.

The bridge does **not** read the Mistral API-key file. The existing dictation
backend remains responsible for its own credentials and model calls.

## Run

```bash
cd ~/.local/share/cornerstone-desktop/android-bridge
python3 android_bridge.py
```

On first start the bridge creates:

```text
~/.config/cornerstone-android-bridge/config.json
```

with a random bearer token and mode `0600`. The token is never printed or written
to normal logs. Read it locally when pairing the Android app:

```bash
python3 -c 'import json, os; print(json.load(open(os.path.expanduser("~/.config/cornerstone-android-bridge/config.json")))["token"])'
```

To override the detected Tailscale address, or to test on loopback:

```bash
python3 android_bridge.py --bind 127.0.0.1 --port 8787
```

Useful options:

```text
--config PATH                    private token config
--dictation-config-dir PATH      Cornerstone config/profile directory
--dictation-bin PATH             existing dictation backend
--also-bind IPV4[:PORT]          extra IPv4 (and optional port) to listen on (repeatable)
--port PORT                      default 8787
--max-duration-seconds SECONDS   default 600
--max-upload-bytes BYTES         default 20 MiB
--transcriber-timeout-seconds S default 300
```

## API

All endpoints require:

```text
Authorization: Bearer <token>
```

### `GET /v1/health`

Returns a small service health object. It does not contact the speech models.

### `POST /v1/transcribe`

Send a complete WAV body with `Content-Type: audio/wav`.

Required audio format:

- 16,000 Hz
- mono
- 16-bit PCM
- at least 0.3 seconds and no more than 600 seconds by default
- no more than 20 MiB by default

The bridge validates the WAV, writes it to a private temporary file with mode
`0600`, invokes:

```text
omarchy-dictation-cornerstone transcribe-file <temporary.wav>
```

and deletes the temporary directory immediately afterwards. No audio is retained
by the bridge. Only one transcription runs at a time; a concurrent request gets
`409`.

Success response:

```json
{
  "text": "transcribed and polished text",
  "request_id": "0f5f0f8e-6b7d-4f8d-a3f0-3f5f6f0f8e10",
  "duration_ms": 1234
}
```

### `POST /v1/audio/transcriptions` (OpenAI-compatible, for dictation clients)

Lets any app with an "OpenAI-compatible" dictation provider use the same
pipeline. Same bearer auth, `multipart/form-data` body (Content-Length or
`Transfer-Encoding: chunked`), with the WAV in the `file` part. Other form
fields (`model`, `language`, `languages[]`, `response_format`, `prompt`) are
accepted and ignored. The WAV rules, size limit and one-at-a-time lock are the
same as `/v1/transcribe`; the success body is the same JSON (`text`, ...).

Errors on this endpoint use the OpenAI shape `{"error": {"message": "..."}}`;
all other endpoints keep `{"error": "..."}`.

To let an app on this PC reach the bridge over loopback while it also listens on
Tailscale, add `--also-bind IPV4[:PORT]` (repeatable; the port defaults to
`--port`). It shares the same bridge and lock. If something else already uses
`127.0.0.1:8787` (for example another local service), give the extra address its
own port:

```bash
python3 android_bridge.py --also-bind 127.0.0.1:8788
```

Then point the app at `http://127.0.0.1:8788/v1` with the bridge token as the key.
Android keeps using the Tailscale address on port 8787.

### `GET /v1/profile`

Returns the exact shared profile shape:

```json
{
  "schemaVersion": 1,
  "revision": 3,
  "settings": {
    "language": "en",
    "style": "natural",
    "polish": true
  },
  "documents": {
    "vocabulary": {"text": "...", "sha256": "..."},
    "replacements": {"text": "...", "sha256": "..."},
    "polishSystem": {"text": "...", "sha256": "..."}
  }
}
```

The response includes:

```text
ETag: "3"
```

Only `language`, `style`, and `polish` are selected from `config.json`. Other PC
settings, endpoints, microphone choices, credentials, and state are not exposed.

### `POST /v1/profile`

Send the same full JSON shape returned by `GET /v1/profile`, with every document
present and each `sha256` matching its `text`. Include the current revision as a
standard quoted `If-Match` header:

```text
Content-Type: application/json
If-Match: "3"
```

The update is serialized, staged, and atomically replaces each changed file. A
successful update returns the new profile and:

```text
ETag: "4"
```

If the revision is stale, the server returns `409` with the current profile JSON
and current `ETag`. No files are changed. Direct edits made on the PC are detected
by hash and advance the revision on the next profile read.

## systemd user service

Example: `~/.config/systemd/user/cornerstone-android-bridge.service`

```ini
[Unit]
Description=Cornerstone Android companion bridge
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 %h/.local/share/cornerstone-desktop/android-bridge/android_bridge.py --port 8787
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
Restart=on-failure
RestartSec=3
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=/tmp %h/.config/cornerstone-android-bridge %h/.config/omarchy/dictation-cornerstone %h/.local/state/omarchy-dictation-cornerstone

[Install]
WantedBy=default.target
```

Enable it with:

```bash
systemctl --user daemon-reload
systemctl --user enable --now cornerstone-android-bridge.service
journalctl --user -u cornerstone-android-bridge.service -f
```

The service needs the `tailscale` command on `PATH` for default address discovery.
If the PC's Tailscale daemon starts later, either add an appropriate dependency
or start this service after Tailscale is ready.

Do **not** add `PrivateTmp=true` to this service. The bridge passes a temporary
WAV path to the existing dictation backend, and the separate Qwen speech service
must be able to open that same path. The bridge still creates a mode-`0700`
temporary directory and a mode-`0600` WAV, and deletes both immediately after the
request. With `PrivateTmp`, Whisper succeeds through the bridge's HTTP call but
Qwen fails with `cannot read WAV`, silently degrading phone dictation to
Whisper-only.

## Tests

The tests use temporary directories and a fake transcriber; they do not call the
real speech services or read real credentials.

```bash
cd ~/.local/share/cornerstone-desktop/android-bridge
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest -v test_android_bridge.py
```
