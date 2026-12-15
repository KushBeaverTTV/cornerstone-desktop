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


    # ---- OpenAI-compatible /v1/audio/transcriptions ----

    BOUNDARY = "----cornerstoneTestBoundary7MA4YWxk"

    def multipart(self, parts, boundary=None):
        boundary = boundary or self.BOUNDARY
        out = b""
        for name, filename, data in parts:
            disposition = f'form-data; name="{name}"'
            if filename:
                disposition += f'; filename="{filename}"'
            out += f"--{boundary}\r\nContent-Disposition: {disposition}\r\n".encode()
            if filename:
                out += b"Content-Type: audio/wav\r\n"
            out += b"\r\n" + (data if isinstance(data, bytes) else data.encode()) + b"\r\n"
        out += f"--{boundary}--\r\n".encode()
        return out

    def oa_headers(self, **extra):
        return self.auth_headers(
            **{"Content-Type": f"multipart/form-data; boundary={self.BOUNDARY}", **extra}
        )

    def oa_body(self, wav=None):
        return self.multipart(
            [
                ("model", None, "whisper-1"),
                ("language", None, "en"),
                ("languages[]", None, "en"),
                ("response_format", None, "json"),
                ("prompt", None, "hi"),
                ("file", "audio.wav", wav if wav is not None else make_wav()),
            ]
        )

    def raw_chunked_request(self, headers, chunks, raw_tail=b"0\r\n\r\n"):
        import socket

        head = "POST /v1/audio/transcriptions HTTP/1.1\r\nHost: x\r\n"
        for key, value in headers.items():
            head += f"{key}: {value}\r\n"
        head += "Transfer-Encoding: chunked\r\n\r\n"
        payload = head.encode()
        for chunk in chunks:
            payload += f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n"
        payload += raw_tail
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(payload)
            sock.shutdown(socket.SHUT_WR)
            data = b""
            while True:
                piece = sock.recv(65536)
                if not piece:
                    break
                data += piece
        header, _, body = data.partition(b"\r\n\r\n")
        status = int(header.split(b" ", 2)[1])
        return status, json.loads(body.decode()) if body else None

    def test_openai_transcription_happy_path(self):
        status, headers, payload = self.request(
            "POST", "/v1/audio/transcriptions", self.oa_body(), self.oa_headers()
        )
        self.assertEqual(status, 200)
        self.assertEqual(set(payload), {"text", "request_id", "duration_ms"})
        self.assertEqual(payload["text"], "hello from cornerstone")
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(len(self.fake.paths), 1)
        self.assertFalse(self.fake.paths[0].exists())

    def test_openai_transcription_chunked_upload(self):
        body = self.oa_body()
        pieces = [body[i : i + 1000] for i in range(0, len(body), 1000)]
        status, payload = self.raw_chunked_request(
            {
                "Authorization": f"Bearer {self.token}",
                "Content-Type": f"multipart/form-data; boundary={self.BOUNDARY}",
            },
            pieces,
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["text"], "hello from cornerstone")

    def test_chunked_malformed_and_oversized(self):
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": f"multipart/form-data; boundary={self.BOUNDARY}",
        }
        status, payload = self.raw_chunked_request(headers, [], raw_tail=b"zz\r\nabc")
        self.assertEqual(status, 400)
        self.assertIsInstance(payload["error"]["message"], str)
        # Truncated: promises 100 bytes, sends 3.
        status, _ = self.raw_chunked_request(headers, [], raw_tail=b"64\r\nabc")
        self.assertEqual(status, 400)
        # Missing CRLF after chunk data.
        status, _ = self.raw_chunked_request(headers, [], raw_tail=b"3\r\nabcXX0\r\n\r\n")
        self.assertEqual(status, 400)
        self.bridge.max_upload_bytes = 128
        status, payload = self.raw_chunked_request(headers, [self.oa_body()])
        self.assertEqual(status, 413)
        self.assertEqual(payload, {"error": {"message": "request body is too large"}})
        self.assertEqual(self.fake.paths, [])

    def test_other_transfer_encoding_still_rejected(self):
        status, _, payload = self.request(
            "POST",
            "/v1/transcribe",
            make_wav(),
            self.auth_headers(**{"Content-Type": "audio/wav", "Transfer-Encoding": "gzip"}),
        )
        self.assertEqual(status, 400)
        self.assertEqual(payload, {"error": "Transfer-Encoding is not supported"})

    def test_openai_auth_error_uses_openai_shape(self):
        status, _, payload = self.request(
            "POST",
            "/v1/audio/transcriptions",
            self.oa_body(),
            {
                "Authorization": "Bearer wrong",
                "Content-Type": f"multipart/form-data; boundary={self.BOUNDARY}",
            },
        )
        self.assertEqual(status, 401)
        self.assertEqual(payload, {"error": {"message": "unauthorized"}})
        # Existing endpoints keep the flat shape.
        status, _, payload = self.request("GET", "/v1/health")
        self.assertEqual(payload, {"error": "unauthorized"})

    def test_openai_wrong_content_type_is_415(self):
        status, _, payload = self.request(
            "POST",
            "/v1/audio/transcriptions",
            make_wav(),
            self.auth_headers(**{"Content-Type": "audio/wav"}),
        )
        self.assertEqual(status, 415)
        self.assertIn("message", payload["error"])

    def test_openai_missing_or_empty_file_part_is_400(self):
        body = self.multipart([("model", None, "whisper-1")])
        status, _, payload = self.request(
            "POST", "/v1/audio/transcriptions", body, self.oa_headers()
        )
        self.assertEqual(status, 400)
        self.assertEqual(payload, {"error": {"message": "file part is missing"}})
        body = self.multipart([("file", "a.wav", b"")])
        status, _, payload = self.request(
            "POST", "/v1/audio/transcriptions", body, self.oa_headers()
        )
        self.assertEqual(status, 400)
        self.assertEqual(payload, {"error": {"message": "file part is empty"}})
        self.assertEqual(self.fake.paths, [])

    def test_openai_bad_wav_is_400(self):
        status, _, payload = self.request(
            "POST",
            "/v1/audio/transcriptions",
            self.oa_body(wav=b"not a wav"),
            self.oa_headers(),
        )
        self.assertEqual(status, 400)
        self.assertIn("message", payload["error"])
        self.assertEqual(self.fake.paths, [])

    def test_openai_oversized_content_length_is_413(self):
        self.bridge.max_upload_bytes = 128
        status, _, payload = self.request(
            "POST", "/v1/audio/transcriptions", self.oa_body(), self.oa_headers()
        )
        self.assertEqual(status, 413)
        self.assertEqual(payload, {"error": {"message": "request body is too large"}})
        self.assertEqual(self.fake.paths, [])

    def test_openai_single_flight_409(self):
        blocker = BlockingTranscriber()
        self.bridge.transcriber = blocker
        result = {}

        def first():
            result["r"] = self.request(
                "POST", "/v1/audio/transcriptions", self.oa_body(), self.oa_headers()
            )

        worker = threading.Thread(target=first)
        worker.start()
        self.assertTrue(blocker.started.wait(2))
        try:
            status, _, payload = self.request(
                "POST", "/v1/audio/transcriptions", self.oa_body(), self.oa_headers()
            )
            self.assertEqual(status, 409)
            self.assertEqual(
                payload, {"error": {"message": "another transcription is already running"}}
            )
        finally:
            blocker.release.set()
            worker.join(timeout=5)
        self.assertEqual(result["r"][0], 200)

    def test_existing_endpoint_errors_keep_flat_shape(self):
        status, _, payload = self.request("GET", "/v1/nope", headers=self.auth_headers())
        self.assertEqual(status, 404)
        self.assertEqual(payload, {"error": "not found"})

    def test_also_bind_shares_one_bridge(self):
        servers = android_bridge.create_servers(
            self.bridge, "127.0.0.1", 0, ["127.0.0.1", "127.0.0.2"]
        )
        threads = []
        try:
            # Same address listed twice is deduplicated; 0 means distinct ports here.
            self.assertEqual(len(servers), 2)
            self.assertTrue(all(server.bridge is self.bridge for server in servers))
            for server in servers:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                threads.append(thread)
            blocker = BlockingTranscriber()
            self.bridge.transcriber = blocker
            result = {}

            def first():
                result["r"] = self.request(
                    "POST", "/v1/audio/transcriptions", self.oa_body(), self.oa_headers()
                )

            worker = threading.Thread(target=first)
            worker.start()
            self.assertTrue(blocker.started.wait(2))
            # A request through the other server sees the same single-flight lock.
            connection = http.client.HTTPConnection(
                "127.0.0.2", servers[1].server_address[1], timeout=5
            )
            connection.request(
                "POST", "/v1/audio/transcriptions", self.oa_body(), self.oa_headers()
            )
            response = connection.getresponse()
            response.read()
            connection.close()
            self.assertEqual(response.status, 409)
            blocker.release.set()
            worker.join(timeout=5)
        finally:
            for server in servers:
                server.shutdown()
                server.server_close()
            for thread in threads:
                thread.join(timeout=5)

    def test_also_bind_cli_option_is_repeatable(self):
        args = android_bridge.build_parser().parse_args(
            ["--also-bind", "127.0.0.1", "--also-bind", "127.0.0.2"]
        )
        self.assertEqual(args.also_bind, ["127.0.0.1", "127.0.0.2"])


    # ---- --also-bind IPV4[:PORT] ----

    def test_parse_bind_endpoint_valid(self):
        parse = android_bridge.parse_bind_endpoint
        self.assertEqual(parse("127.0.0.1", 8787), ("127.0.0.1", 8787))
        self.assertEqual(parse("127.0.0.1:8788", 8787), ("127.0.0.1", 8788))
        self.assertEqual(parse("10.0.0.5:1", 8787), ("10.0.0.5", 1))
        self.assertEqual(parse("10.0.0.5:65535", 8787), ("10.0.0.5", 65535))

    def test_parse_bind_endpoint_invalid(self):
        parse = android_bridge.parse_bind_endpoint
        for bad in [
            "::1",
            "[::1]:8788",
            "fe80::1",
            "127.0.0.1:8788:9",
            "127.0.0.1:",
            "127.0.0.1:abc",
            "127.0.0.1:+8788",
            "127.0.0.1:-1",
            "127.0.0.1: 8788",
            "127.0.0.1:8788 ",
            "127.0.0.1:0",
            "127.0.0.1:65536",
            "127.0.0.1:\u0668\u0668",
            "localhost:8788",
            "",
        ]:
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    parse(bad, 8787)

    def test_create_servers_distinct_ports_share_bridge_and_dedupe(self):
        servers = android_bridge.create_servers(
            self.bridge,
            "127.0.0.1",
            0,
            [("127.0.0.2", 0), "127.0.0.2", ("127.0.0.2", 0), "127.0.0.1"],
        )
        try:
            # primary + one distinct extra; bare strings normalise to (host, port)
            self.assertEqual(len(servers), 2)
            self.assertTrue(all(server.bridge is self.bridge for server in servers))
        finally:
            for server in servers:
                server.server_close()

    def test_create_servers_binds_explicit_extra_port(self):
        import socket

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            free_port = probe.getsockname()[1]
        servers = android_bridge.create_servers(
            self.bridge, "127.0.0.1", 0, [("127.0.0.1", free_port)]
        )
        try:
            self.assertEqual(len(servers), 2)
            self.assertEqual(servers[1].server_address, ("127.0.0.1", free_port))
        finally:
            for server in servers:
                server.server_close()

    def test_create_servers_closes_opened_servers_on_failure(self):
        closed = []
        real_create = android_bridge.create_server

        def fake_create(bridge, host, port):
            if host == "127.0.0.9":
                raise OSError(98, "Address already in use")
            server = real_create(bridge, host, port)
            original = server.server_close
            server.server_close = lambda: (closed.append(server), original())[1]
            return server

        with mock.patch("android_bridge.create_server", side_effect=fake_create):
            with self.assertRaises(OSError):
                android_bridge.create_servers(
                    self.bridge, "127.0.0.1", 0, [("127.0.0.2", 0), ("127.0.0.9", 1)]
                )
        self.assertEqual(len(closed), 2)

    def test_main_rejects_invalid_also_bind_port(self):
        for bad in ["127.0.0.1:0", "127.0.0.1:70000", "127.0.0.1:x", "::1"]:
            with self.subTest(value=bad):
                code = android_bridge.main(
                    [
                        "--bind",
                        "127.0.0.1",
                        "--config",
                        str(self.config_path),
                        "--also-bind",
                        bad,
                    ]
                )
                self.assertEqual(code, 2)
        code = android_bridge.main(
            ["--bind", "127.0.0.1", "--port", "0", "--config", str(self.config_path)]
        )
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
