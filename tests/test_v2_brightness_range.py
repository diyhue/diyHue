"""The v2 `dimming.brightness` is a 0-100 percentage, even when v1 `bri` is 255.

Run with: PYTHONPATH=BridgeEmulator python -m unittest discover -s tests -v
"""

from pathlib import Path
import json
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

# Same stub the other tests use: never load a bridge config or parse CLI args.
if not isinstance(sys.modules.get("configManager"), SimpleNamespace):
    sys.modules["configManager"] = SimpleNamespace(bridgeConfig=SimpleNamespace(
        yaml_config={}, mark_dirty=Mock(), save_config=Mock()))

import logManager  # noqa: E402
logManager.logger.configure_logger("CRITICAL")
from HueObjects import v1StateToV2  # noqa: E402
from HueObjects.Light import Light  # noqa: E402
from HueObjects.Scene import Scene  # noqa: E402
from services import mqtt  # noqa: E402


def make_light(bri):
    light = Light({"name": "Lamp", "modelid": "LWB010", "id_v1": "1"})
    light.state["bri"] = bri
    return light


class _SceneLight:
    # Scene keeps light states in a WeakKeyDictionary, so the key must be weakref-able.
    id_v2 = "light-id"


def scene_brightness(bri):
    scene = Scene({"name": "Scene", "id_v1": "1", "owner": "user"})
    target = _SceneLight()
    scene.lightstates[target] = {"on": True, "bri": bri}
    return scene.getV2Api()["actions"][0]["action"]["dimming"]["brightness"]


class LightBrightnessTests(unittest.TestCase):
    def test_bri_255_is_capped_at_100_percent(self):
        self.assertEqual(make_light(255).getV2Api()["dimming"]["brightness"], 100)

    def test_bri_254_is_100_percent(self):
        self.assertEqual(make_light(254).getV2Api()["dimming"]["brightness"], 100.0)

    def test_mid_range_is_unchanged(self):
        self.assertAlmostEqual(make_light(127).getV2Api()["dimming"]["brightness"], 50, delta=0.1)


class SceneBrightnessTests(unittest.TestCase):
    def test_bri_255_is_capped_at_100_percent(self):
        self.assertEqual(scene_brightness(255), 100)

    def test_mid_range_is_unchanged(self):
        self.assertAlmostEqual(scene_brightness(127), 50, delta=0.1)


class StreamEventBrightnessTests(unittest.TestCase):
    def test_bri_255_is_capped_at_100_percent(self):
        self.assertEqual(v1StateToV2({"bri": 255})["dimming"]["brightness"], 100)

    def test_mid_range_is_unchanged(self):
        self.assertAlmostEqual(v1StateToV2({"bri": 127})["dimming"]["brightness"], 50, delta=0.1)


class MqttLightBrightnessTests(unittest.TestCase):
    def test_bri_255_in_the_event_stream_is_capped_at_100_percent(self):
        light = Mock()
        light.getObjectPath.return_value = {"resource": "lights"}
        light.state = {}
        topic = mqtt.getBaseTopic() + "/lamp"
        msg = SimpleNamespace(topic=topic, payload=json.dumps({"state": "ON", "brightness": 255}).encode())
        config = {"config": {"mqtt": {"enabled": True}}}
        with patch.object(mqtt, "bridgeConfig", config), \
                patch.object(mqtt, "devices_ids", {"lamp": lambda: light}, create=True), \
                patch.object(mqtt, "streamGroupEvent", Mock()):
            mqtt.on_message(None, None, msg)
        v2State = light.genStreamEvent.call_args_list[-1].args[0]
        self.assertEqual(v2State["dimming"]["brightness"], 100)


if __name__ == "__main__":
    unittest.main()
