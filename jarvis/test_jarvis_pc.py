#!/usr/bin/env python3
"""Unit tests for the PC-control helpers that check optional hardware."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jarvis_pc  # noqa: E402


class OptionalHardwareTests(unittest.TestCase):
    def setUp(self):
        self._saved = (jarvis_pc.ASOUND_CARDS, jarvis_pc.STORAGE_MOUNT, jarvis_pc.ELGATO_RESET, jarvis_pc.RIG_SCRIPT)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def tearDown(self):
        (jarvis_pc.ASOUND_CARDS, jarvis_pc.STORAGE_MOUNT, jarvis_pc.ELGATO_RESET,
         jarvis_pc.RIG_SCRIPT) = self._saved

    def write_cards(self, text):
        path = os.path.join(self.tmp.name, "cards")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        jarvis_pc.ASOUND_CARDS = path

    def test_wave3_detected_from_alsa_cards(self):
        self.write_cards(" 0 [PCH]: HDA-Intel - HDA Intel PCH\n 1 [Wave3]: USB-Audio - Elgato Wave:3\n")
        self.assertTrue(jarvis_pc.wave3_present())

    def test_wave3_absent_on_other_pcs(self):
        self.write_cards(" 0 [PCH]: HDA-Intel - HDA Intel PCH\n")
        self.assertFalse(jarvis_pc.wave3_present())

    def test_wave3_absent_when_alsa_file_missing(self):
        jarvis_pc.ASOUND_CARDS = os.path.join(self.tmp.name, "no-such-file")
        self.assertFalse(jarvis_pc.wave3_present())

    def test_storage_check_needs_the_mount_dir(self):
        jarvis_pc.STORAGE_MOUNT = os.path.join(self.tmp.name, "missing")
        self.assertFalse(jarvis_pc.storage_present())
        jarvis_pc.STORAGE_MOUNT = self.tmp.name
        self.assertTrue(jarvis_pc.storage_present())

    def test_fix_wave3_is_a_plain_reply_when_not_set_up(self):
        self.write_cards(" 0 [PCH]: HDA-Intel - HDA Intel PCH\n")
        jarvis_pc.ELGATO_RESET = os.path.join(self.tmp.name, "reset.sh")
        result = jarvis_pc.resolve_quick_action("fix-wave3")
        self.assertEqual(result["kind"], "reply")
        self.assertIn("not set up", result["reply"])

    def test_sunshine_is_a_plain_reply_without_rig_plugin(self):
        jarvis_pc.RIG_SCRIPT = os.path.join(self.tmp.name, "rig-state.py")
        result = jarvis_pc.resolve_quick_action("sunshine")
        self.assertEqual(result["kind"], "reply")
        self.assertIn("rig plugin", result["reply"])


if __name__ == "__main__":
    unittest.main()
