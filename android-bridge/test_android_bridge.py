#!/usr/bin/env python3
"""Unit tests for the Cornerstone Android bridge using only temp files."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
from pathlib import Path
import stat
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid
import wave

import android_bridge


def make_wav(
    *,
    frames: int = 8000,
    sample_rate: int = 16000,
    channels: int = 1,
    sample_width: int = 2,
) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(sample_width)
        wav.setframerate(sample_rate)
        wav.writeframes(b"\x00" * (frames * channels * sample_width))
    return buffer.getvalue()


class FakeTranscriber:
    def __init__(self, text: str = "hello from cornerstone"):
        self.text = text
        self.paths = []
        self.modes = []

    def __call__(self, path: Path) -> str:
        self.paths.append(path)
        self.modes.append(stat.S_IMODE(path.stat().st_mode))
        return self.text


class BlockingTranscriber:
    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.paths = []

    def __call__(self, path: Path) -> str:
        self.paths.append(path)
        self.started.set()
        if not self.release.wait(5):
            raise RuntimeError("test transcriber was not released")
        return "finished"


class BridgeHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bridge_config_dir = self.root / "bridge-config"
        self.dictation_config_dir = self.root / "dictation-config"
        self.dictation_config_dir.mkdir(parents=True)
        self.config_path = self.bridge_config_dir / "config.json"
        self.state_path = self.bridge_config_dir / "profile-state.json"

        self.initial_documents = {
            "vocabulary": "Omarchy, Hyprland\n",
            "replacements": "Clod Code => Claude Code\n",
            "polishSystem": "Clean up dictation without changing meaning.\n",
        }
        self.write_profile_files(self.initial_documents, style="natural")
        self.token = android_bridge.ensure_bearer_token(self.config_path)
        self.fake = FakeTranscriber()
        self.store = android_bridge.ProfileStore(self.dictation_config_dir, self.state_path)
        self.bridge = android_bridge.AndroidBridge(
            token=self.token,
            profile_store=self.store,
            transcriber=self.fake,
            max_upload_bytes=1024 * 1024,
            min_duration_seconds=0.01,
            max_duration_seconds=1.0,
        )
        self.server = android_bridge.create_server(self.bridge, "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def write_profile_files(self, documents, *, style="natural", polish=True):
        (self.dictation_config_dir / "vocabulary.txt").write_text(
            documents["vocabulary"], encoding="utf-8"
        )
        (self.dictation_config_dir / "replacements.txt").write_text(
            documents["replacements"], encoding="utf-8"
        )
        (self.dictation_config_dir / "polish-system.txt").write_text(
            documents["polishSystem"], encoding="utf-8"
        )
        (self.dictation_config_dir / "config.json").write_text(
            json.dumps(
                {
                    "language": "en",
                    "style": style,
                    "polish": polish,
                    "stt_engine": "qwen",
                    "untouched_setting": "keep-me",
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            raw = response.read()
            response_headers = {key.lower(): value for key, value in response.getheaders()}
            if response_headers.get("content-type", "").startswith("application/json"):
                payload = json.loads(raw.decode("utf-8")) if raw else None
            else:
                payload = raw
            return response.status, response_headers, payload
        finally:
            connection.close()

    def auth_headers(self, **extra):
        headers = {"Authorization": f"Bearer {self.token}"}
        headers.update(extra)
        return headers

    def test_token_file_is_private_and_stable(self):
        self.assertEqual(stat.S_IMODE(self.config_path.stat().st_mode), 0o600)
        self.assertGreaterEqual(len(self.token), 32)
        self.assertEqual(android_bridge.ensure_bearer_token(self.config_path), self.token)

    def test_tailscale_default_selects_cgnat_ipv4(self):
        completed = SimpleNamespace(returncode=0, stdout="100.101.102.103\n")
        with mock.patch("android_bridge.subprocess.run", return_value=completed):
            self.assertEqual(android_bridge.tailscale_ipv4(), "100.101.102.103")

    def test_auth_is_required_for_health_profile_and_transcribe(self):
        wav = make_wav()
        cases = [
            ("GET", "/v1/health", None, {}),
            ("GET", "/v1/profile", None, {"Authorization": "Bearer wrong"}),
            (
                "POST",
                "/v1/transcribe",
                wav,
                {"Authorization": "Bearer wrong", "Content-Type": "audio/wav"},
            ),
        ]
        for method, path, body, headers in cases:
            with self.subTest(path=path):
                status, _, payload = self.request(method, path, body, headers)
                self.assertEqual(status, 401)
                self.assertEqual(payload, {"error": "unauthorized"})

        status, _, payload = self.request("GET", "/v1/health", headers=self.auth_headers())
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])

    def test_transcribe_returns_contract_and_deletes_private_audio(self):
        status, headers, payload = self.request(
            "POST",
            "/v1/transcribe",
            make_wav(frames=8000),
            self.auth_headers(**{"Content-Type": "audio/wav"}),
        )
        self.assertEqual(status, 200)
        self.assertEqual(set(payload), {"text", "request_id", "duration_ms"})
        self.assertEqual(payload["text"], "hello from cornerstone")
        self.assertEqual(uuid.UUID(payload["request_id"]).version, 4)
        self.assertIsInstance(payload["duration_ms"], int)
        self.assertGreaterEqual(payload["duration_ms"], 0)
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(len(self.fake.paths), 1)
        self.assertEqual(self.fake.modes, [0o600])
        self.assertFalse(self.fake.paths[0].exists())

    def test_wav_validation_rejects_bad_format_and_duration(self):
        cases = {
            "garbage": b"not a wav",
            "stereo": make_wav(channels=2),
            "eight_bit": make_wav(sample_width=1),
            "wrong_rate": make_wav(sample_rate=8000),
            "too_short": make_wav(frames=10),
            "too_long": make_wav(frames=16001),
        }
        for name, body in cases.items():
            with self.subTest(name=name):
                status, _, payload = self.request(
                    "POST",
                    "/v1/transcribe",
                    body,
                    self.auth_headers(**{"Content-Type": "audio/wav"}),
                )
                self.assertEqual(status, 400)
                self.assertIn("error", payload)
        self.assertEqual(self.fake.paths, [])

    def test_oversized_upload_is_rejected_before_transcriber(self):
        self.bridge.max_upload_bytes = 128
        status, _, payload = self.request(
            "POST",
            "/v1/transcribe",
            make_wav(frames=8000),
            self.auth_headers(**{"Content-Type": "audio/wav"}),
        )
        self.assertEqual(status, 413)
        self.assertEqual(payload, {"error": "request body is too large"})
        self.assertEqual(self.fake.paths, [])

    def test_single_flight_rejects_second_transcription(self):
        blocker = BlockingTranscriber()
        self.bridge.transcriber = blocker
        result = {}

        def first_request():
            result["response"] = self.request(
                "POST",
                "/v1/transcribe",
                make_wav(frames=8000),
                self.auth_headers(**{"Content-Type": "audio/wav"}),
            )

        worker = threading.Thread(target=first_request)
        worker.start()
        self.assertTrue(blocker.started.wait(2))
        try:
            status, _, payload = self.request(
                "POST",
                "/v1/transcribe",
                make_wav(frames=8000),
                self.auth_headers(**{"Content-Type": "audio/wav"}),
            )
            self.assertEqual(status, 409)
            self.assertEqual(payload, {"error": "another transcription is already running"})
        finally:
            blocker.release.set()
            worker.join(timeout=5)
        self.assertEqual(result["response"][0], 200)
        self.assertFalse(blocker.paths[0].exists())

    def test_profile_get_has_exact_shape_hashes_and_etag(self):
        status, headers, profile = self.request(
            "GET", "/v1/profile", headers=self.auth_headers()
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            set(profile), {"schemaVersion", "revision", "settings", "documents"}
        )
        self.assertEqual(profile["schemaVersion"], 1)
        self.assertIsInstance(profile["revision"], int)
        self.assertEqual(
            profile["settings"], {"language": "en", "style": "natural", "polish": True}
        )
        self.assertEqual(set(profile["documents"]), {"vocabulary", "replacements", "polishSystem"})
        for key, entry in profile["documents"].items():
            self.assertEqual(set(entry), {"text", "sha256"})
            self.assertEqual(entry["text"], self.initial_documents[key])
            self.assertEqual(
                entry["sha256"], hashlib.sha256(entry["text"].encode("utf-8")).hexdigest()
            )
        self.assertEqual(headers["etag"], f'"{profile["revision"]}"')

    def test_profile_update_requires_quoted_if_match(self):
        profile = self.store.snapshot()
        status, _, payload = self.request(
            "POST",
            "/v1/profile",
            json.dumps(profile),
            self.auth_headers(**{"Content-Type": "application/json"}),
        )
        self.assertEqual(status, 428)
        self.assertEqual(payload, {"error": "If-Match is required"})

        status, _, payload = self.request(
            "POST",
            "/v1/profile",
            json.dumps(profile),
            self.auth_headers(
                **{"Content-Type": "application/json", "If-Match": str(profile["revision"])}
            ),
        )
        self.assertEqual(status, 400)
        self.assertIn("quoted revision", payload["error"])

    def test_profile_conflict_returns_current_profile_and_changes_nothing(self):
        profile = self.store.snapshot()
        changed = json.loads(json.dumps(profile))
        changed["documents"]["vocabulary"]["text"] = "New Term\n"
        changed["documents"]["vocabulary"]["sha256"] = hashlib.sha256(
            b"New Term\n"
        ).hexdigest()
        before = (self.dictation_config_dir / "vocabulary.txt").read_text(encoding="utf-8")

        status, headers, payload = self.request(
            "POST",
            "/v1/profile",
            json.dumps(changed),
            self.auth_headers(
                **{
                    "Content-Type": "application/json",
                    "If-Match": f'"{profile["revision"] + 1}"',
                }
            ),
        )
        self.assertEqual(status, 409)
        self.assertEqual(payload, self.store.snapshot())
        self.assertEqual(headers["etag"], f'"{payload["revision"]}"')
        self.assertEqual(
            (self.dictation_config_dir / "vocabulary.txt").read_text(encoding="utf-8"),
            before,
        )

    def test_profile_update_is_atomic_versioned_and_preserves_other_config(self):
        profile = self.store.snapshot()
        updated = json.loads(json.dumps(profile))
        updated["settings"]["style"] = "code"
        updated["settings"]["polish"] = False
        updated["documents"]["vocabulary"]["text"] = "Cornerstone, Android\n"
        updated["documents"]["vocabulary"]["sha256"] = hashlib.sha256(
            b"Cornerstone, Android\n"
        ).hexdigest()

        status, headers, payload = self.request(
            "POST",
            "/v1/profile",
            json.dumps(updated),
            self.auth_headers(
                **{
                    "Content-Type": "application/json",
                    "If-Match": f'"{profile["revision"]}"',
                }
            ),
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["revision"], profile["revision"] + 1)
        self.assertEqual(headers["etag"], f'"{payload["revision"]}"')
        self.assertEqual(payload["settings"]["style"], "code")
        self.assertFalse(payload["settings"]["polish"])
        self.assertEqual(
            (self.dictation_config_dir / "vocabulary.txt").read_text(encoding="utf-8"),
            "Cornerstone, Android\n",
        )
        config = json.loads((self.dictation_config_dir / "config.json").read_text())
        self.assertEqual(config["style"], "code")
        self.assertFalse(config["polish"])
        self.assertEqual(config["stt_engine"], "qwen")
        self.assertEqual(config["untouched_setting"], "keep-me")

    def test_profile_rejects_partial_documents_and_bad_hashes(self):
        profile = self.store.snapshot()
        partial = json.loads(json.dumps(profile))
        del partial["documents"]["replacements"]
        status, _, _ = self.request(
            "POST",
            "/v1/profile",
            json.dumps(partial),
            self.auth_headers(
                **{
                    "Content-Type": "application/json",
                    "If-Match": f'"{profile["revision"]}"',
                }
            ),
        )
        self.assertEqual(status, 400)

        bad_hash = json.loads(json.dumps(profile))
        bad_hash["documents"]["vocabulary"]["sha256"] = "0" * 64
        status, _, payload = self.request(
            "POST",
            "/v1/profile",
            json.dumps(bad_hash),
            self.auth_headers(
                **{
                    "Content-Type": "application/json",
                    "If-Match": f'"{profile["revision"]}"',
                }
            ),
        )
        self.assertEqual(status, 400)
        self.assertIn("hash does not match", payload["error"])

    def test_external_pc_edit_advances_revision(self):
        first = self.store.snapshot()
        (self.dictation_config_dir / "replacements.txt").write_text(
            "Omarchi => Omarchy\n", encoding="utf-8"
        )
        second = self.store.snapshot()
        self.assertEqual(second["revision"], first["revision"] + 1)
        self.assertNotEqual(
            first["documents"]["replacements"]["sha256"],
            second["documents"]["replacements"]["sha256"],
        )


if __name__ == "__main__":
    unittest.main()
