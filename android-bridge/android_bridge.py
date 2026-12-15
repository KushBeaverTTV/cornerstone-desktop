#!/usr/bin/env python3
"""Cornerstone Android companion bridge.

A small stdlib-only HTTP service for the Tailscale LAN.  Audio is validated,
kept in a private temporary directory for the duration of one request, and
passed to the existing Cornerstone dictation backend.  The bridge never reads
or returns the Mistral API-key file.
"""

from __future__ import annotations

import argparse
import hashlib
import email.parser
import email.policy
import hmac
import http.server
import io
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import wave


SERVICE_NAME = "CornerstoneAndroidBridge"
SCHEMA_VERSION = 1
DEFAULT_PORT = 8787
DEFAULT_MIN_DURATION_SECONDS = 0.3
DEFAULT_MAX_DURATION_SECONDS = 600.0
DEFAULT_MAX_UPLOAD_BYTES = 20 * 1024 * 1024
DEFAULT_TRANSCRIBER_TIMEOUT_SECONDS = 300.0
MAX_PROFILE_BODY_BYTES = 1024 * 1024
OPENAI_TRANSCRIPTIONS_PATH = "/v1/audio/transcriptions"
MAX_CHUNK_LINE_BYTES = 4096

PROFILE_DOCUMENTS = {
    "vocabulary": "vocabulary.txt",
    "replacements": "replacements.txt",
    "polishSystem": "polish-system.txt",
}
PROFILE_SETTINGS = {"language", "style", "polish"}
SETTING_DEFAULTS = {"language": "en", "style": "natural", "polish": True}
TAILSCALE_IPV4_NETWORK = ipaddress.ip_network("100.64.0.0/10")

LOG = logging.getLogger(SERVICE_NAME)


class BridgeError(Exception):
    """An expected client-facing failure."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class ProfileConflict(BridgeError):
    def __init__(self, current_profile: dict):
        super().__init__(409, "profile revision conflict")
        self.current_profile = current_profile


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _atomic_write_bytes(path: Path, data: bytes, mode: int | None = None) -> None:
    """Write one file atomically, preserving a sensible private mode."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if mode is None:
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            mode = 0o600
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _atomic_write_text(path: Path, text: str, mode: int | None = None) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def _create_private_json(path: Path, payload: dict) -> None:
    """Create a JSON file without ever replacing a concurrent creator's file."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def ensure_bearer_token(config_path: Path) -> str:
    """Load the bridge token, creating a private config on first run.

    The token is deliberately never logged or printed by this module.
    """
    try:
        raw = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        _create_private_json(config_path, {"token": secrets.token_urlsafe(32)})
        # A concurrent first run may have created the file first.  Always use
        # the token that actually won the atomic create.
        try:
            raw = config_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise RuntimeError(f"cannot read bridge config: {exc}") from exc
        except UnicodeError as exc:
            raise RuntimeError("bridge config is not valid UTF-8") from exc
    except OSError as exc:
        raise RuntimeError(f"cannot read bridge config: {exc}") from exc
    except UnicodeError as exc:
        raise RuntimeError("bridge config is not valid UTF-8") from exc

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("bridge config is not valid JSON") from exc
    token = payload.get("token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or len(token) < 32:
        raise RuntimeError("bridge config must contain a non-empty bearer token")
    os.chmod(config_path, 0o600)
    return token


def tailscale_ipv4() -> str:
    """Return the machine's Tailscale IPv4 address without shelling out."""
    try:
        result = subprocess.run(
            ["tailscale", "ip", "-4"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("cannot determine Tailscale IPv4; pass --bind explicitly") from exc
    if result.returncode != 0:
        raise RuntimeError("cannot determine Tailscale IPv4; pass --bind explicitly")
    for line in result.stdout.splitlines():
        try:
            address = ipaddress.ip_address(line.strip())
        except ValueError:
            continue
        if address.version == 4 and address in TAILSCALE_IPV4_NETWORK:
            return str(address)
    raise RuntimeError("no Tailscale IPv4 address found; pass --bind explicitly")


def validate_wav(
    body: bytes,
    *,
    min_duration_seconds: float = DEFAULT_MIN_DURATION_SECONDS,
    max_duration_seconds: float = DEFAULT_MAX_DURATION_SECONDS,
) -> float:
    """Validate canonical 16 kHz mono PCM16 WAV and return its duration."""
    if not body:
        raise BridgeError(400, "empty WAV body")
    try:
        with wave.open(io.BytesIO(body), "rb") as wav:
            channels = wav.getnchannels()
            sample_width = wav.getsampwidth()
            sample_rate = wav.getframerate()
            frame_count = wav.getnframes()
            compression = wav.getcomptype()
            if compression != "NONE":
                raise BridgeError(400, "WAV must contain uncompressed PCM")
            if channels != 1:
                raise BridgeError(400, "WAV must be mono")
            if sample_width != 2:
                raise BridgeError(400, "WAV must use 16-bit PCM samples")
            if sample_rate != 16000:
                raise BridgeError(400, "WAV must use a 16000 Hz sample rate")
            if frame_count <= 0:
                raise BridgeError(400, "WAV contains no audio frames")
            duration = frame_count / float(sample_rate)
            if duration < min_duration_seconds:
                raise BridgeError(400, "WAV duration is too short")
            if duration > max_duration_seconds:
                raise BridgeError(400, "WAV duration is too long")
            # Reject impossible or truncated lengths before readframes can try
            # to allocate memory based on an untrusted header.
            if frame_count * channels * sample_width > len(body):
                raise BridgeError(400, "WAV audio data is truncated")
            frames = wav.readframes(frame_count)
    except (wave.Error, EOFError, OSError, ValueError, struct.error) as exc:
        raise BridgeError(400, "invalid WAV data") from exc

    if len(frames) != frame_count * channels * sample_width:
        raise BridgeError(400, "WAV audio data is truncated")

    return duration


def _read_json_object(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise BridgeError(503, "dictation config is missing") from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise BridgeError(503, "dictation config is unreadable") from exc
    if not isinstance(value, dict):
        raise BridgeError(503, "dictation config must be a JSON object")
    return value


def _selected_settings(config: dict) -> dict:
    settings = {
        "language": config.get("language", SETTING_DEFAULTS["language"]),
        "style": config.get("style", SETTING_DEFAULTS["style"]),
        "polish": config.get("polish", SETTING_DEFAULTS["polish"]),
    }
    if not isinstance(settings["language"], str) or not settings["language"]:
        raise BridgeError(503, "dictation language setting is invalid")
    if not isinstance(settings["style"], str) or not settings["style"]:
        raise BridgeError(503, "dictation style setting is invalid")
    if not isinstance(settings["polish"], bool):
        raise BridgeError(503, "dictation polish setting is invalid")
    return settings


class ProfileStore:
    """Versioned document store for the three text documents and settings."""

    def __init__(self, dictation_config_dir: Path, state_path: Path):
        self.dictation_config_dir = Path(dictation_config_dir)
        self.config_path = self.dictation_config_dir / "config.json"
        self.state_path = Path(state_path)
        self._lock = threading.RLock()
        self._state = self._load_state()

    def _load_state(self) -> dict:
        try:
            raw = self.state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {"revision": 0, "fingerprint": None}
        except OSError as exc:
            raise RuntimeError(f"cannot read profile state: {exc}") from exc
        except UnicodeError as exc:
            raise RuntimeError("profile state is not valid UTF-8") from exc
        try:
            state = json.loads(raw)
            revision = state["revision"]
            fingerprint = state["fingerprint"]
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise RuntimeError("profile state is invalid") from exc
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            raise RuntimeError("profile state revision is invalid")
        if fingerprint is not None and not isinstance(fingerprint, str):
            raise RuntimeError("profile state fingerprint is invalid")
        return {"revision": revision, "fingerprint": fingerprint}

    def _save_state_locked(self) -> None:
        _atomic_write_text(
            self.state_path,
            json.dumps(self._state, indent=2, sort_keys=True) + "\n",
            mode=0o600,
        )

    def _document_path(self, key: str) -> Path:
        return self.dictation_config_dir / PROFILE_DOCUMENTS[key]

    def _read_documents_locked(self) -> dict:
        documents = {}
        for key in PROFILE_DOCUMENTS:
            path = self._document_path(key)
            try:
                text = path.read_text(encoding="utf-8")
            except FileNotFoundError as exc:
                raise BridgeError(503, f"profile document is missing: {key}") from exc
            except (OSError, UnicodeError) as exc:
                raise BridgeError(503, f"profile document is unreadable: {key}") from exc
            documents[key] = {"text": text, "sha256": _sha256_text(text)}
        return documents

    @staticmethod
    def _fingerprint(settings: dict, documents: dict) -> str:
        value = {
            "settings": settings,
            "documents": {key: documents[key]["sha256"] for key in PROFILE_DOCUMENTS},
        }
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _build_profile_locked(self) -> dict:
        config = _read_json_object(self.config_path)
        settings = _selected_settings(config)
        documents = self._read_documents_locked()
        fingerprint = self._fingerprint(settings, documents)

        if self._state["fingerprint"] is None:
            self._state = {"revision": 1, "fingerprint": fingerprint}
            self._save_state_locked()
        elif self._state["fingerprint"] != fingerprint:
            self._state = {
                "revision": self._state["revision"] + 1,
                "fingerprint": fingerprint,
            }
            self._save_state_locked()

        return {
            "schemaVersion": SCHEMA_VERSION,
            "revision": self._state["revision"],
            "settings": settings,
            "documents": documents,
        }

    def snapshot(self) -> dict:
        with self._lock:
            return self._build_profile_locked()

    @staticmethod
    def _validate_payload(payload: object) -> tuple[dict, dict]:
        if not isinstance(payload, dict):
            raise BridgeError(400, "profile body must be a JSON object")
        if set(payload) != {"schemaVersion", "revision", "settings", "documents"}:
            raise BridgeError(400, "profile body has the wrong shape")
        if payload["schemaVersion"] != SCHEMA_VERSION:
            raise BridgeError(400, "unsupported profile schema version")
        revision = payload["revision"]
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
            raise BridgeError(400, "profile revision must be a positive integer")

        settings = payload["settings"]
        if not isinstance(settings, dict) or set(settings) != PROFILE_SETTINGS:
            raise BridgeError(400, "profile settings have the wrong shape")
        if not isinstance(settings["language"], str) or not settings["language"]:
            raise BridgeError(400, "profile language must be a non-empty string")
        if not isinstance(settings["style"], str) or not settings["style"]:
            raise BridgeError(400, "profile style must be a non-empty string")
        if not isinstance(settings["polish"], bool):
            raise BridgeError(400, "profile polish must be a boolean")

        documents = payload["documents"]
        if not isinstance(documents, dict) or set(documents) != set(PROFILE_DOCUMENTS):
            raise BridgeError(400, "profile documents have the wrong shape")
        for key in PROFILE_DOCUMENTS:
            entry = documents[key]
            if not isinstance(entry, dict) or set(entry) != {"text", "sha256"}:
                raise BridgeError(400, f"profile document is malformed: {key}")
            if not isinstance(entry["text"], str) or not isinstance(entry["sha256"], str):
                raise BridgeError(400, f"profile document is malformed: {key}")
            if entry["sha256"] != _sha256_text(entry["text"]):
                raise BridgeError(400, f"profile document hash does not match: {key}")
        return settings, documents

    @staticmethod
    def _stage_text(path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            mode = 0o600
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, mode)
        except Exception:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass
            raise
        return tmp

    def update(self, if_match_revision: int, payload: object) -> dict:
        settings, documents = self._validate_payload(payload)
        with self._lock:
            current = self._build_profile_locked()
            if (
                if_match_revision != current["revision"]
                or payload["revision"] != current["revision"]
            ):
                raise ProfileConflict(current)

            config = _read_json_object(self.config_path)
            config.update(settings)
            config_text = json.dumps(config, indent=2, ensure_ascii=False) + "\n"

            originals = {}
            staged = []
            replaced = []
            old_state = dict(self._state)
            try:
                targets = [(self.config_path, config_text)]
                targets.extend(
                    (self._document_path(key), documents[key]["text"])
                    for key in PROFILE_DOCUMENTS
                )
                for path, text in targets:
                    originals[path] = (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
                    staged.append((path, self._stage_text(path, text)))

                for path, tmp in staged:
                    os.replace(tmp, path)
                    replaced.append(path)

                new_fingerprint = self._fingerprint(settings, documents)
                self._state = {
                    "revision": current["revision"] + 1,
                    "fingerprint": new_fingerprint,
                }
                self._save_state_locked()
            except Exception:
                self._state = old_state
                for path in reversed(replaced):
                    data, mode = originals[path]
                    try:
                        _atomic_write_bytes(path, data, mode=mode)
                    except Exception:
                        LOG.exception("failed to roll back profile document %s", path.name)
                raise
            finally:
                for _path, tmp in staged:
                    try:
                        tmp.unlink()
                    except FileNotFoundError:
                        pass

            return self._build_profile_locked()


def parse_if_match(value: str | None) -> int:
    if value is None:
        raise BridgeError(428, "If-Match is required")
    match = re.fullmatch(r'\s*"([0-9]+)"\s*', value)
    if not match:
        raise BridgeError(400, 'If-Match must be a quoted revision, for example "3"')
    return int(match.group(1))


def run_dictation_transcriber(
    dictation_bin: Path,
    wav_path: Path,
    timeout_seconds: float = DEFAULT_TRANSCRIBER_TIMEOUT_SECONDS,
) -> str:
    try:
        result = subprocess.run(
            [str(dictation_bin), "transcribe-file", str(wav_path)],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except FileNotFoundError as exc:
        raise BridgeError(503, "dictation backend is unavailable") from exc
    except subprocess.TimeoutExpired as exc:
        raise BridgeError(504, "dictation backend timed out") from exc
    except OSError as exc:
        raise BridgeError(503, "dictation backend could not be started") from exc
    if result.returncode != 0:
        LOG.error("dictation backend exited with status %s", result.returncode)
        raise BridgeError(502, "dictation backend failed")
    return result.stdout.strip()


def extract_multipart_file(content_type: str, body: bytes) -> bytes:
    """Return the bytes of the first non-empty ``file`` part of a multipart body.

    Other form fields (model, language, languages[], response_format, prompt,
    ...) are accepted and ignored.  Uses only the stdlib email parser.
    """
    if "boundary=" not in content_type.lower():
        raise BridgeError(400, "multipart boundary is missing")
    raw = b"Content-Type: " + content_type.encode("latin-1", "replace") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
    try:
        message = email.parser.BytesParser(policy=email.policy.default).parsebytes(raw)
        if not message.is_multipart():
            raise BridgeError(400, "multipart body is malformed")
        for part in message.iter_parts():
            if part.get_param("name", header="content-disposition") != "file":
                continue
            data = part.get_payload(decode=True)
            if data:
                return bytes(data)
            raise BridgeError(400, "file part is empty")
    except BridgeError:
        raise
    except Exception as exc:
        raise BridgeError(400, "multipart body is malformed") from exc
    raise BridgeError(400, "file part is missing")


class AndroidBridge:
    def __init__(
        self,
        *,
        token: str,
        profile_store: ProfileStore,
        transcriber,
        max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
        min_duration_seconds: float = DEFAULT_MIN_DURATION_SECONDS,
        max_duration_seconds: float = DEFAULT_MAX_DURATION_SECONDS,
    ):
        self.token = token
        self.profile_store = profile_store
        self.transcriber = transcriber
        self.max_upload_bytes = max_upload_bytes
        self.min_duration_seconds = min_duration_seconds
        self.max_duration_seconds = max_duration_seconds
        self._transcribe_lock = threading.Lock()

    def transcribe(self, wav_bytes: bytes) -> str:
        with tempfile.TemporaryDirectory(prefix="cornerstone-android-bridge-") as tmpdir:
            wav_path = Path(tmpdir) / "dictation.wav"
            fd = os.open(wav_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(wav_bytes)
                handle.flush()
                os.fsync(handle.fileno())
            return self.transcriber(wav_path)


class BridgeHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, bridge: AndroidBridge):
        self.bridge = bridge
        super().__init__(address, handler)


class BridgeHandler(http.server.BaseHTTPRequestHandler):
    server_version = "CornerstoneAndroidBridge/1"
    protocol_version = "HTTP/1.0"

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def log_message(self, fmt, *args):
        LOG.info("%s - %s", self.client_address[0], fmt % args)

    def _send_json(self, status: int, payload: dict, headers: dict | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)
        if status >= 400:
            self.close_connection = True

    def _authorized(self) -> bool:
        parts = self.headers.get("Authorization", "").split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return False
        return hmac.compare_digest(
            parts[1].encode("utf-8"), self.server.bridge.token.encode("utf-8")
        )

    def _send_error_json(self, status: int, message: str, openai: bool, headers=None) -> None:
        """Existing endpoints keep {"error": msg}; the OpenAI-compatible
        endpoint uses {"error": {"message": msg}}."""
        payload = {"error": {"message": message}} if openai else {"error": message}
        self._send_json(status, payload, headers)

    def _require_auth(self, openai: bool = False) -> bool:
        if self._authorized():
            return True
        self._send_error_json(401, "unauthorized", openai, {"WWW-Authenticate": "Bearer"})
        return False

    def _read_chunked_body(self, max_bytes: int) -> bytes:
        chunks = []
        total = 0
        while True:
            line = self.rfile.readline(MAX_CHUNK_LINE_BYTES + 1)
            if not line.endswith(b"\r\n") or len(line) > MAX_CHUNK_LINE_BYTES:
                raise BridgeError(400, "malformed chunked request body")
            size_text = line[:-2].split(b";", 1)[0].strip()
            if not re.fullmatch(rb"[0-9a-fA-F]{1,16}", size_text):
                raise BridgeError(400, "malformed chunked request body")
            size = int(size_text, 16)
            if size == 0:
                break
            total += size
            if total > max_bytes:
                raise BridgeError(413, "request body is too large")
            data = self.rfile.read(size)
            if len(data) != size:
                raise BridgeError(400, "request body is truncated")
            if self.rfile.read(2) != b"\r\n":
                raise BridgeError(400, "malformed chunked request body")
            chunks.append(data)
        # Trailer section: header lines until an empty line.
        for _ in range(100):
            line = self.rfile.readline(MAX_CHUNK_LINE_BYTES + 1)
            if line == b"\r\n":
                return b"".join(chunks)
            if not line.endswith(b"\r\n") or len(line) > MAX_CHUNK_LINE_BYTES:
                raise BridgeError(400, "malformed chunked request body")
        raise BridgeError(400, "malformed chunked request body")

    def _read_body(self, max_bytes: int) -> bytes:
        transfer_encoding = self.headers.get("Transfer-Encoding")
        if transfer_encoding:
            if transfer_encoding.strip().lower() != "chunked":
                raise BridgeError(400, "Transfer-Encoding is not supported")
            return self._read_chunked_body(max_bytes)
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            raise BridgeError(411, "Content-Length is required")
        try:
            length = int(length_header)
        except ValueError as exc:
            raise BridgeError(400, "Content-Length is invalid") from exc
        if length < 0:
            raise BridgeError(400, "Content-Length is invalid")
        if length > max_bytes:
            raise BridgeError(413, "request body is too large")
        body = self.rfile.read(length)
        if len(body) != length:
            raise BridgeError(400, "request body is truncated")
        return body

    def _dispatch(self, method: str) -> None:
        path = urllib.parse.urlsplit(self.path).path
        openai = path == OPENAI_TRANSCRIPTIONS_PATH
        if not self._require_auth(openai):
            return
        try:
            if method == "GET" and path == "/v1/health":
                self._send_json(200, {"ok": True, "service": "cornerstone-android-bridge"})
                return
            if method == "GET" and path == "/v1/profile":
                profile = self.server.bridge.profile_store.snapshot()
                self._send_json(
                    200,
                    profile,
                    {"ETag": f'"{profile["revision"]}"'},
                )
                return
            if method == "POST" and path == "/v1/transcribe":
                self._handle_transcribe()
                return
            if method == "POST" and path == "/v1/profile":
                self._handle_profile_update()
                return
            if method == "POST" and openai:
                self._handle_openai_transcription()
                return
            self._send_error_json(404, "not found", openai)
        except ProfileConflict as exc:
            self._send_json(
                409,
                exc.current_profile,
                {"ETag": f'"{exc.current_profile["revision"]}"'},
            )
        except BridgeError as exc:
            self._send_error_json(exc.status, exc.message, openai)
        except Exception:
            LOG.exception("unhandled bridge request failure")
            self._send_error_json(500, "internal bridge error", openai)

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def _handle_transcribe(self) -> None:
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type not in {"audio/wav", "audio/x-wav", "application/octet-stream"}:
            raise BridgeError(415, "Content-Type must be audio/wav")

        bridge = self.server.bridge
        if not bridge._transcribe_lock.acquire(blocking=False):
            raise BridgeError(409, "another transcription is already running")

        started = time.monotonic()
        try:
            body = self._read_body(bridge.max_upload_bytes)
            validate_wav(
                body,
                min_duration_seconds=bridge.min_duration_seconds,
                max_duration_seconds=bridge.max_duration_seconds,
            )
            request_id = str(uuid.uuid4())
            text = bridge.transcribe(body)
            duration_ms = int((time.monotonic() - started) * 1000)
            self._send_json(
                200,
                {"text": text, "request_id": request_id, "duration_ms": duration_ms},
            )
        finally:
            bridge._transcribe_lock.release()

    def _handle_openai_transcription(self) -> None:
        content_type = self.headers.get("Content-Type", "")
        if content_type.split(";", 1)[0].strip().lower() != "multipart/form-data":
            raise BridgeError(415, "Content-Type must be multipart/form-data")

        bridge = self.server.bridge
        if not bridge._transcribe_lock.acquire(blocking=False):
            raise BridgeError(409, "another transcription is already running")

        started = time.monotonic()
        try:
            body = self._read_body(bridge.max_upload_bytes)
            wav_bytes = extract_multipart_file(content_type, body)
            validate_wav(
                wav_bytes,
                min_duration_seconds=bridge.min_duration_seconds,
                max_duration_seconds=bridge.max_duration_seconds,
            )
            request_id = str(uuid.uuid4())
            text = bridge.transcribe(wav_bytes)
            duration_ms = int((time.monotonic() - started) * 1000)
            self._send_json(
                200,
                {"text": text, "request_id": request_id, "duration_ms": duration_ms},
            )
        finally:
            bridge._transcribe_lock.release()

    def _handle_profile_update(self) -> None:
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise BridgeError(415, "Content-Type must be application/json")
        revision = parse_if_match(self.headers.get("If-Match"))
        body = self._read_body(MAX_PROFILE_BODY_BYTES)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise BridgeError(400, "profile body must be valid UTF-8 JSON") from exc
        profile = self.server.bridge.profile_store.update(revision, payload)
        self._send_json(200, profile, {"ETag": f'"{profile["revision"]}"'})


def create_server(bridge: AndroidBridge, bind: str, port: int) -> BridgeHTTPServer:
    return BridgeHTTPServer((bind, port), BridgeHandler, bridge)


def parse_bind_endpoint(value: str, default_port: int) -> tuple[str, int]:
    """Parse ``IPV4`` or ``IPV4:PORT`` into (host, port); ValueError if invalid."""
    if not isinstance(value, str) or value.count(":") > 1:
        raise ValueError(f"invalid bind endpoint: {value!r}")
    host, sep, port_text = value.partition(":")
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError(f"invalid bind endpoint: {value!r}") from exc
    if address.version != 4:
        raise ValueError(f"bind endpoint must be IPv4: {value!r}")
    if not sep:
        return str(address), default_port
    if not (port_text.isascii() and port_text.isdigit()):
        raise ValueError(f"invalid bind port: {value!r}")
    port = int(port_text, 10)
    if not 1 <= port <= 65535:
        raise ValueError(f"bind port must be between 1 and 65535: {value!r}")
    return str(address), port


def create_servers(
    bridge: AndroidBridge,
    bind: str,
    port: int,
    also_bind: list[str | tuple[str, int]] | None = None,
) -> list[BridgeHTTPServer]:
    """Primary server first, then one per distinct extra (host, port), all
    sharing the same bridge (and so the same transcribe lock and profile store)."""
    endpoints = [(bind, port)]
    for extra in also_bind or []:
        endpoint = (extra, port) if isinstance(extra, str) else (extra[0], extra[1])
        if endpoint not in endpoints:
            endpoints.append(endpoint)
    servers = []
    try:
        for host, listen_port in endpoints:
            servers.append(create_server(bridge, host, listen_port))
    except Exception:
        for server in servers:
            server.server_close()
        raise
    return servers


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--bind",
        help="IPv4 address to bind; defaults to the Tailscale IPv4 address",
    )
    parser.add_argument(
        "--also-bind",
        action="append",
        default=[],
        metavar="IPV4[:PORT]",
        help="additional IPv4 address, optionally with its own port (repeatable), "
        "e.g. 127.0.0.1:8788 for a local dictation client; default port is --port",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
        / "cornerstone-android-bridge"
        / "config.json",
        help="private bridge token config path",
    )
    parser.add_argument(
        "--dictation-config-dir",
        type=Path,
        default=Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
        / "omarchy"
        / "dictation-cornerstone",
        help="directory containing config.json and the three profile documents",
    )
    parser.add_argument(
        "--dictation-bin",
        type=Path,
        default=Path(
            shutil.which("omarchy-dictation-cornerstone")
            or (Path.home() / ".local" / "bin" / "omarchy-dictation-cornerstone")
        ),
        help="existing Cornerstone dictation backend",
    )
    parser.add_argument(
        "--max-duration-seconds",
        type=float,
        default=DEFAULT_MAX_DURATION_SECONDS,
    )
    parser.add_argument(
        "--max-upload-bytes",
        type=int,
        default=DEFAULT_MAX_UPLOAD_BYTES,
    )
    parser.add_argument(
        "--transcriber-timeout-seconds",
        type=float,
        default=DEFAULT_TRANSCRIBER_TIMEOUT_SECONDS,
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        bind = args.bind or tailscale_ipv4()
        address = ipaddress.ip_address(bind)
        if address.version != 4:
            raise ValueError
    except (ValueError, RuntimeError) as exc:
        LOG.error("%s", exc)
        return 2
    if not 1 <= args.port <= 65535:
        LOG.error("port must be between 1 and 65535")
        return 2
    try:
        also_bind = [parse_bind_endpoint(extra, args.port) for extra in args.also_bind]
    except ValueError as exc:
        LOG.error("--also-bind: %s", exc)
        return 2
    if args.max_upload_bytes <= 0 or args.max_duration_seconds <= 0:
        LOG.error("upload limits must be positive")
        return 2
    if args.transcriber_timeout_seconds <= 0:
        LOG.error("transcriber timeout must be positive")
        return 2

    try:
        token = ensure_bearer_token(args.config)
        profile_store = ProfileStore(
            args.dictation_config_dir,
            args.config.parent / "profile-state.json",
        )

        def transcriber(wav_path: Path) -> str:
            return run_dictation_transcriber(
                args.dictation_bin,
                wav_path,
                timeout_seconds=args.transcriber_timeout_seconds,
            )

        bridge = AndroidBridge(
            token=token,
            profile_store=profile_store,
            transcriber=transcriber,
            max_upload_bytes=args.max_upload_bytes,
            max_duration_seconds=args.max_duration_seconds,
        )
        servers = create_servers(bridge, str(address), args.port, also_bind)
    except (OSError, RuntimeError) as exc:
        LOG.error("cannot start bridge: %s", exc)
        return 1

    def stop(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    primary, extras = servers[0], servers[1:]
    extra_threads = []
    for extra in extras:
        thread = threading.Thread(target=extra.serve_forever, daemon=True)
        thread.start()
        extra_threads.append(thread)
    for server in servers:
        LOG.info("listening on %s:%d", *server.server_address[:2])
    try:
        primary.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for extra in extras:
            extra.shutdown()
        for thread in extra_threads:
            thread.join(timeout=5)
        for server in servers:
            server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
