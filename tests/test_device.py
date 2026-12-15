"""Unit tests for cornerstone-device multi-device profile recommendations."""
import importlib.machinery
import importlib.util
import os
import unittest


HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEVICE_PATH = os.path.join(HERE, "bin", "cornerstone-device")
loader = importlib.machinery.SourceFileLoader("cornerstone_device", DEVICE_PATH)
spec = importlib.util.spec_from_loader("cornerstone_device", loader)
dev = importlib.util.module_from_spec(spec)
loader.exec_module(dev)


class DeviceProfileTests(unittest.TestCase):
    def test_apple_silicon_macbook_recommendation(self):
        profile = {
            "hostname": "omarchy",
            "arch": "aarch64",
            "model": "Mac17,5",
            "chassis": "laptop",
            "isAppleSilicon": True,
            "gpu": {"vendor": "apple", "model": "Apple Silicon (agx-t8140)", "backend": "unified", "hasDiscreteVram": False, "unified": True, "vramTotalMb": 0},
            "monitors": {"count": 1, "primary": "eDP-1", "maxLogicalWidth": 1505, "isCompact": True},
            "capture": {"backend": "wf-recorder", "replayBufferSupported": False},
            "browsers": [{"id": "google-chrome"}],
            "projectRoots": ["/home/u/Projects", "/home/u/Work"],
            "hardware": {"battery": True, "wave3": False, "storageMount": False},
            "services": {"lanMouse": True, "sunshine": False, "onedrive": False, "localStt": False, "jarvis": False, "hq": False, "clips": False, "powerProfiles": True},
        }
        rec = dev.recommend(profile)
        self.assertEqual(rec["barMode"], "compact")
        self.assertEqual(rec["dictationEngine"], "mistral")
        self.assertIn("cornerstone.rig", rec["enabledPlugins"])
        self.assertIn("cornerstone.gpu", rec["disabledPlugins"])
        self.assertIn("cornerstone.hq", rec["disabledPlugins"])
        self.assertNotIn("gpu", rec["statsTabs"].split(","))

    def test_amd_desktop_rig_recommendation(self):
        profile = {
            "hostname": "rig",
            "arch": "x86_64",
            "model": "Custom Desktop",
            "chassis": "desktop",
            "isAppleSilicon": False,
            "gpu": {"vendor": "amd", "model": "AMD GPU", "backend": "amd", "hasDiscreteVram": True, "unified": False, "vramTotalMb": 20480},
            "monitors": {"count": 2, "primary": "DP-1", "maxLogicalWidth": 2560, "isCompact": False},
            "capture": {"backend": "gpu-screen-recorder", "replayBufferSupported": True},
            "browsers": [{"id": "google-chrome"}],
            "projectRoots": ["/home/u/Projects"],
            "hardware": {"battery": False, "wave3": True, "storageMount": True},
            "services": {"lanMouse": True, "sunshine": True, "onedrive": True, "localStt": True, "jarvis": True, "hq": True, "clips": True, "powerProfiles": False},
        }
        rec = dev.recommend(profile)
        self.assertEqual(rec["barMode"], "full")
        self.assertEqual(rec["dictationEngine"], "qwen")
        self.assertIn("cornerstone.gpu", rec["enabledPlugins"])
        self.assertIn("cornerstone.hq", rec["enabledPlugins"])
        self.assertEqual(rec["disabledPlugins"], [])
        self.assertIn("gpu", rec["statsTabs"].split(","))

    def test_nvidia_laptop_recommendation(self):
        profile = {
            "hostname": "thinkpad",
            "arch": "x86_64",
            "model": "ThinkPad P1",
            "chassis": "laptop",
            "isAppleSilicon": False,
            "gpu": {"vendor": "nvidia", "model": "RTX 4070", "backend": "nvidia", "hasDiscreteVram": True, "unified": False, "vramTotalMb": 8192},
            "monitors": {"count": 1, "primary": "eDP-1", "maxLogicalWidth": 1920, "isCompact": False},
            "capture": {"backend": "gpu-screen-recorder", "replayBufferSupported": False},
            "browsers": [{"id": "brave"}],
            "projectRoots": ["/home/u/Code"],
            "hardware": {"battery": True, "wave3": False, "storageMount": False},
            "services": {"lanMouse": False, "sunshine": False, "onedrive": False, "localStt": False, "jarvis": False, "hq": False, "clips": False, "powerProfiles": True},
        }
        rec = dev.recommend(profile)
        self.assertEqual(rec["barMode"], "compact")
        self.assertIn("cornerstone.gpu", rec["enabledPlugins"])
        self.assertIn("cornerstone.hq", rec["disabledPlugins"])
        self.assertIn("gpu", rec["statsTabs"].split(","))


class ReadinessTests(unittest.TestCase):
    """What a stranger sees: ready, needs, or optional, with the package to install."""

    def run_with(self, present):
        from unittest import mock

        def fake_which(cmd):
            return f"/usr/bin/{cmd}" if cmd in present else None

        with mock.patch.object(dev.shutil, "which", side_effect=fake_which), \
                mock.patch.object(dev, "JARVIS_PYTHON", "/nonexistent/python"):
            return {item["id"]: item for item in dev.check_readiness({"browsers": []})}

    def test_everything_present_is_ready(self):
        present = {"wl-copy", "wtype", "pw-record", "jq", "curl", "hyprctl", "notify-send",
                   "gpu-screen-recorder", "tailscale"}
        items = self.run_with(present)
        self.assertEqual(items["dictation"]["status"], "ready")
        self.assertEqual(items["capture"]["status"], "ready")
        self.assertEqual(items["android"]["status"], "ready")

    def test_missing_dictation_tool_names_its_package(self):
        present = {"wl-copy", "pw-record", "jq", "curl", "hyprctl", "notify-send"}
        items = self.run_with(present)
        self.assertEqual(items["dictation"]["status"], "needs")
        self.assertEqual(items["dictation"]["missing"], ["wtype (package wtype)"])

    def test_screen_recording_needs_one_of_two(self):
        items = self.run_with({"wf-recorder"})
        self.assertEqual(items["capture"]["status"], "ready")
        items = self.run_with(set())
        self.assertEqual(items["capture"]["status"], "needs")
        self.assertIn("gpu-screen-recorder or wf-recorder", items["capture"]["hint"].replace("install one of: ", ""))

    def test_android_bridge_is_optional_not_an_error(self):
        items = self.run_with({"wl-copy", "wtype", "pw-record", "jq", "curl", "hyprctl", "notify-send"})
        self.assertEqual(items["android"]["status"], "optional")

    def test_jarvis_and_muse_are_optional_when_absent(self):
        items = self.run_with(set())
        self.assertEqual(items["jarvis"]["status"], "optional")
        self.assertEqual(items["muse"]["status"], "optional")

    def test_report_text_lists_missing_items(self):
        text = dev.format_readiness(self.run_with({"jq"}).values())
        self.assertIn("What works on this PC:", text)
        self.assertIn("NEEDS", text)
        self.assertIn("wtype (package wtype)", text)

if __name__ == "__main__":
    unittest.main()
