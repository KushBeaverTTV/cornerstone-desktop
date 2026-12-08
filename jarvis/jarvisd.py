#!/usr/bin/env python3
"""Cornerstone Jarvis daemon: hands-free wake word ('Hey Jarvis'), local GPU STT,
instant local PC fast-path router, live PC vitals & desktop context injection,
queued streaming default-agent (agy) runner, persistent multi-turn thread history,
and sentence-streaming local Piper British TTS voice replies.

State is published atomically to ~/.local/state/cornerstone-jarvis/state.json for
cornerstone.island to observe via FileView. Saved threads are persisted atomically
in ~/.local/state/cornerstone-jarvis/threads.json. Commands arrive over a local
UNIX socket at ~/.local/state/cornerstone-jarvis/jarvis.sock.
"""
import json
import math
import os
import queue
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
import warnings
import wave

import numpy as np

# Resolve sibling modules even when launched through a symlink in ~/.local/share.
_SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import jarvis_pc  # noqa: E402

HOME = os.path.expanduser("~")
DATA_DIR = os.path.join(HOME, ".local", "share", "cornerstone-jarvis")
CONF_DIR = os.path.join(HOME, ".config", "omarchy", "cornerstone-jarvis")
STATE_DIR = os.path.join(HOME, ".local", "state", "cornerstone-jarvis")
STATE_PATH = os.path.join(STATE_DIR, "state.json")
THREADS_PATH = os.path.join(STATE_DIR, "threads.json")
CONF_PATH = os.path.join(CONF_DIR, "config.json")
SOCK_PATH = os.path.join(STATE_DIR, "jarvis.sock")
VOICE_MODEL = os.path.join(DATA_DIR, "models", "en_GB-alan-medium.onnx")
KOKORO_MODEL = os.path.join(DATA_DIR, "models", "kokoro-v1.0.onnx")
KOKORO_VOICES = os.path.join(DATA_DIR, "models", "voices-v1.0.bin")
DICTATION_BIN = os.path.join(HOME, ".local", "bin", "omarchy-dictation-cornerstone")
WORK_DIR = os.path.join(HOME, "Work") if os.path.isdir(os.path.join(HOME, "Work")) else HOME

SAMPLE_RATE = 16000
CHUNK_SAMPLES = 1280  # 80 ms @ 16 kHz (native openWakeWord frame)
CHUNK_BYTES = CHUNK_SAMPLES * 2
MAX_HISTORY_MESSAGES = 60
MAX_SAVED_THREADS = 20
MAX_MESSAGE_CHARS = 16000
MAX_SOCKET_BYTES = 256 * 1024
MAX_QUEUED_PROMPTS = 8
MAX_TOOL_STEPS = 5
STREAM_FLUSH_INTERVAL = 0.09  # Throttle disk flushes while streaming tokens
TTS_SPOKEN_CHAR_BUDGET = 650

SPEED_MODES = ("fast", "balanced", "deep")
SPEED_MODE_ARGS = {
    "fast": ["--model", "gemini-3.8-flash-low", "--effort", "low"],
    "balanced": ["--effort", "medium"],
    "deep": ["--model", "gemini-4-neon-high", "--effort", "high"],
}

DEFAULT_CONFIG = {
    "wakeEnabled": True,
    "ttsEnabled": True,
    "ttsEngine": "kokoro",
    "kokoroVoice": "bm_george",
    "kokoroSpeed": 1.05,
    "kokoroLang": "en-gb",
    "wakeThreshold": 0.55,
    "silenceSeconds": 1.35,
    "maxListenSeconds": 120.0,
    "noSpeechTimeoutSeconds": 6.0,
    "vadThreshold": 0.45,
    "threadTtlSeconds": 7200,
    "speechRmsThreshold": 380,
    "speedMode": "balanced",
    "safeMode": False,
    "contextEnabled": True,
}

QUIET_STREAMS = (
    "cornerstone-jarvis",
    "gsr-default_output", "default_output", "gsr-app",
    "peak", "monitor", "cava", "easyeffects",
)

VOICE_FRAMING = (
    "[Cornerstone Jarvis — Omarchy Dynamic Island voice & PC command mode. "
    "The user is speaking or quick-typing from the desktop notch. "
    "Respond concisely in 1-3 short, natural sentences unless asked for detail. "
    "Avoid markdown tables or raw file:// links in brief spoken answers.]\n\n"
)

SAFE_MODE_FRAMING = (
    "[Safe Mode active: Do NOT run destructive commands, kill processes, restart system/audio services, "
    "delete files, or alter system config without first telling the user what you plan to do and asking for confirmation.]\n\n"
)


def atomic_write_json(path: str, payload) -> None:
    """Write JSON atomically so readers never observe a half-written file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    text = json.dumps(payload, ensure_ascii=False)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def strip_for_speech(text: str, max_chars: int = TTS_SPOKEN_CHAR_BUDGET) -> str:
    """Turn an agent markdown reply into clean, natural spoken English."""
    if not text:
        return ""
    s = re.sub(r"```[\s\S]*?```", " I've shown the code on screen. ", text)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"https?://\S+", "", s)
    s = re.sub(r"file://\S+", "", s)
    s = re.sub(r"[*_#~>|]+", " ", s)
    s = re.sub(r"\s+([.,!?;:])", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip()
    if max_chars > 0 and len(s) > max_chars:
        cut = s[:max_chars]
        last = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
        s = cut[: last + 1] if last > 120 else cut.rstrip() + "."
    return s


def split_speakable_sentences(buf: str, min_chars: int = 24) -> tuple:
    """Pop complete speakable sentences from a streaming buffer.

    Returns (sentences_list, remainder_str). Avoids splitting inside open fenced
    code blocks so code isn't read aloud mid-stream.
    """
    if not buf or buf.count("```") % 2 == 1:
        return [], buf
    sentences = []
    pos = 0
    for m in re.finditer(r"(?:[.!?](?:\s+|$)|\n{2,})", buf):
        end = m.end()
        candidate = buf[pos:end].strip()
        if len(candidate) >= min_chars:
            sentences.append(candidate)
            pos = end
    return sentences, buf[pos:]


def _short_label(text: str, limit: int = 34) -> str:
    clean = re.sub(r"\s+", " ", str(text or "")).strip().rstrip("….")
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip("….") + "…"


def _with_ellipsis(text: str, limit: int = 38) -> str:
    s = _short_label(text, limit)
    return s if s.endswith("…") else (s + "…")


def _humanize_shell_cmd(cmd: str) -> str:
    c = re.sub(r"\s+", " ", str(cmd or "")).strip()
    low = c.lower()
    if "qmltestrunner" in low or "unittest" in low or "pytest" in low:
        return "Running tests…"
    if "qmllint" in low:
        return "Linting QML…"
    if "journalctl" in low:
        return "Checking logs…"
    if "grim" in low:
        return "Capturing screen…"
    if "hyprctl" in low:
        return "Inspecting windows…"
    if "systemctl" in low:
        return "Checking services…"
    if "pactl" in low or "wpctl" in low:
        return "Checking audio…"
    if "pacman" in low or "omarchy install" in low or "omarchy pkg" in low:
        return "Managing packages…"
    if "omarchy restart" in low or "omarchy-shell" in low:
        return "Updating shell…"
    if re.search(r"\bgit\s+", low):
        return "Running git…"
    first_cmd = c.splitlines()[0].split("&&")[0].split(";")[0].strip()
    return _with_ellipsis(f"Running: {first_cmd}", 36)


def summarize_step(step: dict) -> str:
    """Produce a rich, human-readable status line from an agy stream-json step_update."""
    if not isinstance(step, dict):
        return ""
    st = str(step.get("step_type") or "").lower()
    if not st or st in ("user_input", "system_message"):
        return ""

    # Rich tool inspection: agy emits step_type="tool" with tool_name & tool_info.parameters
    tool_info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
    tool_name = str(step.get("tool_name") or tool_info.get("name") or "").lower()
    params = tool_info.get("parameters") if isinstance(tool_info.get("parameters"), dict) else {}

    if tool_name or st == "tool":
        summary = str(params.get("toolSummary") or params.get("Description") or "").strip()
        if summary:
            return _with_ellipsis(summary, 38)
        if tool_name in ("run_command", "shell", "bash", "terminal"):
            cmd = str(params.get("CommandLine") or params.get("command") or "").strip()
            if cmd:
                return _humanize_shell_cmd(cmd)
            return "Running command…"
        if tool_name in ("read_file", "view_file", "list_dir"):
            p = str(params.get("Path") or params.get("path") or "").strip()
            if p:
                return _with_ellipsis(f"Reading {os.path.basename(p) or p}", 34)
            return "Checking files…"
        if tool_name in ("edit_file", "write_file", "replace_file_content", "multi_replace_file_content"):
            p = str(params.get("Path") or params.get("TargetFile") or "").strip()
            if p:
                return _with_ellipsis(f"Editing {os.path.basename(p) or p}", 34)
            return "Making changes…"
        if tool_name in ("search_web", "grep_search", "find_by_name"):
            q = str(params.get("query") or params.get("Query") or params.get("Pattern") or "").strip()
            if q:
                return _with_ellipsis(f"Searching: {q}", 34)
            return "Searching…"
        if tool_name == "update_steps":
            return "Planning steps…"
        if tool_name:
            return _with_ellipsis(tool_name.replace("_", " ").capitalize(), 32)
        return "Working…"

    if "think" in st or "plan" in st:
        return "Thinking…"
    if "command" in st or "shell" in st or "terminal" in st:
        return "Running command…"
    if "search" in st or "grep" in st or "find" in st or "web" in st:
        return "Searching…"
    if "read" in st or "view" in st or "list" in st:
        return "Checking files…"
    if "write" in st or "edit" in st or "replace" in st:
        return "Making changes…"
    if "agent_response" in st:
        return "Responding…"
    return _with_ellipsis(st.replace("_", " ").capitalize(), 32)


def clip_title(text: str, limit: int = 72) -> str:
    """Build a compact single-line thread title from the first user prompt."""
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if not clean:
        return "Untitled chat"
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


def normalize_messages(raw_list, fallback_ts: float = 0.0) -> list:
    """Validate and bound a list of chat history messages."""
    if not isinstance(raw_list, list):
        return []
    out = []
    for idx, item in enumerate(raw_list[-MAX_HISTORY_MESSAGES:]):
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip().lower()
        text = str(item.get("text") or "").strip()
        if role not in ("user", "assistant", "error") or not text:
            continue
        if len(text) > MAX_MESSAGE_CHARS:
            text = text[: MAX_MESSAGE_CHARS - 1].rstrip() + "…"
        try:
            ts = float(item.get("ts") or fallback_ts or 0.0)
        except (TypeError, ValueError):
            ts = float(fallback_ts or 0.0)
        if not math.isfinite(ts) or ts < 0:
            ts = 0.0
        mid = str(item.get("id") or f"restored-{idx}").strip()
        out.append({"id": mid, "role": role, "text": text, "ts": ts})
    return out


def count_completed_turns(messages: list) -> int:
    """Count completed assistant turns in a thread."""
    if not messages:
        return 0
    assistant_turns = sum(1 for m in messages if m.get("role") == "assistant")
    if assistant_turns > 0:
        return assistant_turns
    return sum(1 for m in messages if m.get("role") == "user")


def make_thread_summary(thread: dict) -> dict:
    """Compact summary emitted inside state.json for instant UI rendering."""
    msgs = thread.get("messages") or []
    return {
        "id": str(thread.get("id") or ""),
        "conversationId": str(thread.get("conversationId") or ""),
        "title": str(thread.get("title") or "Untitled chat"),
        "createdAt": float(thread.get("createdAt") or 0.0),
        "updatedAt": float(thread.get("updatedAt") or 0.0),
        "turnCount": int(thread.get("turnCount") or count_completed_turns(msgs)),
        "messageCount": len(msgs),
    }


def active_external_mic_app() -> str:
    """Return the app name of another active microphone recorder (e.g. Discord, OBS), or ''."""
    try:
        out = subprocess.check_output(
            ["pactl", "list", "source-outputs"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=1.5,
        )
    except Exception:
        return ""
    blocks = out.split("Source Output #")[1:]
    for blk in blocks:
        if "Corked: yes" in blk:
            continue
        m_app = re.search(r'application\.name\s*=\s*"([^"]+)"', blk)
        m_media = re.search(r'media\.name\s*=\s*"([^"]+)"', blk)
        app = (m_app.group(1) if m_app else "").strip()
        media = (m_media.group(1) if m_media else "").strip()
        combined = f"{app} {media}".lower()
        if not combined.strip():
            continue
        if any(q in combined for q in QUIET_STREAMS):
            continue
        return app or media
    return ""


def generate_chime(path: str, freqs: list, dur: float = 0.085, vol: float = 0.22):
    """Synthesize a crisp, pleasant two-tone chime WAV (no external assets needed)."""
    sr = 24000
    frames = []
    for f in freqs:
        n = int(sr * dur)
        for i in range(n):
            t = i / sr
            env = math.sin(math.pi * (i / n)) ** 1.4
            val = math.sin(2.0 * math.pi * f * t) * env * vol
            frames.append(int(max(-1.0, min(1.0, val)) * 32767))
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack("<" + "h" * len(frames), *frames))


def load_config(path: str = CONF_PATH) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            cfg.update(data)
    except Exception:
        pass
    if cfg.get("speedMode") not in SPEED_MODES:
        cfg["speedMode"] = DEFAULT_CONFIG["speedMode"]
    return cfg


def save_config(cfg: dict, path: str = CONF_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def preferred_mic_target() -> str:
    """Honor Cornerstone Audio's pinned mic for 'Cornerstone' if set."""
    pins = os.path.join(HOME, ".config", "omarchy", "audio-mic-pins.json")
    try:
        with open(pins, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            val = data.get("Cornerstone") or data.get("Jarvis") or ""
            return str(val).strip()
    except Exception:
        pass
    return ""


def terminate_proc(proc, timeout: float = 1.2):
    """Gracefully terminate a subprocess, escalating to SIGKILL if needed."""
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=timeout)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=0.5)
        except Exception:
            pass


def read_socket_request(conn: socket.socket) -> str:
    """Read a complete newline-delimited or EOF-terminated JSON command."""
    chunks = []
    total = 0
    while total < MAX_SOCKET_BYTES:
        try:
            chunk = conn.recv(65536)
        except socket.timeout:
            break
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if b"\n" in chunk:
            break
    return b"".join(chunks).decode("utf-8", errors="replace").strip()


class JarvisDaemon:
    def __init__(
        self,
        state_dir: str = STATE_DIR,
        conf_dir: str = CONF_DIR,
        data_dir: str = DATA_DIR,
        create_chimes: bool = True,
    ):
        self.state_dir = state_dir
        self.conf_dir = conf_dir
        self.data_dir = data_dir
        self.state_path = os.path.join(state_dir, "state.json")
        self.threads_path = os.path.join(state_dir, "threads.json")
        self.conf_path = os.path.join(conf_dir, "config.json")
        self.sock_path = os.path.join(state_dir, "jarvis.sock")
        self.voice_model = os.path.join(data_dir, "models", "en_GB-alan-medium.onnx")
        self.kokoro_model = os.path.join(data_dir, "models", "kokoro-v1.0.onnx")
        self.kokoro_voices = os.path.join(data_dir, "models", "voices-v1.0.bin")

        os.makedirs(self.state_dir, exist_ok=True)
        os.makedirs(self.conf_dir, exist_ok=True)
        self.cfg = load_config(self.conf_path)
        self.lock = threading.RLock()
        self.stop_event = threading.Event()

        # Audio chimes
        self.chime_start = os.path.join(self.state_dir, "chime-start.wav")
        self.chime_done = os.path.join(self.state_dir, "chime-done.wav")
        if create_chimes:
            generate_chime(self.chime_start, [587.33, 880.0], dur=0.075, vol=0.20)
            generate_chime(self.chime_done, [880.0, 659.25], dur=0.07, vol=0.16)

        self.saved_threads = self._load_saved_threads()
        self.state = {
            "phase": "idle",
            "wakeEnabled": bool(self.cfg.get("wakeEnabled", True)),
            "wakeGated": False,
            "wakeGateReason": "",
            "wakeError": "",
            "ttsEnabled": bool(self.cfg.get("ttsEnabled", True)),
            "speedMode": str(self.cfg.get("speedMode", "balanced")),
            "safeMode": bool(self.cfg.get("safeMode", False)),
            "contextEnabled": bool(self.cfg.get("contextEnabled", True)),
            "threadId": "",
            "conversationId": "",
            "prompt": "",
            "statusLine": "",
            "toolSteps": [],
            "queuedPrompts": [],
            "queueCount": 0,
            "pendingAction": None,
            "attachments": {"screenshotPath": "", "clipboard": ""},
            "vitals": {},
            "reply": "",
            "streamingReply": "",
            "error": "",
            "notice": "",
            "noticeAt": 0.0,
            "history": [],
            "threads": [],
            "startedAt": 0.0,
            "updatedAt": time.time(),
            "lastThreadAt": 0.0,
            "level": 0.0,
            "turnCount": 0,
            "wakeReady": False,
            "ttsReady": os.path.isfile(self.kokoro_model) or os.path.isfile(self.voice_model),
        }
        self._last_thread_at = 0.0
        self._msg_seq = 0
        self._run_gen = 0
        self._listen_stop = threading.Event()
        self._active_rec_proc = None
        self._active_agent_proc = None
        self._active_tts_proc = None
        self._worker_thread = None
        self._wake_model = None
        self._piper_voice = None
        self._piper_lock = threading.Lock()
        self._kokoro_voice = None
        self._kokoro_lock = threading.Lock()
        self._vad_model = None
        self._vad_lock = threading.Lock()
        self._wake_cooldown_until = 0.0
        self._prompt_queue = []
        self._pending_action = None
        self._attachments = {"screenshotPath": "", "clipboard": "", "mediaFiles": []}
        self._last_alerted_crash = ""
        self._last_vitals_sig = ""

        self._restore_persisted_state()
        self._sync_thread_summaries()
        self._publish_state()

    def _new_thread_id(self) -> str:
        return f"t-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}"

    def _next_msg_id(self) -> str:
        with self.lock:
            self._msg_seq += 1
            return f"m-{int(time.time() * 1000)}-{self._msg_seq}"

    def _load_saved_threads(self) -> list:
        try:
            with open(self.threads_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list):
                return []
        except Exception:
            return []

        cleaned = []
        seen = set()
        for item in data:
            if not isinstance(item, dict):
                continue
            tid = str(item.get("id") or "").strip()
            if not tid or tid in seen:
                continue
            msgs = normalize_messages(item.get("messages") or [])
            if not msgs:
                continue
            seen.add(tid)
            first_user = next((m["text"] for m in msgs if m["role"] == "user"), msgs[0]["text"])
            created_at = float(item.get("createdAt") or msgs[0].get("ts") or 0.0)
            updated_at = float(item.get("updatedAt") or msgs[-1].get("ts") or created_at)
            cleaned.append({
                "id": tid,
                "conversationId": str(item.get("conversationId") or "").strip(),
                "title": clip_title(item.get("title") or first_user),
                "createdAt": created_at,
                "updatedAt": updated_at,
                "turnCount": count_completed_turns(msgs),
                "messages": msgs,
            })
        cleaned.sort(key=lambda t: t["updatedAt"], reverse=True)
        return cleaned[:MAX_SAVED_THREADS]

    def _persist_saved_threads(self):
        with self.lock:
            snapshot = list(self.saved_threads[:MAX_SAVED_THREADS])
            self._sync_thread_summaries()
        atomic_write_json(self.threads_path, snapshot)

    def _sync_thread_summaries(self):
        with self.lock:
            self.state["threads"] = [make_thread_summary(t) for t in self.saved_threads[:MAX_SAVED_THREADS]]

    def _sync_queue_state(self):
        with self.lock:
            self.state["queuedPrompts"] = list(self._prompt_queue)
            self.state["queueCount"] = len(self._prompt_queue)

    def _public_attachments(self) -> dict:
        with self.lock:
            sp = str(self._attachments.get("screenshotPath") or "")
            cb = str(self._attachments.get("clipboard") or "")
            mfs = [
                {"kind": str(m.get("kind") or "file"), "label": str(m.get("label") or "")}
                for m in (self._attachments.get("mediaFiles") or [])
                if m.get("path") and os.path.isfile(str(m["path"]))
            ]
        return {
            "screenshotPath": sp if (sp and os.path.isfile(sp)) else "",
            "clipboard": cb[:140] + ("…" if len(cb) > 140 else ""),
            "mediaFiles": mfs,
            "hasScreenshot": bool(sp and os.path.isfile(sp)),
            "hasClipboard": bool(cb),
            "hasMedia": len(mfs) > 0,
        }

    def _public_pending_action(self):
        with self.lock:
            act = self._pending_action
        if not act:
            return None
        return {
            "id": str(act.get("id") or ""),
            "label": str(act.get("label") or ""),
            "detail": str(act.get("detail") or ""),
        }

    def _upsert_saved_thread(self, tid: str, conv_id: str, messages: list, updated_at: float = 0.0):
        """Save or update a non-empty thread in the recent threads archive."""
        msgs = normalize_messages(messages)
        if not msgs:
            return
        tid = str(tid or "").strip() or self._new_thread_id()
        first_user = next((m["text"] for m in msgs if m["role"] == "user"), msgs[0]["text"])
        created_at = float(msgs[0].get("ts") or updated_at or time.time())
        last_ts = float(updated_at or msgs[-1].get("ts") or created_at)

        with self.lock:
            existing = next((t for t in self.saved_threads if t["id"] == tid), None)
            if existing is not None:
                created_at = float(existing.get("createdAt") or created_at)
            entry = {
                "id": tid,
                "conversationId": str(conv_id or "").strip(),
                "title": clip_title(first_user),
                "createdAt": created_at,
                "updatedAt": last_ts,
                "turnCount": count_completed_turns(msgs),
                "messages": msgs,
            }
            self.saved_threads = [t for t in self.saved_threads if t["id"] != tid]
            self.saved_threads.insert(0, entry)
            self.saved_threads.sort(key=lambda t: t["updatedAt"], reverse=True)
            self.saved_threads = self.saved_threads[:MAX_SAVED_THREADS]
        self._persist_saved_threads()

    def _archive_active_thread(self):
        with self.lock:
            hist = list(self.state.get("history") or [])
            if not hist:
                return
            tid = str(self.state.get("threadId") or "").strip() or self._new_thread_id()
            self.state["threadId"] = tid
            conv_id = str(self.state.get("conversationId") or "").strip()
            last_ts = float(self._last_thread_at or hist[-1].get("ts") or time.time())
        self._upsert_saved_thread(tid, conv_id, hist, updated_at=last_ts)

    def _append_history(self, role: str, text: str, ts: float = 0.0):
        clean = str(text or "").strip()
        if role not in ("user", "assistant", "error") or not clean:
            return
        if len(clean) > MAX_MESSAGE_CHARS:
            clean = clean[: MAX_MESSAGE_CHARS - 1].rstrip() + "…"
        now_ts = float(ts or time.time())
        entry = {
            "id": self._next_msg_id(),
            "role": role,
            "text": clean,
            "ts": now_ts,
        }
        with self.lock:
            if not self.state.get("threadId"):
                self.state["threadId"] = self._new_thread_id()
            hist = list(self.state.get("history") or [])
            hist.append(entry)
            if len(hist) > MAX_HISTORY_MESSAGES:
                hist = hist[-MAX_HISTORY_MESSAGES:]
            self.state["history"] = hist
            self.state["turnCount"] = count_completed_turns(hist)

    def _restore_persisted_state(self):
        """Restore recent thread & chat history across daemon restarts cleanly."""
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if not isinstance(saved, dict):
                return
        except Exception:
            return

        now = time.time()
        ttl = float(self.cfg.get("threadTtlSeconds", DEFAULT_CONFIG["threadTtlSeconds"]))
        saved_phase = str(saved.get("phase") or "idle")
        last_at = float(saved.get("lastThreadAt") or saved.get("updatedAt") or 0.0)

        restored_history = []
        raw_hist = saved.get("history")
        if isinstance(raw_hist, list):
            restored_history = normalize_messages(raw_hist, fallback_ts=last_at or now)
        else:
            p = str(saved.get("prompt") or "").strip()
            r = str(saved.get("reply") or "").strip()
            if p:
                restored_history.append({
                    "id": "restored-user",
                    "role": "user",
                    "text": p,
                    "ts": float(saved.get("startedAt") or last_at or now),
                })
            if r and saved_phase not in ("thinking", "transcribing"):
                restored_history.append({
                    "id": "restored-assistant",
                    "role": "assistant",
                    "text": r,
                    "ts": float(saved.get("updatedAt") or last_at or now),
                })

        if not restored_history:
            return

        conv_id = str(saved.get("conversationId") or "").strip()
        tid = str(saved.get("threadId") or "").strip() or self._new_thread_id()
        effective_last = last_at or float(restored_history[-1].get("ts") or now)

        self._upsert_saved_thread(tid, conv_id, restored_history, updated_at=effective_last)

        if effective_last > 0 and (now - effective_last) > ttl:
            return

        last_user = next((m["text"] for m in reversed(restored_history) if m["role"] == "user"), "")
        last_reply = next((m["text"] for m in reversed(restored_history) if m["role"] == "assistant"), "")
        last_msg = restored_history[-1]
        restored_phase = "error" if last_msg["role"] == "error" else "reply"
        restored_err = last_msg["text"] if last_msg["role"] == "error" else ""

        with self.lock:
            self._last_thread_at = effective_last
            self.state["threadId"] = tid
            self.state["conversationId"] = conv_id
            self.state["history"] = restored_history
            self.state["turnCount"] = count_completed_turns(restored_history)
            self.state["prompt"] = last_user
            self.state["reply"] = last_reply
            self.state["error"] = restored_err
            self.state["notice"] = ""
            self.state["noticeAt"] = 0.0
            self.state["lastThreadAt"] = effective_last
            self.state["phase"] = restored_phase

    def _publish_state(self):
        with self.lock:
            self.state["updatedAt"] = time.time()
            self.state["queuedPrompts"] = list(self._prompt_queue)
            self.state["queueCount"] = len(self._prompt_queue)
            self.state["pendingAction"] = self._public_pending_action()
            self.state["attachments"] = self._public_attachments()
            payload = dict(self.state)
        atomic_write_json(self.state_path, payload)

    def _update(self, **kwargs):
        with self.lock:
            self.state.update(kwargs)
        self._publish_state()

    def _idle_or_reply_phase(self) -> str:
        with self.lock:
            hist = self.state.get("history") or []
            if not hist:
                return "idle"
            return "error" if hist[-1].get("role") == "error" else "reply"

    def _play_chime(self, path: str):
        if os.path.isfile(path) and shutil.which("pw-play"):
            try:
                subprocess.Popen(
                    ["pw-play", "--media-name", "cornerstone-jarvis-cue", path],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except Exception:
                pass

    def _load_wake_model(self):
        if self._wake_model is not None:
            return self._wake_model
        try:
            with warnings.catch_warnings():
                warnings.filterwarnings(
                    "ignore",
                    message=r".*CUDAExecutionProvider.*",
                    category=UserWarning,
                )
                import openwakeword
                paths = openwakeword.get_pretrained_model_paths()
                jarvis = [p for p in paths if "hey_jarvis" in os.path.basename(p).lower()]
                if not jarvis:
                    self._update(wakeReady=False, wakeError="hey_jarvis model not found")
                    return None
                # Compatible with both ONNX-only openWakeWord builds (no inference_framework
                # kwarg on AudioFeatures) and older multi-framework builds.
                try:
                    self._wake_model = openwakeword.Model(
                        wakeword_model_paths=jarvis,
                        vad_threshold=0.5,
                    )
                except TypeError:
                    self._wake_model = openwakeword.Model(
                        wakeword_model_paths=jarvis,
                        vad_threshold=0.5,
                        inference_framework="onnx",
                    )
            self._update(wakeReady=True, wakeError="")
            return self._wake_model
        except Exception as e:
            err = str(e)
            sys.stderr.write(f"openWakeWord init failed: {err}\n")
            self._update(wakeReady=False, wakeError=err[:140])
            return None

    def _has_tts_model(self) -> bool:
        return (
            (os.path.isfile(self.kokoro_model) and os.path.isfile(self.kokoro_voices))
            or os.path.isfile(self.voice_model)
        )

    def _load_kokoro(self):
        with self._kokoro_lock:
            if self._kokoro_voice is not None:
                return self._kokoro_voice
            if not (os.path.isfile(self.kokoro_model) and os.path.isfile(self.kokoro_voices)):
                return None
            try:
                from kokoro_onnx import Kokoro
                self._kokoro_voice = Kokoro(self.kokoro_model, self.kokoro_voices)
                self._update(ttsReady=True)
                return self._kokoro_voice
            except Exception as e:
                sys.stderr.write(f"Kokoro init failed: {e}\n")
                return None

    def _load_vad(self):
        with self._vad_lock:
            if self._vad_model is not None:
                return self._vad_model
            try:
                from openwakeword.vad import VAD
                self._vad_model = VAD()
                return self._vad_model
            except Exception as e:
                sys.stderr.write(f"Silero VAD init failed: {e}\n")
                return None

    def _load_tts(self):
        engine = str(self.cfg.get("ttsEngine", DEFAULT_CONFIG["ttsEngine"])).lower()
        if engine == "kokoro":
            if self._load_kokoro() is not None:
                return
        self._load_piper()

    def _load_piper(self):
        with self._piper_lock:
            if self._piper_voice is not None:
                return self._piper_voice
            if not os.path.isfile(self.voice_model):
                return None
            try:
                from piper import PiperVoice
                self._piper_voice = PiperVoice.load(self.voice_model)
                self._update(ttsReady=True)
                return self._piper_voice
            except Exception as e:
                sys.stderr.write(f"Piper init failed: {e}\n")
                self._update(ttsReady=False)
                return None

    def _pw_record_cmd(self, out_target: str, fmt: str = "raw") -> list:
        cmd = [
            "pw-record",
            "--rate", str(SAMPLE_RATE),
            "--channels", "1",
            "--format", "s16",
            "-P", '{ media.name = "cornerstone-jarvis" application.name = "cornerstone-jarvis" }',
        ]
        target = preferred_mic_target()
        if target:
            cmd += ["--target", target]
        if fmt == "raw":
            cmd += ["--raw", out_target]
        else:
            cmd += [out_target]
        return cmd

    def _bump_gen(self) -> int:
        with self.lock:
            self._run_gen += 1
            return self._run_gen

    def _is_current_gen(self, gen: int) -> bool:
        with self.lock:
            return gen == self._run_gen and not self.stop_event.is_set()

    def stop_active(self, notice: str = "", clear_queue: bool = True):
        """Cancel listening, agent generation, or TTS playback cleanly."""
        self._bump_gen()
        self._listen_stop.set()
        with self.lock:
            rp = self._active_rec_proc
            ap = self._active_agent_proc
            tp = self._active_tts_proc
            self._active_rec_proc = None
            self._active_agent_proc = None
            self._active_tts_proc = None
            if clear_queue:
                self._prompt_queue.clear()
            cur = self.state["phase"]
        for p in (tp, ap, rp):
            terminate_proc(p)
        if cur in ("listening", "transcribing", "thinking", "speaking"):
            updates = {
                "phase": self._idle_or_reply_phase(),
                "statusLine": "",
                "toolSteps": [],
                "streamingReply": "",
                "level": 0.0,
            }
            if notice:
                updates["notice"] = notice
                updates["noticeAt"] = time.time()
            self._update(**updates)
        elif clear_queue:
            self._publish_state()

    def _play_tts_chunk(self, spoken_text: str, gen: int, idx: int = 0) -> bool:
        """Synthesize and play one clean spoken chunk via Kokoro (or Piper fallback) + pw-play."""
        if not spoken_text or not self._is_current_gen(gen):
            return False
        wav_path = os.path.join(self.state_dir, f"tts-chunk-{idx % 2}.wav")
        engine = str(self.cfg.get("ttsEngine", DEFAULT_CONFIG["ttsEngine"])).lower()
        synthesized = False
        try:
            if engine == "kokoro":
                kokoro = self._load_kokoro()
                if kokoro is not None and self._is_current_gen(gen):
                    voice_name = str(self.cfg.get("kokoroVoice", DEFAULT_CONFIG["kokoroVoice"]))
                    speed = float(self.cfg.get("kokoroSpeed", DEFAULT_CONFIG["kokoroSpeed"]))
                    lang = str(self.cfg.get("kokoroLang", DEFAULT_CONFIG["kokoroLang"]))
                    samples, sr = kokoro.create(spoken_text, voice=voice_name, speed=speed, lang=lang)
                    pcm = np.clip(samples, -1.0, 1.0)
                    pcm_i16 = (pcm * 32767.0).astype(np.int16)
                    with wave.open(wav_path, "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(int(sr))
                        wf.writeframes(pcm_i16.tobytes())
                    synthesized = True
            if not synthesized:
                voice = self._load_piper()
                if voice is None or not self._is_current_gen(gen):
                    return False
                with wave.open(wav_path, "wb") as wf:
                    voice.synthesize_wav(spoken_text, wf)
                synthesized = True
            if not synthesized or not self._is_current_gen(gen):
                return False
            proc = subprocess.Popen(
                ["pw-play", "--media-name", "cornerstone-jarvis-tts", wav_path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            with self.lock:
                if gen != self._run_gen:
                    terminate_proc(proc)
                    return False
                self._active_tts_proc = proc
            proc.wait()
            return True
        except Exception as e:
            sys.stderr.write(f"TTS error: {e}\n")
            return False
        finally:
            with self.lock:
                self._active_tts_proc = None

    def _speak(self, text: str, gen: int):
        if not self._is_current_gen(gen):
            return
        with self.lock:
            if not self.state.get("ttsEnabled"):
                return
        spoken = strip_for_speech(text)
        if not spoken:
            return
        self._update(phase="speaking", statusLine="Speaking…")
        try:
            self._play_tts_chunk(spoken, gen, idx=0)
        finally:
            with self.lock:
                still_speaking = gen == self._run_gen and self.state["phase"] == "speaking"
            if still_speaking:
                self._update(phase=self._idle_or_reply_phase(), statusLine="")

    def _start_streaming_speaker(self, gen: int):
        """Start a background sentence-by-sentence Piper speaker for the current turn.

        Returns (feed_fn, finish_fn, spoken_any_ref).
        """
        with self.lock:
            tts_on = bool(self.state.get("ttsEnabled"))
        if not tts_on or not self._has_tts_model():
            return (lambda _delta: None), (lambda _full_reply: None), [False]

        q = queue.Queue()
        spoken_chars = [0]
        spoken_any = [False]
        buf = [""]
        done_sentinel = object()

        def worker():
            idx = 0
            while True:
                item = q.get()
                if item is done_sentinel:
                    break
                if not self._is_current_gen(gen):
                    continue
                if self._play_tts_chunk(item, gen, idx=idx):
                    idx += 1

        t = threading.Thread(target=worker, daemon=True)
        t.start()

        def enqueue_text(raw_sentence: str):
            if spoken_chars[0] >= TTS_SPOKEN_CHAR_BUDGET or not self._is_current_gen(gen):
                return
            rem_budget = TTS_SPOKEN_CHAR_BUDGET - spoken_chars[0]
            clean = strip_for_speech(raw_sentence, max_chars=rem_budget)
            if not clean:
                return
            spoken_chars[0] += len(clean) + 1
            spoken_any[0] = True
            q.put(clean)

        def feed(delta: str):
            if not delta or spoken_chars[0] >= TTS_SPOKEN_CHAR_BUDGET:
                return
            buf[0] += delta
            sentences, rest = split_speakable_sentences(buf[0])
            buf[0] = rest
            for s in sentences:
                enqueue_text(s)

        def finish(final_reply: str):
            if buf[0].strip() and spoken_chars[0] < TTS_SPOKEN_CHAR_BUDGET:
                enqueue_text(buf[0])
                buf[0] = ""
            elif not spoken_any[0] and final_reply:
                enqueue_text(final_reply)
            if spoken_any[0] and self._is_current_gen(gen):
                self._update(phase="speaking", statusLine="Speaking…")
            q.put(done_sentinel)
            t.join(timeout=60.0)
            with self.lock:
                still_speaking = gen == self._run_gen and self.state["phase"] == "speaking"
            if still_speaking:
                self._update(phase=self._idle_or_reply_phase(), statusLine="")

        return feed, finish, spoken_any

    def _finish_local_turn(self, prompt: str, reply: str, gen: int, is_error: bool = False):
        """Commit an instant fast-path reply to history and speak it."""
        if not self._is_current_gen(gen):
            return
        now = time.time()
        self._last_thread_at = now
        if prompt:
            self._append_history("user", prompt, ts=now)
        self._append_history("error" if is_error else "assistant", reply, ts=now)
        with self.lock:
            self.state["lastThreadAt"] = now
        self._archive_active_thread()
        self._update(
            phase="error" if is_error else "reply",
            prompt=prompt or self.state.get("prompt", ""),
            reply="" if is_error else reply,
            error=reply if is_error else "",
            streamingReply="",
            statusLine="",
            toolSteps=[],
            notice="",
            noticeAt=0.0,
            lastThreadAt=now,
            level=0.0,
        )
        if not is_error:
            self._speak(reply, gen)
        self._drain_next_queued(gen)

    def _drain_next_queued(self, prev_gen: int):
        """If the user queued follow-ups while busy, launch the next one cleanly."""
        if not self._is_current_gen(prev_gen):
            return
        with self.lock:
            if not self._prompt_queue:
                return
            next_prompt = self._prompt_queue.pop(0)
            self._sync_queue_state()
        gen = self._bump_gen()
        t = threading.Thread(target=self._run_agent, args=(next_prompt, gen), daemon=True)
        self._worker_thread = t
        t.start()

    def _run_agent(self, prompt: str, gen: int, skip_fast_path: bool = False):
        if not self._is_current_gen(gen):
            return
        prompt = prompt.strip()
        if not prompt:
            self._update(phase=self._idle_or_reply_phase(), statusLine="", streamingReply="", toolSteps=[])
            return

        self.cfg = load_config(self.conf_path)

        # ---- 1. Instant local fast-path router (<150ms, zero LLM wait)
        if not skip_fast_path:
            fp = jarvis_pc.try_fast_path(prompt, self.state.get("vitals"))
            kind = fp.get("kind")
            if kind == "reply":
                self._finish_local_turn(prompt, fp["reply"], gen, is_error=False)
                return
            if kind == "action":
                act = fp["action"]
                with self.lock:
                    safe_on = bool(self.state.get("safeMode"))
                if act.get("destructive") and safe_on:
                    with self.lock:
                        self._pending_action = dict(act, prompt=prompt)
                    self._update(
                        notice=f"Confirm: {act['label']}",
                        noticeAt=time.time(),
                        statusLine="",
                    )
                    return
                ok, reply = jarvis_pc.execute_action(act)
                self._refresh_vitals_async()
                self._finish_local_turn(prompt, reply, gen, is_error=not ok)
                return
            if kind == "prompt" and fp.get("prompt"):
                prompt = fp["prompt"]

        # ---- 2. Agent conversation via agy
        now = time.time()
        ttl = float(self.cfg.get("threadTtlSeconds", DEFAULT_CONFIG["threadTtlSeconds"]))

        with self.lock:
            conv_id = str(self.state.get("conversationId") or "").strip()
            has_hist = bool(self.state.get("history"))
            expired = has_hist and self._last_thread_at > 0 and (now - self._last_thread_at) > ttl

        if expired:
            self._archive_active_thread()
            with self.lock:
                conv_id = ""
                self._last_thread_at = 0.0
                self.state["threadId"] = self._new_thread_id()
                self.state["conversationId"] = ""
                self.state["history"] = []
                self.state["turnCount"] = 0
                self.state["reply"] = ""
                self.state["error"] = ""

        with self.lock:
            if not self.state.get("threadId"):
                self.state["threadId"] = self._new_thread_id()
            conv_id = str(self.state.get("conversationId") or "").strip()
            speed_mode = str(self.state.get("speedMode") or "balanced")
            safe_mode = bool(self.state.get("safeMode"))
            ctx_enabled = bool(self.state.get("contextEnabled", True))
            att_snapshot = dict(self._attachments)
            att_snapshot["mediaFiles"] = list(self._attachments.get("mediaFiles") or [])
            self._attachments = {"screenshotPath": "", "clipboard": "", "mediaFiles": []}

        # Inject compact live PC context + any user-attached screenshot/media/clipboard.
        ctx_block = ""
        has_att = bool(
            att_snapshot.get("screenshotPath")
            or att_snapshot.get("clipboard")
            or att_snapshot.get("mediaFiles")
        )
        if ctx_enabled or has_att:
            vitals = self.state.get("vitals") or {}
            if ctx_enabled and (not vitals or (now - float(vitals.get("updatedAt") or 0)) > 20.0):
                try:
                    vitals = jarvis_pc.collect_vitals(include_crash=False)
                except Exception:
                    vitals = self.state.get("vitals") or {}
            ctx_block = jarvis_pc.build_pc_context(vitals if ctx_enabled else {}, att_snapshot)

        prefix = ""
        if not conv_id:
            prefix += VOICE_FRAMING
            mem_block = jarvis_pc.format_memory_context()
            if mem_block:
                prefix += mem_block
        if safe_mode:
            prefix += SAFE_MODE_FRAMING
        if ctx_block:
            prefix += ctx_block
        full_prompt = prefix + prompt

        cmd = [
            "agy",
            "--dangerously-skip-permissions",
            "--output-format", "stream-json",
        ]
        cmd += SPEED_MODE_ARGS.get(speed_mode, SPEED_MODE_ARGS["balanced"])
        cmd.append(f"--print={full_prompt}")
        if conv_id:
            cmd += ["--conversation", conv_id]

        self._append_history("user", prompt, ts=now)
        self._last_thread_at = now
        self._update(
            phase="thinking",
            prompt=prompt,
            streamingReply="",
            statusLine="Thinking…",
            toolSteps=[],
            error="",
            notice="",
            noticeAt=0.0,
            startedAt=now,
            lastThreadAt=now,
            level=0.0,
        )

        streamed = []
        tool_steps = []
        final_reply = ""
        new_conv_id = conv_id
        err_msg = ""
        last_stream_flush = 0.0
        feed_tts, finish_tts, _ = self._start_streaming_speaker(gen)

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=WORK_DIR,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            with self.lock:
                if gen != self._run_gen:
                    terminate_proc(proc)
                    return
                self._active_agent_proc = proc

            for raw_line in proc.stdout:
                if not self._is_current_gen(gen):
                    break
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                kind = ev.get("event")
                if kind == "init":
                    cid = str(ev.get("conversation_id") or "").strip()
                    if cid:
                        new_conv_id = cid
                        self._update(conversationId=cid)
                elif kind == "step_update":
                    su = ev.get("step_update") or {}
                    cid = str(su.get("conversation_id") or "").strip()
                    if cid:
                        new_conv_id = cid
                    delta = su.get("text_delta")
                    if delta:
                        streamed.append(delta)
                        feed_tts(delta)
                        t_now = time.time()
                        if (t_now - last_stream_flush) >= STREAM_FLUSH_INTERVAL:
                            last_stream_flush = t_now
                            self._update(
                                streamingReply="".join(streamed).strip(),
                                statusLine="Responding…",
                            )
                    else:
                        label = summarize_step(su)
                        if label and label != self.state.get("statusLine"):
                            if label not in ("Thinking…", "Responding…") and (not tool_steps or tool_steps[-1] != label):
                                tool_steps.append(label)
                                if len(tool_steps) > MAX_TOOL_STEPS:
                                    tool_steps = tool_steps[-MAX_TOOL_STEPS:]
                            self._update(statusLine=label, toolSteps=list(tool_steps))
                elif kind == "result":
                    res = ev.get("result") or {}
                    cid = str(res.get("conversation_id") or "").strip()
                    if cid:
                        new_conv_id = cid
                    resp = res.get("response")
                    if resp:
                        final_reply = str(resp).strip()
                    if res.get("status") not in (None, "SUCCESS"):
                        err_msg = str(res.get("error") or res.get("status"))

            stderr_tail = (proc.stderr.read() or "").strip()
            rc = proc.wait()
            with self.lock:
                self._active_agent_proc = None

            if not self._is_current_gen(gen):
                finish_tts("")
                self._archive_active_thread()
                return

            reply = final_reply or "".join(streamed).strip()
            if rc != 0 and not reply:
                finish_tts("")
                err_msg = err_msg or (stderr_tail.splitlines()[-1] if stderr_tail else f"agy exited {rc}")
                err_at = time.time()
                self._last_thread_at = err_at
                self._append_history("error", err_msg, ts=err_at)
                self._archive_active_thread()
                self._update(
                    phase="error",
                    conversationId=new_conv_id,
                    error=err_msg,
                    statusLine="",
                    toolSteps=[],
                    streamingReply="",
                    lastThreadAt=err_at,
                )
                self._drain_next_queued(gen)
                return

            if not reply:
                finish_tts("")
                err_at = time.time()
                self._last_thread_at = err_at
                err_msg = "No response from agent"
                self._append_history("error", err_msg, ts=err_at)
                self._archive_active_thread()
                self._update(
                    phase="error",
                    conversationId=new_conv_id,
                    error=err_msg,
                    statusLine="",
                    toolSteps=[],
                    streamingReply="",
                    lastThreadAt=err_at,
                )
                self._drain_next_queued(gen)
                return

            done_at = time.time()
            self._last_thread_at = done_at
            self._append_history("assistant", reply, ts=done_at)
            with self.lock:
                self.state["conversationId"] = new_conv_id
                self.state["lastThreadAt"] = done_at
            self._archive_active_thread()
            self._update(
                phase="reply",
                conversationId=new_conv_id,
                reply=reply,
                streamingReply="",
                statusLine="",
                toolSteps=[],
                error="",
                notice="",
                noticeAt=0.0,
                lastThreadAt=done_at,
            )
            finish_tts(reply)
            self._drain_next_queued(gen)
        except Exception as e:
            with self.lock:
                self._active_agent_proc = None
            finish_tts("")
            if not self._is_current_gen(gen):
                return
            err_at = time.time()
            self._append_history("error", str(e), ts=err_at)
            self._archive_active_thread()
            self._update(
                phase="error",
                error=str(e),
                statusLine="",
                toolSteps=[],
                streamingReply="",
                lastThreadAt=err_at,
            )
            self._drain_next_queued(gen)

    def _transcribe_wav(self, wav_path: str) -> tuple:
        """Transcribe WAV via Cornerstone GPU STT. Returns (text, err_reason)."""
        if not os.path.isfile(DICTATION_BIN):
            return "", "STT script missing"
        try:
            r = subprocess.run(
                [DICTATION_BIN, "transcribe-file", wav_path],
                capture_output=True, text=True, timeout=60,
            )
            txt = (r.stdout or "").strip()
            if r.returncode == 0:
                return txt, ""
            err_tail = (r.stderr or "").strip().splitlines()[-1] if (r.stderr or "").strip() else f"exit {r.returncode}"
            return "", f"STT error ({err_tail})"
        except subprocess.TimeoutExpired:
            return "", "STT timed out — check cornerstone-stt"
        except Exception as e:
            sys.stderr.write(f"transcribe-file error: {e}\n")
            return "", f"STT error ({e})"

    def _capture_and_ask(self, from_wake: bool, gen: int):
        if not self._is_current_gen(gen):
            return
        self.cfg = load_config(self.conf_path)
        self._listen_stop.clear()
        self._play_chime(self.chime_start)
        self._update(
            phase="listening",
            statusLine="Hey Jarvis — listening…" if from_wake else "Listening…",
            notice="",
            noticeAt=0.0,
            startedAt=time.time(),
            level=0.0,
        )

        pcm_chunks = []
        speech_started = False
        speech_started_at = 0.0
        last_speech_at = time.time()
        started_at = time.time()
        max_sec = float(self.cfg.get("maxListenSeconds", DEFAULT_CONFIG["maxListenSeconds"]))
        sil_sec = float(self.cfg.get("silenceSeconds", DEFAULT_CONFIG["silenceSeconds"]))
        no_speech_sec = float(self.cfg.get("noSpeechTimeoutSeconds", DEFAULT_CONFIG["noSpeechTimeoutSeconds"]))
        rms_thresh = float(self.cfg.get("speechRmsThreshold", DEFAULT_CONFIG["speechRmsThreshold"]))
        vad_thresh = float(self.cfg.get("vadThreshold", DEFAULT_CONFIG["vadThreshold"]))
        vad = self._load_vad()
        if vad is not None:
            vad.reset_states()
        vad_buf = bytearray()
        ambient_rms = 0.0
        last_level_push = 0.0

        proc = None
        try:
            proc = subprocess.Popen(
                self._pw_record_cmd("-", fmt="raw"),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            with self.lock:
                if gen != self._run_gen:
                    terminate_proc(proc)
                    return
                self._active_rec_proc = proc

            fd = proc.stdout.fileno()
            while self._is_current_gen(gen) and not self._listen_stop.is_set():
                rlist, _, _ = select.select([fd], [], [], 0.1)
                now = time.time()
                if now - started_at >= max_sec:
                    break
                if not rlist:
                    if speech_started and (now - speech_started_at) >= 0.45 and (now - last_speech_at) >= sil_sec:
                        break
                    if not speech_started and (now - started_at) >= (5.0 if from_wake else no_speech_sec):
                        break
                    continue
                data = os.read(fd, CHUNK_BYTES)
                if not data:
                    break
                pcm_chunks.append(data)
                vad_buf.extend(data)
                while len(vad_buf) >= CHUNK_BYTES:
                    frame_bytes = bytes(vad_buf[:CHUNK_BYTES])
                    del vad_buf[:CHUNK_BYTES]
                    arr_i16 = np.frombuffer(frame_bytes, dtype=np.int16)
                    rms = float(np.sqrt(np.mean(arr_i16.astype(np.float32) ** 2))) if arr_i16.size else 0.0
                    if vad is not None:
                        vad_score = float(vad.predict(arr_i16, frame_size=640))
                        is_speech = vad_score >= vad_thresh
                        if not is_speech:
                            ambient_rms = rms if ambient_rms == 0.0 else (ambient_rms * 0.9 + rms * 0.1)
                        speech_energy = max(0.0, rms - ambient_rms) / 3500.0
                        norm = min(1.0, max(speech_energy, vad_score * 0.75 if is_speech else 0.0))
                    else:
                        is_speech = rms >= rms_thresh
                        norm = min(1.0, rms / 4500.0)
                    if is_speech:
                        if not speech_started:
                            speech_started = True
                            speech_started_at = now
                        last_speech_at = now
                    if now - last_level_push >= 0.12:
                        last_level_push = now
                        if self._is_current_gen(gen):
                            self._update(level=round(norm, 2))
                if speech_started and (now - speech_started_at) >= 0.45 and (now - last_speech_at) >= sil_sec:
                    break
                if not speech_started and (now - started_at) >= (5.0 if from_wake else no_speech_sec):
                    break
        except Exception as e:
            sys.stderr.write(f"Listen error: {e}\n")
        finally:
            with self.lock:
                self._active_rec_proc = None
            terminate_proc(proc, timeout=1.0)

        if not self._is_current_gen(gen):
            return

        self._play_chime(self.chime_done)
        raw_pcm = b"".join(pcm_chunks)
        if len(raw_pcm) < SAMPLE_RATE * 2 * 0.25:
            self._update(
                phase=self._idle_or_reply_phase(),
                statusLine="",
                level=0.0,
                notice="" if from_wake else "Didn't catch anything",
                noticeAt=0.0 if from_wake else time.time(),
            )
            return

        wav_path = os.path.join(self.state_dir, "utterance.wav")
        with wave.open(wav_path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(raw_pcm)

        self._update(phase="transcribing", statusLine="Transcribing…", level=0.0)
        text, stt_err = self._transcribe_wav(wav_path)
        if not self._is_current_gen(gen):
            return
        if stt_err:
            self._update(
                phase=self._idle_or_reply_phase(),
                statusLine="",
                notice=stt_err,
                noticeAt=time.time(),
            )
            return
        text = re.sub(r"^(hey[\s,]+jarvis|jarvis)[\s,.:!?-]+", "", text, flags=re.I).strip()
        if not text:
            self._update(
                phase=self._idle_or_reply_phase(),
                statusLine="",
                notice="" if from_wake else "Didn't catch anything",
                noticeAt=0.0 if from_wake else time.time(),
            )
            return
        self._run_agent(text, gen)

    def trigger_listen(self, from_wake: bool = False):
        with self.lock:
            phase = self.state["phase"]
        if phase == "listening":
            self._listen_stop.set()
            return
        if phase in ("transcribing", "thinking", "speaking"):
            self.stop_active(clear_queue=False)
        gen = self._bump_gen()
        self._update(
            phase="listening",
            statusLine="Hey Jarvis — listening…" if from_wake else "Listening…",
            notice="",
            noticeAt=0.0,
            startedAt=time.time(),
            level=0.0,
        )
        t = threading.Thread(target=self._capture_and_ask, args=(from_wake, gen), daemon=True)
        self._worker_thread = t
        t.start()

    def trigger_ask(self, text: str, force_interrupt: bool = False) -> dict:
        text = str(text or "").strip()
        if not text:
            return {"ok": False, "error": "empty prompt"}
        with self.lock:
            phase = self.state["phase"]
            if not force_interrupt and phase in ("thinking", "transcribing"):
                if len(self._prompt_queue) >= MAX_QUEUED_PROMPTS:
                    return {"ok": False, "error": "queue full"}
                self._prompt_queue.append(text)
                qlen = len(self._prompt_queue)
                self._sync_queue_state()
                self._update(
                    notice=f"Queued (#{qlen}) — runs next",
                    noticeAt=time.time(),
                )
                return {"ok": True, "queued": True, "queueCount": qlen}

        if phase in ("listening", "transcribing", "thinking", "speaking"):
            self.stop_active(clear_queue=force_interrupt)
        gen = self._bump_gen()
        t = threading.Thread(target=self._run_agent, args=(text, gen), daemon=True)
        self._worker_thread = t
        t.start()
        return {"ok": True, "queued": False}

    def trigger_replay(self, text: str = "") -> bool:
        with self.lock:
            phase = self.state.get("phase")
            reply = str(text or "").strip()
            if not reply:
                reply = str(self.state.get("reply") or "").strip()
            if not reply:
                hist = self.state.get("history") or []
                reply = next((m["text"] for m in reversed(hist) if m["role"] == "assistant"), "")
        if not reply or phase in ("listening", "transcribing", "thinking"):
            return False
        if phase == "speaking":
            self.stop_active(clear_queue=False)
            if not text:
                return True
        gen = self._bump_gen()
        t = threading.Thread(target=self._speak, args=(reply, gen), daemon=True)
        t.start()
        return True

    def trigger_quick(self, action_name: str) -> dict:
        res = jarvis_pc.resolve_quick_action(action_name, self.state.get("vitals"))
        kind = res.get("kind")
        if kind == "none":
            return {"ok": False, "error": f"unknown quick action: {action_name}"}
        if kind == "prompt":
            return self.trigger_ask(res["prompt"])
        act = res["action"]
        with self.lock:
            safe_on = bool(self.state.get("safeMode"))
        if act.get("destructive") and safe_on:
            with self.lock:
                self._pending_action = dict(act)
            self._update(notice=f"Confirm: {act['label']}", noticeAt=time.time())
            return {"ok": True, "pending": True, "label": act["label"]}

        def _run():
            ok, msg = jarvis_pc.execute_action(act)
            self._refresh_vitals_async()
            self._update(notice=msg, noticeAt=time.time())
            if not ok:
                sys.stderr.write(f"Quick action {action_name} failed: {msg}\n")

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True, "action": act["label"]}

    def confirm_pending(self) -> dict:
        with self.lock:
            act = self._pending_action
            self._pending_action = None
        if not act:
            return {"ok": False, "error": "no pending action"}
        self._publish_state()
        gen = self._bump_gen()

        def _run():
            ok, reply = jarvis_pc.execute_action(act)
            self._refresh_vitals_async()
            prompt = str(act.get("prompt") or "")
            if prompt:
                self._finish_local_turn(prompt, reply, gen, is_error=not ok)
            else:
                self._update(notice=reply, noticeAt=time.time())

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True}

    def deny_pending(self) -> dict:
        with self.lock:
            act = self._pending_action
            self._pending_action = None
        if not act:
            return {"ok": False, "error": "no pending action"}
        self._update(notice=f"Cancelled: {act.get('label', 'action')}", noticeAt=time.time())
        return {"ok": True}

    def attach_screenshot(self) -> dict:
        path, err = jarvis_pc.capture_screenshot(self.state_dir)
        if err:
            self._update(notice=err, noticeAt=time.time())
            return {"ok": False, "error": err}
        with self.lock:
            self._attachments["screenshotPath"] = path
        self._update(notice="Screen attached to next prompt", noticeAt=time.time())
        return {"ok": True, "path": path}

    def attach_clipboard(self) -> dict:
        res, err = jarvis_pc.capture_clipboard(self.state_dir)
        if err or not res:
            self._update(notice=err or "Clipboard is empty", noticeAt=time.time())
            return {"ok": False, "error": err or "Clipboard is empty"}
        if res.get("type") == "files":
            added = res.get("files") or []
            with self.lock:
                cur = list(self._attachments.get("mediaFiles") or [])
                for f in added:
                    if not any(x.get("path") == f.get("path") for x in cur):
                        cur.append(f)
                self._attachments["mediaFiles"] = cur[-4:]
            lbl = added[0].get("label", "file") if added else "file"
            kind = added[0].get("kind", "file") if added else "file"
            self._update(notice=f"Attached {kind}: {lbl}", noticeAt=time.time())
            return {"ok": True, "type": "files", "count": len(added)}
        txt = str(res.get("text") or "")
        with self.lock:
            self._attachments["clipboard"] = txt
        self._update(notice=f"Clipboard attached ({len(txt)} chars)", noticeAt=time.time())
        return {"ok": True, "type": "text", "chars": len(txt)}

    def attach_file(self, path: str) -> dict:
        ent, err = jarvis_pc.make_media_entry(path)
        if err or not ent:
            self._update(notice=err or "File not found", noticeAt=time.time())
            return {"ok": False, "error": err or "File not found"}
        with self.lock:
            cur = list(self._attachments.get("mediaFiles") or [])
            if not any(x.get("path") == ent["path"] for x in cur):
                cur.append(ent)
            self._attachments["mediaFiles"] = cur[-4:]
        self._update(notice=f"Attached {ent['kind']}: {ent['label']}", noticeAt=time.time())
        return {"ok": True, "file": ent}

    def clear_attachments(self):
        with self.lock:
            self._attachments = {"screenshotPath": "", "clipboard": "", "mediaFiles": []}
        self._publish_state()

    def set_wake(self, mode: str) -> bool:
        with self.lock:
            cur = bool(self.state["wakeEnabled"])
            nxt = (not cur) if mode == "toggle" else (mode == "on")
            self.cfg["wakeEnabled"] = nxt
            save_config(self.cfg, self.conf_path)
        self._update(wakeEnabled=nxt)
        return nxt

    def set_tts(self, mode: str) -> bool:
        with self.lock:
            cur = bool(self.state["ttsEnabled"])
            nxt = (not cur) if mode == "toggle" else (mode == "on")
            self.cfg["ttsEnabled"] = nxt
            save_config(self.cfg, self.conf_path)
            was_speaking = self.state.get("phase") == "speaking"
        if not nxt and was_speaking:
            self.stop_active(clear_queue=False)
        self._update(ttsEnabled=nxt)
        return nxt

    def set_speed_mode(self, mode: str) -> str:
        m = str(mode or "cycle").strip().lower()
        with self.lock:
            cur = str(self.state.get("speedMode") or "balanced")
            if m in ("cycle", "toggle", ""):
                idx = SPEED_MODES.index(cur) if cur in SPEED_MODES else 1
                nxt = SPEED_MODES[(idx + 1) % len(SPEED_MODES)]
            elif m in SPEED_MODES:
                nxt = m
            else:
                nxt = cur
            self.cfg["speedMode"] = nxt
            save_config(self.cfg, self.conf_path)
        self._update(speedMode=nxt)
        return nxt

    def set_safe_mode(self, mode: str) -> bool:
        with self.lock:
            cur = bool(self.state.get("safeMode", False))
            nxt = (not cur) if mode == "toggle" else (mode == "on")
            self.cfg["safeMode"] = nxt
            save_config(self.cfg, self.conf_path)
        self._update(safeMode=nxt)
        return nxt

    def set_context_enabled(self, mode: str) -> bool:
        with self.lock:
            cur = bool(self.state.get("contextEnabled", True))
            nxt = (not cur) if mode == "toggle" else (mode == "on")
            self.cfg["contextEnabled"] = nxt
            save_config(self.cfg, self.conf_path)
        self._update(contextEnabled=nxt)
        return nxt

    def reset_thread(self):
        """Archive the active thread (if any) and start a clean new chat."""
        self.stop_active()
        self._archive_active_thread()
        self._last_thread_at = 0.0
        with self.lock:
            self._pending_action = None
            self._attachments = {"screenshotPath": "", "clipboard": "", "mediaFiles": []}
        self._update(
            phase="idle",
            threadId="",
            conversationId="",
            prompt="",
            reply="",
            streamingReply="",
            history=[],
            statusLine="",
            toolSteps=[],
            error="",
            notice="",
            noticeAt=0.0,
            turnCount=0,
            lastThreadAt=0.0,
            level=0.0,
        )

    def load_thread(self, thread_id: str) -> bool:
        """Switch Jarvis Mini to a saved thread so the user can review or continue it."""
        tid = str(thread_id or "").strip()
        if not tid:
            return False
        self.stop_active()
        with self.lock:
            cur_id = str(self.state.get("threadId") or "")
            target = next((t for t in self.saved_threads if t["id"] == tid), None)
        if target is None:
            return False
        if cur_id and cur_id != tid:
            self._archive_active_thread()

        msgs = normalize_messages(target.get("messages") or [])
        last_user = next((m["text"] for m in reversed(msgs) if m["role"] == "user"), "")
        last_reply = next((m["text"] for m in reversed(msgs) if m["role"] == "assistant"), "")
        last_msg = msgs[-1] if msgs else None
        next_phase = "idle"
        next_err = ""
        if last_msg is not None:
            next_phase = "error" if last_msg["role"] == "error" else "reply"
            next_err = last_msg["text"] if last_msg["role"] == "error" else ""

        now = time.time()
        self._last_thread_at = now
        self._update(
            phase=next_phase,
            threadId=target["id"],
            conversationId=str(target.get("conversationId") or ""),
            history=msgs,
            turnCount=count_completed_turns(msgs),
            prompt=last_user,
            reply=last_reply,
            streamingReply="",
            statusLine="",
            toolSteps=[],
            error=next_err,
            notice="",
            noticeAt=0.0,
            lastThreadAt=now,
            level=0.0,
        )
        return True

    def delete_thread(self, thread_id: str) -> bool:
        """Delete a thread from saved history (and reset if it is currently active)."""
        tid = str(thread_id or "").strip()
        if not tid:
            return False
        with self.lock:
            before = len(self.saved_threads)
            self.saved_threads = [t for t in self.saved_threads if t["id"] != tid]
            removed = len(self.saved_threads) != before
            was_active = self.state.get("threadId") == tid
        if not removed and not was_active:
            return False
        self._persist_saved_threads()
        if was_active:
            self.stop_active()
            self._last_thread_at = 0.0
            self._update(
                phase="idle",
                threadId="",
                conversationId="",
                prompt="",
                reply="",
                streamingReply="",
                history=[],
                statusLine="",
                toolSteps=[],
                error="",
                notice="",
                noticeAt=0.0,
                turnCount=0,
                lastThreadAt=0.0,
                level=0.0,
            )
        else:
            self._publish_state()
        return True

    def clear_all_history(self):
        """Wipe both the active thread and all saved threads."""
        self.stop_active()
        with self.lock:
            self.saved_threads = []
        self._persist_saved_threads()
        self._last_thread_at = 0.0
        self._update(
            phase="idle",
            threadId="",
            conversationId="",
            prompt="",
            reply="",
            streamingReply="",
            history=[],
            statusLine="",
            toolSteps=[],
            error="",
            notice="",
            noticeAt=0.0,
            turnCount=0,
            lastThreadAt=0.0,
            level=0.0,
        )

    def refresh_vitals(self, emit_crash_toast: bool = False) -> dict:
        try:
            vitals = jarvis_pc.collect_vitals(include_crash=True)
        except Exception:
            return self.state.get("vitals") or {}
        sig = json.dumps({
            "gpu": vitals.get("gpu"),
            "rig": vitals.get("rig"),
            "audio": vitals.get("audio"),
            "sttOk": vitals.get("sttOk"),
            "warnings": vitals.get("warnings"),
        }, sort_keys=True)
        crash = vitals.get("recentCrash") or {}
        crash_key = str(crash.get("raw") or "")
        if emit_crash_toast and crash_key and crash_key != self._last_alerted_crash:
            self._last_alerted_crash = crash_key
            if shutil.which("omarchy-shell"):
                try:
                    subprocess.Popen(
                        [
                            "omarchy-shell", "dynamic-island", "toast",
                            "Crash detected",
                            f"{crash.get('summary', 'App')} crashed — open Jarvis to diagnose",
                            "✦",
                            "urgent",
                        ],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                except Exception:
                    pass
        if sig != self._last_vitals_sig:
            self._last_vitals_sig = sig
            self._update(vitals=vitals)
        else:
            with self.lock:
                self.state["vitals"] = vitals
        return vitals

    def _refresh_vitals_async(self):
        threading.Thread(target=self.refresh_vitals, args=(False,), daemon=True).start()

    def _vitals_loop(self):
        """Background PC health & crash watcher (every 20s)."""
        # Seed baseline crash so we don't fire a stale toast on daemon startup.
        try:
            initial = self.refresh_vitals(emit_crash_toast=False)
            crash = initial.get("recentCrash") or {}
            if crash.get("raw"):
                self._last_alerted_crash = str(crash["raw"])
        except Exception:
            pass
        while not self.stop_event.wait(20.0):
            with self.lock:
                busy = self.state.get("phase") in ("listening", "speaking")
            if busy:
                continue
            self.refresh_vitals(emit_crash_toast=True)

    def _wake_loop(self):
        """Always-on CPU wake-word listener ('Hey Jarvis'), auto-gated during Discord/OBS mic use."""
        proc = None
        last_gate_check = 0.0
        buf = bytearray()
        init_backoff = 5.0

        def close_proc():
            nonlocal proc, buf
            buf.clear()
            terminate_proc(proc, timeout=1.0)
            proc = None

        while not self.stop_event.is_set():
            with self.lock:
                enabled = bool(self.state["wakeEnabled"])
                phase = self.state["phase"]

            busy = phase in ("listening", "transcribing", "thinking", "speaking")
            now = time.time()

            if not enabled or busy:
                close_proc()
                if not enabled and self.state.get("wakeGated"):
                    self._update(wakeGated=False, wakeGateReason="")
                time.sleep(0.25)
                continue

            if now - last_gate_check >= 2.0:
                last_gate_check = now
                blocker = active_external_mic_app()
                gated = bool(blocker)
                if gated != self.state.get("wakeGated") or blocker != self.state.get("wakeGateReason"):
                    self._update(wakeGated=gated, wakeGateReason=blocker)

            if self.state.get("wakeGated"):
                close_proc()
                time.sleep(0.4)
                continue

            model = self._load_wake_model()
            if model is None:
                self.stop_event.wait(init_backoff)
                init_backoff = min(300.0, init_backoff * 2.0)
                continue
            init_backoff = 5.0

            if proc is None or proc.poll() is not None:
                try:
                    proc = subprocess.Popen(
                        self._pw_record_cmd("-", fmt="raw"),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                    )
                    buf.clear()
                    model.reset()
                except Exception as e:
                    sys.stderr.write(f"Wake pw-record failed: {e}\n")
                    time.sleep(2.0)
                    continue

            fd = proc.stdout.fileno()
            rlist, _, _ = select.select([fd], [], [], 0.25)
            if not rlist:
                continue
            chunk = os.read(fd, CHUNK_BYTES)
            if not chunk:
                close_proc()
                time.sleep(0.5)
                continue
            buf.extend(chunk)
            while len(buf) >= CHUNK_BYTES:
                frame = bytes(buf[:CHUNK_BYTES])
                del buf[:CHUNK_BYTES]
                pcm = np.frombuffer(frame, dtype=np.int16)
                scores = model.predict(pcm)
                best = max(scores.values()) if scores else 0.0
                if best >= float(self.cfg.get("wakeThreshold", 0.55)) and time.time() >= self._wake_cooldown_until:
                    self._wake_cooldown_until = time.time() + 3.0
                    close_proc()
                    self.trigger_listen(from_wake=True)
                    break

        close_proc()

    def handle_command(self, raw: str) -> dict:
        try:
            req = json.loads(raw)
            if not isinstance(req, dict):
                req = {"cmd": str(raw).strip()}
        except Exception:
            req = {"cmd": str(raw).strip()}
        cmd = str(req.get("cmd") or "").strip().lower()
        arg = req.get("arg")
        if cmd == "listen":
            self.trigger_listen(from_wake=False)
            return {"ok": True, "phase": self.state["phase"]}
        if cmd in ("ask", "interrupt"):
            return self.trigger_ask(str(arg or ""), force_interrupt=(cmd == "interrupt"))
        if cmd == "stop":
            with self.lock:
                was_thinking = self.state["phase"] in ("thinking", "transcribing")
            self.stop_active(notice="Cancelled" if was_thinking else "", clear_queue=True)
            return {"ok": True}
        if cmd == "clear-queue":
            with self.lock:
                self._prompt_queue.clear()
            self._publish_state()
            return {"ok": True}
        if cmd == "reset":
            self.reset_thread()
            return {"ok": True}
        if cmd == "wake":
            val = self.set_wake(str(arg or "toggle"))
            return {"ok": True, "wakeEnabled": val}
        if cmd == "tts":
            val = self.set_tts(str(arg or "toggle"))
            return {"ok": True, "ttsEnabled": val}
        if cmd == "mode":
            val = self.set_speed_mode(str(arg or "cycle"))
            return {"ok": True, "speedMode": val}
        if cmd == "safe":
            val = self.set_safe_mode(str(arg or "toggle"))
            return {"ok": True, "safeMode": val}
        if cmd == "context":
            val = self.set_context_enabled(str(arg or "toggle"))
            return {"ok": True, "contextEnabled": val}
        if cmd in ("replay", "speak"):
            ok = self.trigger_replay(str(arg or ""))
            return {"ok": ok} if ok else {"ok": False, "error": "nothing to replay"}
        if cmd == "attach-screen":
            return self.attach_screenshot()
        if cmd == "attach-clipboard":
            return self.attach_clipboard()
        if cmd == "attach-file":
            return self.attach_file(str(arg or ""))
        if cmd == "clear-attachments":
            self.clear_attachments()
            return {"ok": True}
        if cmd == "quick":
            return self.trigger_quick(str(arg or ""))
        if cmd == "confirm":
            return self.confirm_pending()
        if cmd == "deny":
            return self.deny_pending()
        if cmd == "vitals":
            return {"ok": True, "vitals": self.refresh_vitals(emit_crash_toast=False)}
        if cmd == "status":
            with self.lock:
                return {"ok": True, "state": dict(self.state)}
        if cmd == "history":
            with self.lock:
                return {
                    "ok": True,
                    "threadId": self.state.get("threadId", ""),
                    "conversationId": self.state.get("conversationId", ""),
                    "turnCount": self.state.get("turnCount", 0),
                    "history": list(self.state.get("history") or []),
                }
        if cmd == "threads":
            with self.lock:
                return {
                    "ok": True,
                    "activeThreadId": self.state.get("threadId", ""),
                    "threads": list(self.state.get("threads") or []),
                }
        if cmd == "load":
            ok = self.load_thread(str(arg or ""))
            if not ok:
                return {"ok": False, "error": "thread not found"}
            return {"ok": True, "threadId": self.state.get("threadId", "")}
        if cmd == "delete-thread":
            ok = self.delete_thread(str(arg or ""))
            if not ok:
                return {"ok": False, "error": "thread not found"}
            return {"ok": True}
        if cmd == "clear-history":
            self.clear_all_history()
            return {"ok": True}
        if cmd == "ping":
            return {"ok": True}
        return {"ok": False, "error": f"unknown command: {cmd}"}

    def serve(self):
        if os.path.exists(self.sock_path):
            try:
                os.unlink(self.sock_path)
            except OSError:
                pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.sock_path)
        os.chmod(self.sock_path, 0o600)
        srv.listen(16)
        srv.settimeout(0.5)

        threading.Thread(target=self._wake_loop, daemon=True).start()
        threading.Thread(target=self._vitals_loop, daemon=True).start()
        # Pre-warm TTS and Silero VAD models in background so first turn is instant.
        threading.Thread(target=self._load_tts, daemon=True).start()
        threading.Thread(target=self._load_vad, daemon=True).start()

        def _sig(_signum, _frame):
            self.stop_event.set()

        signal.signal(signal.SIGINT, _sig)
        signal.signal(signal.SIGTERM, _sig)

        try:
            while not self.stop_event.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    conn.settimeout(2.0)
                    try:
                        data = read_socket_request(conn)
                        resp = self.handle_command(data)
                        conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                    except Exception as e:
                        try:
                            conn.sendall((json.dumps({"ok": False, "error": str(e)}) + "\n").encode("utf-8"))
                        except Exception:
                            pass
        finally:
            self.stop_active()
            self._archive_active_thread()
            srv.close()
            try:
                os.unlink(self.sock_path)
            except OSError:
                pass


if __name__ == "__main__":
    JarvisDaemon().serve()
