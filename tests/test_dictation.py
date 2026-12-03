"""Dictation engine (against a stand-in Mistral API) and dashboard service tests."""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENGINE = os.path.join(HERE, "bin", "omarchy-dictation-cornerstone")
DASH_PATH = os.path.join(HERE, "bin", "cornerstone-dictation-dashboard")


class FakeMistral(BaseHTTPRequestHandler):
    heard = "um so this is a test of cornerstone dictation and my sign off"
    seen = []

    def log_message(self, *a):
        pass

    def _send(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer test-key-123456":
            return self._send({"message": "Unauthorized"}, 401)
        self._send({"data": [{"id": "voxtral-mini-transcribe-3"}, {"id": "mistral-small-latest"}]})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path.endswith("/audio/transcriptions"):
            return self._send({"text": self.heard})
        req = json.loads(body)
        type(self).seen.append(req)
        user = req["messages"][1]["content"]
        raw = user.split("<transcript>\n")[1].split("\n</transcript>")[0]
        self._send({"choices": [{"message": {"content": raw[0].upper() + raw[1:] + "."}}]})


def write_wav(path, seconds=1.0):
    n = int(16000 * seconds)
    samples = struct.pack("<%dh" % n, *[(8000 if (i // 40) % 2 else -8000) for i in range(n)])
    with open(path, "wb") as f:
        f.write(b"RIFF" + struct.pack("<I", 36 + len(samples)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16) + b"data" + struct.pack("<I", len(samples)) + samples)


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api = ThreadingHTTPServer(("127.0.0.1", 0), FakeMistral)
        threading.Thread(target=cls.api.serve_forever, daemon=True).start()
        cls.api_url = "http://127.0.0.1:%d/v1" % cls.api.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.api.shutdown()
        cls.api.server_close()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.conf = os.path.join(self.tmp, "config", "omarchy", "dictation-cornerstone")
        self.state = os.path.join(self.tmp, "state", "omarchy-dictation-cornerstone")
        shutil.copytree(os.path.join(HERE, "dictation", "defaults"), self.conf)
        os.makedirs(self.state)
        with open(os.path.join(self.conf, "api_key"), "w") as f:
            f.write("test-key-123456\n")
        self.env = dict(os.environ, XDG_CONFIG_HOME=os.path.join(self.tmp, "config"), XDG_STATE_HOME=os.path.join(self.tmp, "state"),
                        CORNERSTONE_MISTRAL_API=self.api_url)
        self.env.pop("MISTRAL_API_KEY", None)
        FakeMistral.seen.clear()


@unittest.skipUnless(all(shutil.which(c) for c in ("jq", "perl", "curl", "flock")), "needs jq, perl, curl, flock")
class EngineTests(Base):
    def setUp(self):
        super().setUp()
        # Stand-ins for the desktop tools: paste lands in a file instead of a window.
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        self.pasted = os.path.join(self.tmp, "pasted")
        for name, body in {
            "wl-copy": 'cat > "%s"' % self.pasted,
            "wl-paste": "exit 1",
            "hyprctl": 'if [ "$1" = activewindow ]; then echo \'{"class":"discord","tags":[]}\'; fi; exit 0',
            "notify-send": "exit 0", "pw-play": "exit 0",
        }.items():
            p = os.path.join(self.bin, name)
            with open(p, "w") as f:
                f.write("#!/bin/sh\n" + body + "\n")
            os.chmod(p, 0o755)
        self.env["PATH"] = self.bin + os.pathsep + self.env["PATH"]
        with open(os.path.join(self.conf, "snippets.txt"), "a") as f:
            f.write("my sign off => Thanks,\\nWilliam\n")

    def run_engine(self, *args, **env):
        return subprocess.run([ENGINE, *args], env=dict(self.env, **env), capture_output=True, text=True, timeout=60)

    def dictate(self, **env):
        write_wav(os.path.join(self.state, "last.wav"))
        self.assertEqual(self.run_engine("retry", **env).returncode, 0)
        hist = os.path.join(self.state, "history.jsonl")
        for _ in range(100):
            if os.path.exists(self.pasted) and os.path.exists(hist):
                break
            time.sleep(0.1)
        with open(hist) as f:
            return [json.loads(line) for line in f]

    def test_dictation_is_cleaned_expanded_pasted_and_logged(self):
        rows = self.dictate(DICT_APP="discord", DICT_STYLE="chat")
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["text"], "So this is a test of cornerstone dictation and Thanks,\nWilliam.")
        self.assertNotIn("um", r["raw"].split())
        self.assertEqual((r["app"], r["style"], r["engine"]), ("discord", "chat", "mistral"))
        self.assertEqual(r["words"], 11)
        self.assertEqual(r["audio_s"], 1.0)
        with open(self.pasted) as f:
            self.assertEqual(f.read(), r["text"])
        self.assertTrue(FakeMistral.seen[0]["messages"][1]["content"].startswith("Style: chat."))

    def test_history_off_logs_nothing(self):
        cfg = os.path.join(self.conf, "config.json")
        with open(cfg) as f:
            data = json.load(f)
        data["history"] = False
        with open(cfg, "w") as f:
            json.dump(data, f)
        write_wav(os.path.join(self.state, "last.wav"))
        self.run_engine("retry")
        for _ in range(100):
            if os.path.exists(self.pasted):
                break
            time.sleep(0.1)
        time.sleep(0.3)
        self.assertTrue(os.path.exists(self.pasted))
        self.assertFalse(os.path.exists(os.path.join(self.state, "history.jsonl")))

    def test_style_follows_the_focused_app(self):
        script = 'source <(sed "/^case \\"\\${1:-}\\" in/,\\$d" "%s"); style_for "$1"' % ENGINE
        def style_for(cls):
            return subprocess.run(["bash", "-c", script, "x", cls], env=self.env, capture_output=True, text=True).stdout.strip()
        self.assertEqual(style_for("discord"), "chat")
        self.assertEqual(style_for("com.mitchellh.ghostty"), "code")
        self.assertEqual(style_for("org.gnome.Nautilus"), "natural")
        self.assertEqual(style_for(""), "natural")

    def test_style_command_accepts_only_known_styles(self):
        self.assertEqual(self.run_engine("style", "email").returncode, 0)
        with open(os.path.join(self.conf, "config.json")) as f:
            self.assertEqual(json.load(f)["style"], "email")
        self.assertNotEqual(self.run_engine("style", "nope").returncode, 0)


class DashboardTests(Base):
    def setUp(self):
        super().setUp()
        os.environ.update(XDG_CONFIG_HOME=self.env["XDG_CONFIG_HOME"], XDG_STATE_HOME=self.env["XDG_STATE_HOME"], CORNERSTONE_MISTRAL_API=self.api_url)
        loader = importlib.machinery.SourceFileLoader("dash", DASH_PATH)
        spec = importlib.util.spec_from_loader("dash", loader)
        self.dash = importlib.util.module_from_spec(spec)
        loader.exec_module(self.dash)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), self.dash.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]

    def call(self, path, body=None, headers=None):
        h = {"X-Cornerstone": "1", "Content-Type": "application/json"} if body is not None else {}
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(), headers=h)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_stats(self):
        day = 86400
        now = time.mktime((2026, 12, 2, 12, 0, 0, 0, 0, -1))
        recs = [{"ts": now, "text": "a", "words": 150, "audio_s": 60, "app": "discord", "style": "chat"},
                {"ts": now - day, "text": "b", "words": 50, "audio_s": 30, "app": "kitty", "style": "code"},
                {"ts": now - 3 * day, "text": "c", "words": 100, "audio_s": 30, "app": "discord"}]
        s = self.dash.stats(recs, now=now)
        self.assertEqual((s["total_words"], s["today_words"], s["week_words"], s["streak_days"]), (300, 150, 300, 2))
        self.assertEqual(s["wpm"], 150)
        self.assertEqual(s["minutes_saved"], 6)  # 300 words / 40 wpm = 7.5 min, minus 2 min spoken
        self.assertEqual(s["apps"][0], {"app": "discord", "words": 250})
        self.assertEqual((len(s["days"]), s["days"][-1]["words"]), (30, 150))

    def test_state_never_returns_the_key(self):
        code, state = self.call("/api/state")
        self.assertEqual(code, 200)
        self.assertEqual(state["key"], {"set": True, "hint": "3456"})
        self.assertNotIn("test-key-123456", json.dumps(state))

    def test_other_sites_are_refused(self):
        self.assertEqual(self.call("/api/state", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.call("/api/config", {"polish": False}, headers={"Origin": "https://evil.example"})[0], 403)
        req = urllib.request.Request(self.base + "/api/config", data=b'{"polish": false}', headers={"Content-Type": "text/plain"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(cm.exception.code, 403)
        self.assertTrue(self.dash.load_config()["polish"])

    def test_other_accounts_are_refused(self):
        self.assertEqual(self.call("/api/state")[0], 200)
        real = self.dash.peer_uid
        self.dash.peer_uid = lambda *a: os.getuid() + 1
        self.addCleanup(setattr, self.dash, "peer_uid", real)
        self.assertEqual(self.call("/api/state")[0], 403)
        self.assertEqual(self.call("/api/history/delete", {"all": True})[0], 403)

    @unittest.skipUnless(os.path.exists("/proc/net/tcp"), "needs /proc/net/tcp")
    def test_peer_uid_reads_the_connecting_account(self):
        import socket
        with socket.create_connection(self.srv.server_address) as c:
            self.assertEqual(self.dash.peer_uid(c.getsockname()[1], self.srv.server_address[1]), os.getuid())

    def test_unicode_line_separator_keeps_the_record(self):
        with open(os.path.join(self.state, "history.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": 1, "text": "one\u2028two"}, ensure_ascii=False) + "\n" + json.dumps({"ts": 2, "text": "b"}) + "\n")
        self.assertEqual(self.call("/api/history")[1]["total"], 2)
        self.call("/api/history/delete", {"ts": 2, "text": "b"})
        self.assertEqual([r["text"] for r in self.call("/api/history")[1]["items"]], ["one\u2028two"])

    def test_config_changes_are_checked(self):
        self.assertEqual(self.call("/api/config", {"polish": False, "stt_engine": "mistral"})[0], 200)
        self.assertFalse(self.dash.load_config()["polish"])
        self.assertEqual(self.call("/api/config", {"stt_engine": "nope"})[0], 400)
        self.assertEqual(self.call("/api/config", {"stt_gpu_url": "http://x"})[0], 400)
        self.assertEqual(self.call("/api/config", {"style": "missing"})[0], 400)
        self.assertEqual(self.call("/api/config", {"app_styles": [{"match": "(", "style": "chat"}]})[0], 400)
        self.assertEqual(self.dash.load_config()["style"], "natural")

    def test_key_save_test_and_remove(self):
        self.assertEqual(self.call("/api/key/test", {})[1]["ok"], True)
        self.assertEqual(self.call("/api/key", {"key": "wrong-key-000000"})[0], 200)
        self.assertEqual(self.call("/api/key/test", {})[1], {"ok": False, "message": "Mistral rejected the key."})
        self.assertEqual(self.call("/api/key", {"key": ""})[0], 200)
        self.assertFalse(self.call("/api/state")[1]["key"]["set"])

    def test_files_and_history(self):
        self.assertEqual(self.call("/api/files", {"name": "snippets", "text": "my email => a@b.c"})[0], 200)
        self.assertEqual(self.call("/api/files")[1]["snippets"], "my email => a@b.c\n")
        self.assertEqual(self.call("/api/files", {"name": "../x", "text": "y"})[0], 400)
        rows = [{"ts": 100 + i, "text": "take %d" % i, "words": 2, "app": "discord" if i % 2 else "kitty"} for i in range(5)]
        with open(os.path.join(self.state, "history.jsonl"), "w") as f:
            f.write("not json\n" + "".join(json.dumps(r) + "\n" for r in rows))
        h = self.call("/api/history?limit=2")[1]
        self.assertEqual((h["total"], [r["text"] for r in h["items"]]), (5, ["take 4", "take 3"]))
        self.assertEqual(self.call("/api/history?q=discord")[1]["total"], 2)
        self.assertEqual(self.call("/api/history/delete", {"ts": 104, "text": "take 4"})[0], 200)
        self.assertEqual(self.call("/api/history")[1]["total"], 4)
        self.assertEqual(self.call("/api/history/delete", {"all": True})[0], 200)
        self.assertEqual(self.call("/api/history")[1]["total"], 0)


if __name__ == "__main__":
    unittest.main()
