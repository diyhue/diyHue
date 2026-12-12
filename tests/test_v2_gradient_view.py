"""CLIP v2 view of a gradient light must not fail on what the light happens to store.

Run with: PYTHONPATH=BridgeEmulator:tests python -m unittest test_v2_gradient_view
"""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

if not isinstance(sys.modules.get("configManager"), SimpleNamespace):
    sys.modules["configManager"] = SimpleNamespace(bridgeConfig=SimpleNamespace(
        yaml_config={}, mark_dirty=Mock(), save_config=Mock()))

import logManager  # noqa: E402
logManager.logger.configure_logger("CRITICAL")
from HueObjects.Light import Light  # noqa: E402
from lights import discover  # noqa: E402

GRADIENT_MODELS = ["LCX002", "915005987201", "LCX004", "LCX006"]


class _GroupZero:
    id_v2 = "group-zero"

    def add_light(self, light):
        return None

    def groupZeroStream(self, rooms, lights):
        return None


class GradientViewTests(unittest.TestCase):
    def setUp(self):
        self.config = {"lights": {}, "groups": {"0": _GroupZero()}}
        p = patch.object(discover, "bridgeConfig", self.config)
        p.start()
        self.addCleanup(p.stop)

    def light(self, modelid, protocol_cfg=None):
        light_id = discover.addNewLight(modelid, "Strip", "dummy", protocol_cfg or {"ip": "a"})
        return self.config["lights"][light_id]

    def test_light_without_points_capable_has_a_v2_view(self):
        # e.g. a gradient strip found by MQTT discovery: nothing stores points_capable
        for modelid in GRADIENT_MODELS:
            with self.subTest(modelid=modelid):
                light = self.light(modelid)
                self.assertNotIn("points_capable", light.protocol_cfg)
                self.assertEqual(light.getV2Api()["gradient"], {"points": [], "points_capable": 5})

    def test_stored_points_capable_is_reported(self):
        light = self.light("LCX004", {"ip": "a", "points_capable": 7})
        self.assertEqual(light.getV2Api()["gradient"]["points_capable"], 7)

    def test_points_are_passed_through(self):
        light = self.light("LCX002")
        points = [{"color": {"xy": {"x": 0.1, "y": 0.2}}}, {"color": {"xy": {"x": 0.3, "y": 0.4}}}]
        light.state["gradient"] = {"points": points}
        self.assertEqual(light.getV2Api()["gradient"]["points"], points)

    def test_gradient_stored_as_a_list_of_xy_pairs(self):
        light = self.light("LCX002")
        light.state["gradient"] = [[0.1, 0.2], (0.3, 0.4), "junk", [0.5]]
        self.assertEqual(light.getV2Api()["gradient"]["points"], [
            {"color": {"xy": {"x": 0.1, "y": 0.2}}}, {"color": {"xy": {"x": 0.3, "y": 0.4}}}])

    def test_missing_or_broken_gradient_gives_no_points(self):
        light = self.light("LCX002")
        for stored in (None, "x", {}):
            with self.subTest(stored=stored):
                light.state["gradient"] = stored
                self.assertEqual(light.getV2Api()["gradient"]["points"], [])
        del light.state["gradient"]
        self.assertEqual(light.getV2Api()["gradient"]["points"], [])


if __name__ == "__main__":
    unittest.main()
