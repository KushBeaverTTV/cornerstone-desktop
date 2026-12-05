#!/usr/bin/env python3
"""Unit tests for Cornerstone Jarvis daemon (jarvisd.py)."""
import json
import os
import tempfile
import time
import unittest
from unittest import mock

import jarvisd


class JarvisDaemonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = os.path.join(self.tmp.name, "state")
        self.conf_dir = os.path.join(self.tmp.name, "conf")
        self.data_dir = os.path.join(self.tmp.name, "data")
        os.makedirs(self.state_dir, exist_ok=True)
        os.makedirs(self.conf_dir, exist_ok=True)
        os.makedirs(self.data_dir, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def make_daemon(self):
        return jarvisd.JarvisDaemon(
            state_dir=self.state_dir,
            conf_dir=self.conf_dir,
            data_dir=self.data_dir,
            create_chimes=False,
        )

    def test_strip_for_speech_and_helpers(self):
        self.assertEqual(
            jarvisd.strip_for_speech("Check `foo.py` and [docs](https://example.com) **now**."),
            "Check foo.py and docs now.",
        )
        self.assertIn("shown the code", jarvisd.strip_for_speech("Here:\n```py\nx=1\n```"))
        self.assertEqual(jarvisd.summarize_step({"step_type": "run_command"}), "Running command…")
        self.assertEqual(jarvisd.summarize_step({"step_type": "user_input"}), "")
        self.assertEqual(jarvisd.clip_title("  hello\n   world  ", 20), "hello world")
        self.assertTrue(jarvisd.clip_title("a" * 80, 20).endswith("…"))

    def test_legacy_restore_does_not_pair_stale_reply_when_thinking(self):
        now = time.time()
        with open(os.path.join(self.state_dir, "state.json"), "w", encoding="utf-8") as f:
            json.dump({
                "phase": "thinking",
                "conversationId": "conv-123",
                "prompt": "new unanswered question",
                "reply": "old reply from previous turn",
                "startedAt": now - 5,
                "updatedAt": now - 2,
                "turnCount": 4,
            }, f)

        d = self.make_daemon()
        self.assertEqual(len(d.state["history"]), 1)
        self.assertEqual(d.state["history"][0]["role"], "user")
        self.assertEqual(d.state["history"][0]["text"], "new unanswered question")
        self.assertEqual(d.state["reply"], "")
        self.assertEqual(d.state["turnCount"], 1)
        self.assertEqual(d.state["conversationId"], "conv-123")
        self.assertEqual(d.state["error"], "")

    def test_expired_restore_archives_old_thread_and_boots_clean(self):
        old_ts = time.time() - 7200
        with open(os.path.join(self.state_dir, "state.json"), "w", encoding="utf-8") as f:
            json.dump({
                "phase": "reply",
                "threadId": "t-old",
                "conversationId": "conv-old",
                "history": [
                    {"id": "m1", "role": "user", "text": "Old question", "ts": old_ts - 5},
                    {"id": "m2", "role": "assistant", "text": "Old answer", "ts": old_ts},
                ],
                "lastThreadAt": old_ts,
                "updatedAt": old_ts,
            }, f)

        d = self.make_daemon()
        self.assertEqual(d.state["phase"], "idle")
        self.assertEqual(d.state["history"], [])
        self.assertEqual(d.state["conversationId"], "")
        self.assertEqual(d.state["turnCount"], 0)
        # Archived safely so user can still restore it from Recent Chats.
        self.assertEqual(len(d.state["threads"]), 1)
        self.assertEqual(d.state["threads"][0]["id"], "t-old")
        self.assertEqual(d.state["threads"][0]["title"], "Old question")

        # Switching back restores full conversationId & history.
        res = d.handle_command(json.dumps({"cmd": "load", "arg": "t-old"}))
        self.assertTrue(res["ok"])
        self.assertEqual(d.state["phase"], "reply")
        self.assertEqual(d.state["conversationId"], "conv-old")
        self.assertEqual(len(d.state["history"]), 2)
        self.assertEqual(d.state["turnCount"], 1)

    def test_multi_turn_reset_archive_load_and_delete(self):
        d = self.make_daemon()
        d._append_history("user", "First thread Q1", ts=1700000001)
        d._append_history("assistant", "First thread A1", ts=1700000005)
        d._update(phase="reply", conversationId="cid-1", prompt="First thread Q1", reply="First thread A1")
        tid1 = d.state["threadId"]
        self.assertEqual(d.state["turnCount"], 1)

        # Reset archives thread 1 and starts clean.
        d.handle_command(json.dumps({"cmd": "reset"}))
        self.assertEqual(d.state["phase"], "idle")
        self.assertEqual(d.state["history"], [])
        self.assertEqual(d.state["threadId"], "")
        self.assertEqual(len(d.state["threads"]), 1)
        self.assertEqual(d.state["threads"][0]["id"], tid1)

        # Second thread
        d._append_history("user", "Second thread Q1", ts=1700000100)
        d._append_history("assistant", "Second thread A1", ts=1700000105)
        d._update(phase="reply", conversationId="cid-2", prompt="Second thread Q1", reply="Second thread A1")
        tid2 = d.state["threadId"]

        # Load thread 1 -> thread 2 is auto-archived too!
        self.assertTrue(d.load_thread(tid1))
        self.assertEqual(d.state["threadId"], tid1)
        self.assertEqual(d.state["conversationId"], "cid-1")
        self.assertEqual(len(d.state["threads"]), 2)
        thread_ids = [t["id"] for t in d.state["threads"]]
        self.assertIn(tid1, thread_ids)
        self.assertIn(tid2, thread_ids)

        # Delete active thread resets cleanly while keeping the other.
        self.assertTrue(d.delete_thread(tid1))
        self.assertEqual(d.state["phase"], "idle")
        self.assertEqual(d.state["history"], [])
        self.assertEqual([t["id"] for t in d.state["threads"]], [tid2])

        # Clear all history wipes everything.
        d.handle_command(json.dumps({"cmd": "clear-history"}))
        self.assertEqual(d.state["threads"], [])
        self.assertEqual(d.state["history"], [])

    def test_run_agent_stream_and_ttl_rollover(self):
        d = self.make_daemon()
        d.set_tts("off")

        class FakeProc:
            def __init__(self, lines, rc=0, err=""):
                self.stdout = iter(lines)
                self.stderr = mock.Mock(read=lambda: err)
                self._rc = rc

            def poll(self):
                return self._rc

            def wait(self, timeout=None):
                return self._rc

            def terminate(self):
                pass

            def kill(self):
                pass

        stream1 = [
            json.dumps({"event": "init", "conversation_id": "conv-a"}) + "\n",
            json.dumps({"event": "step_update", "step_update": {"step_type": "read_file"}}) + "\n",
            json.dumps({"event": "step_update", "step_update": {"text_delta": "Hello "}}) + "\n",
            json.dumps({"event": "step_update", "step_update": {"text_delta": "world."}}) + "\n",
            json.dumps({"event": "result", "result": {"conversation_id": "conv-a", "status": "SUCCESS", "response": "Hello world."}}) + "\n",
        ]
        with mock.patch("subprocess.Popen", return_value=FakeProc(stream1)):
            gen = d._bump_gen()
            d._run_agent("Hi Jarvis", gen)

        self.assertEqual(d.state["phase"], "reply")
        self.assertEqual(d.state["conversationId"], "conv-a")
        self.assertEqual(d.state["turnCount"], 1)
        self.assertEqual(len(d.state["history"]), 2)
        first_tid = d.state["threadId"]

        # Simulate TTL expiry: next prompt must archive old thread and start fresh.
        d._last_thread_at = time.time() - 9999
        stream2 = [
            json.dumps({"event": "init", "conversation_id": "conv-b"}) + "\n",
            json.dumps({"event": "result", "result": {"conversation_id": "conv-b", "status": "SUCCESS", "response": "Fresh start."}}) + "\n",
        ]
        with mock.patch("subprocess.Popen", return_value=FakeProc(stream2)):
            gen = d._bump_gen()
            d._run_agent("New topic", gen)

        self.assertEqual(d.state["conversationId"], "conv-b")
        self.assertNotEqual(d.state["threadId"], first_tid)
        self.assertEqual(len(d.state["history"]), 2)
        self.assertEqual(d.state["history"][0]["text"], "New topic")
        self.assertEqual(d.state["history"][1]["text"], "Fresh start.")
        self.assertEqual(len(d.state["threads"]), 2)

    def test_generation_guard_prevents_stale_worker_corruption(self):
        d = self.make_daemon()
        old_gen = d._bump_gen()
        new_gen = d._bump_gen()
        self.assertFalse(d._is_current_gen(old_gen))
        self.assertTrue(d._is_current_gen(new_gen))

        # Stale _run_agent call must be a complete no-op.
        d._run_agent("should be ignored", old_gen)
        self.assertEqual(d.state["history"], [])
        self.assertEqual(d.state["phase"], "idle")

    def test_history_bounded_to_max_messages(self):
        d = self.make_daemon()
        for i in range(jarvisd.MAX_HISTORY_MESSAGES + 15):
            d._append_history("user" if i % 2 == 0 else "assistant", f"msg {i}", ts=1700000000 + i)
        self.assertEqual(len(d.state["history"]), jarvisd.MAX_HISTORY_MESSAGES)
        self.assertEqual(d.state["history"][-1]["text"], f"msg {jarvisd.MAX_HISTORY_MESSAGES + 14}")

    def test_rich_summarize_step_and_sentence_splitter(self):
        self.assertEqual(
            jarvisd.summarize_step({
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {"parameters": {"toolSummary": "Install DeepSeek Harness"}},
            }),
            "Install DeepSeek Harness…",
        )
        self.assertEqual(
            jarvisd.summarize_step({
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {"parameters": {"CommandLine": "omarchy install ai cli dsh"}},
            }),
            "Managing packages…",
        )
        self.assertEqual(jarvisd.summarize_step({"step_type": "system_message"}), "")
        self.assertFalse(jarvisd.summarize_step({
            "step_type": "tool",
            "tool_name": "run_command",
            "tool_info": {"parameters": {"CommandLine": "echo " + ("x" * 80)}},
        }).endswith("……"))
        self.assertEqual(
            jarvisd.summarize_step({
                "step_type": "tool",
                "tool_name": "read_file",
                "tool_info": {"parameters": {"Path": "/tmp/jarvisd.py"}},
            }),
            "Reading jarvisd.py…",
        )
        sents, rem = jarvisd.split_speakable_sentences(
            "DeepSeek Harness is installed cleanly. Next I will check your plugins"
        )
        self.assertEqual(sents, ["DeepSeek Harness is installed cleanly."])
        self.assertEqual(rem, "Next I will check your plugins")
        # Open code fence must not split prematurely
        sents2, rem2 = jarvisd.split_speakable_sentences("Look:\n```py\nx = 1. y = 2.")
        self.assertEqual(sents2, [])
        self.assertIn("```py", rem2)

    def test_followup_queue_does_not_kill_active_turn(self):
        d = self.make_daemon()
        d._update(phase="thinking", statusLine="Running command…")
        res = d.trigger_ask("also check my GPU")
        self.assertTrue(res["ok"])
        self.assertTrue(res["queued"])
        self.assertEqual(d.state["queueCount"], 1)
        self.assertEqual(d.state["queuedPrompts"], ["also check my GPU"])
        self.assertEqual(d.state["phase"], "thinking")

        res2 = d.handle_command(json.dumps({"cmd": "clear-queue"}))
        self.assertTrue(res2["ok"])
        self.assertEqual(d.state["queueCount"], 0)

    def test_fast_path_router_and_safe_mode_gate(self):
        import jarvis_pc
        self.assertEqual(jarvis_pc.try_fast_path("/help")["kind"], "reply")
        self.assertEqual(jarvis_pc.try_fast_path("save a clip")["action"]["id"], "clip")
        self.assertEqual(jarvis_pc.try_fast_path("mute discord")["action"]["id"], "discord-mute")
        self.assertEqual(jarvis_pc.try_fast_path("set volume to 65%")["action"]["id"], "vol-65")
        self.assertEqual(
            jarvis_pc.try_fast_path("set a 5 minute timer for pizza")["action"]["argv"],
            ["omarchy-shell", "dynamic-island", "timer", "5m", "pizza"],
        )
        self.assertEqual(jarvis_pc.try_fast_path("explain quantum entanglement")["kind"], "none")

        # Safe mode must gate destructive fast-path actions behind pendingAction
        d = self.make_daemon()
        d.set_tts("off")
        d.set_safe_mode("on")
        gen = d._bump_gen()
        d._run_agent("/fix-audio", gen)
        self.assertIsNotNone(d.state["pendingAction"])
        self.assertEqual(d.state["pendingAction"]["id"], "fix-audio")
        res_deny = d.handle_command(json.dumps({"cmd": "deny"}))
        self.assertTrue(res_deny["ok"])
        self.assertIsNone(d.state["pendingAction"])

    def test_speed_mode_and_pc_context_builder(self):
        import jarvis_pc
        d = self.make_daemon()
        self.assertEqual(d.set_speed_mode("fast"), "fast")
        self.assertEqual(d.set_speed_mode("cycle"), "balanced")
        self.assertEqual(d.set_speed_mode("cycle"), "deep")
        self.assertEqual(d.set_speed_mode("cycle"), "fast")

        ctx = jarvis_pc.build_pc_context(
            {
                "window": {"class": "steam", "title": "NBA 2K", "workspace": "2"},
                "gpu": {"usedGb": 12.4, "totalGb": 20.0, "vramPct": 62, "busyPct": 88, "tempC": 68},
                "audio": {"volumePct": 70, "muted": False},
                "warnings": ["Wave:3 USB needs reset"],
            },
            {"clipboard": "error: vkCreateSwapchain failed"},
        )
        self.assertIn("Focused window: steam — NBA 2K [ws 2]", ctx)
        self.assertIn("GPU: 12.4/20.0 GB VRAM (62%)", ctx)
        self.assertIn("Wave:3 USB needs reset", ctx)
        self.assertIn("vkCreateSwapchain failed", ctx)

    def test_memory_rituals_and_extended_pc_commands(self):
        import jarvis_pc
        mem_path = os.path.join(self.conf_dir, "memory.json")
        r1 = jarvis_pc.try_fast_path("/remember Prefer Corsair HS80 for gaming", memory_path=mem_path)
        self.assertEqual(r1["kind"], "reply")
        self.assertIn("Remembered", r1["reply"])
        r2 = jarvis_pc.try_fast_path("/memory", memory_path=mem_path)
        self.assertIn("Prefer Corsair HS80 for gaming", r2["reply"])
        self.assertIn("[User Memory]", jarvis_pc.format_memory_context(mem_path))
        r3 = jarvis_pc.try_fast_path("/forget 1", memory_path=mem_path)
        self.assertIn("Forgot", r3["reply"])
        self.assertEqual(jarvis_pc.load_memory(mem_path), [])

        # Rituals, audio output switcher, workspace switcher
        self.assertEqual(jarvis_pc.try_fast_path("/gaming")["action"]["id"], "gaming")
        self.assertEqual(jarvis_pc.try_fast_path("stream prep")["action"]["id"], "stream")
        self.assertEqual(jarvis_pc.try_fast_path("/focus")["action"]["id"], "focus")
        self.assertTrue(jarvis_pc.try_fast_path("/recover")["action"]["destructive"])
        self.assertEqual(jarvis_pc.try_fast_path("switch to headphones")["action"]["id"], "audio-output")
        self.assertEqual(jarvis_pc.try_fast_path("/ws 3")["action"]["id"], "ws-3")
        self.assertEqual(jarvis_pc.try_fast_path("/next")["action"]["id"], "media-next")
        self.assertEqual(jarvis_pc.try_fast_path("pause music")["action"]["id"], "media-pause")

        # Multi-media file classification & context injection
        self.assertEqual(jarvis_pc.classify_media_file("clip.mp4"), "video")
        self.assertEqual(jarvis_pc.classify_media_file("voice.wav"), "audio")
        self.assertEqual(jarvis_pc.classify_media_file("doc.pdf"), "pdf")
        self.assertEqual(jarvis_pc.classify_media_file("shot.png"), "image")
        self.assertEqual(jarvis_pc.classify_media_file("notes.md"), "file")

        # Google Messages integration
        self.assertEqual(jarvis_pc.try_fast_path("/messages")["action"]["id"], "messages")
        self.assertEqual(jarvis_pc.try_fast_path("/text On my way")["action"]["id"], "messages-draft")
        fake_inbox = os.path.join(self.state_dir, "inbox.json")
        with open(fake_inbox, "w", encoding="utf-8") as f:
            json.dump([
                {"app": "google-chrome", "summary": "Mom (Google Messages)", "body": "Dinner at 7?", "time": 1},
                {"app": "discord", "summary": "General", "body": "yo", "time": 2},
            ], f)
        msgs = jarvis_pc.get_recent_messages(fake_inbox)
        self.assertEqual(len(msgs), 1)
        self.assertIn("Dinner at 7?", jarvis_pc.format_recent_messages_reply(fake_inbox))


if __name__ == "__main__":
    unittest.main()
