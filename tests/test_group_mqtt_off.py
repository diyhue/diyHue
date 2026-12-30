"""MQTT lights are turned off by a scene or a group action that also has a brightness.

Run with: PYTHONPATH=BridgeEmulator python -m unittest discover -s tests -v
"""

import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import weakref

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

# Same stub the other tests use: never load a bridge config or parse CLI args.
if not isinstance(sys.modules.get("configManager"), SimpleNamespace):
    sys.modules["configManager"] = SimpleNamespace(bridgeConfig=SimpleNamespace(
        yaml_config={}, mark_dirty=Mock(), save_config=Mock()))

import logManager  # noqa: E402
logManager.logger.configure_logger("CRITICAL")
from HueObjects.Group import Group  # noqa: E402
from HueObjects.Light import Light  # noqa: E402
from HueObjects.Scene import Scene  # noqa: E402
from lights.protocols import mqtt  # noqa: E402

BROKER = {"mqttServer": "192.0.2.1", "mqttPort": 1883, "mqttUser": "", "mqttPassword": ""}


def make_light(id_v1, on):
    light = Light({"name": "Lamp " + id_v1, "modelid": "LCT015", "id_v1": id_v1, "protocol": "mqtt",
                   "protocol_cfg": {"ip": "mqtt", "command_topic": "lamp" + id_v1}})
    light.state.update({"on": on, "bri": 100, "ct": 300, "colormode": "ct"})
    return light


class GroupMqttOffTests(unittest.TestCase):
    def setUp(self):
        stub = SimpleNamespace(yaml_config={"config": {"mqtt": BROKER}}, mark_dirty=Mock())
        for patcher in (patch.object(sys.modules["configManager"], "bridgeConfig", stub),
                        patch.object(mqtt.publish, "multiple")):
            self.publish = patcher.start()
            self.addCleanup(patcher.stop)
        self.lights = [make_light("1", True), make_light("2", False)]
        self.group = Group({"name": "Office", "id_v1": "1", "type": "Room"})
        for light in self.lights:
            self.group.add_light(light)

    def sent(self):
        """The payload sent to each light."""
        return {message["topic"]: json.loads(message["payload"])
                for call in self.publish.call_args_list for message in call.args[0]}

    def recall(self):
        """Store the lights in a scene, turn on all lights and recall the scene as the v1 API does."""
        scene = Scene({"name": "Work", "id_v1": "1", "owner": SimpleNamespace(username="user"),
                       "type": "GroupScene", "group": weakref.ref(self.group)})
        self.group.setV1Action({"on": True})
        self.publish.reset_mock()
        self.group.setV1Action(state={}, scene=scene)
        return self.sent()

    def test_scene_turns_off_a_light(self):
        sent = self.recall()
        self.assertEqual(sent["lamp1"]["state"], "ON")
        self.assertEqual(sent["lamp2"]["state"], "OFF")

    def test_scene_with_a_hue_and_sat_light_that_is_off(self):
        self.lights[1].state.update({"colormode": "hs", "hue": 0, "sat": 254, "bri": 200})
        sent = self.recall()
        self.assertEqual(sent["lamp1"]["state"], "ON")
        self.assertEqual(sent["lamp2"]["state"], "OFF")
        self.assertEqual(sent["lamp2"]["color"], {"r": 201, "g": 0, "b": 0})

    def test_group_action_turns_off_the_lights(self):
        self.group.setV1Action({"on": False, "bri": 50})
        self.assertEqual({topic: payload["state"] for topic, payload in self.sent().items()},
                         {"lamp1": "OFF", "lamp2": "OFF"})

    def test_group_action_with_hue_and_sat(self):
        self.group.setV1Action({"on": True, "hue": 0, "sat": 254})
        for topic in ("lamp1", "lamp2"):
            self.assertEqual(self.sent()[topic]["color"], {"r": 100, "g": 0, "b": 0})

    def test_brightness_alone_does_not_turn_on_a_light(self):
        self.group.setV1Action({"bri": 50})
        self.assertEqual(self.sent(), {"lamp1": {"transition": 0.3, "brightness": 50}})


if __name__ == "__main__":
    unittest.main()
