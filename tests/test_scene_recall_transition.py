"""The transition time of a scene recall is used for that recall only.

Run with: PYTHONPATH=BridgeEmulator python -m unittest discover -s tests -v
"""

from copy import deepcopy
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
from HueObjects.Light import Light  # noqa: E402
from HueObjects.Scene import Scene  # noqa: E402
from lights.protocols import mqtt, native, native_multi  # noqa: E402

RECALL = {"recall": {"action": "active"}}
SLOW_RECALL = {"recall": {"action": "active", "duration": 60000}}


def make_light(id_v1, protocol, **protocol_cfg):
    return Light({"name": "Lamp " + id_v1, "modelid": "LCT015", "id_v1": id_v1, "protocol": protocol,
                  "protocol_cfg": {"ip": "192.0.2." + id_v1, **protocol_cfg}})


class SceneRecallTransitionTests(unittest.TestCase):
    def setUp(self):
        self.sent = []  # what the protocol drivers are asked to send
        for driver in (native, native_multi, mqtt):
            set_light = patch.object(driver, "set_light", side_effect=lambda light, data: self.sent.append(data))
            set_light.start()
            self.addCleanup(set_light.stop)
        # Lamp 1 also has a brightness limit, which changes the state it is sent.
        self.lights = [make_light("1", "native", min_bri=80),
                       make_light("2", "native_multi", light_nr=1),
                       make_light("3", "mqtt", command_topic="zigbee2mqtt/lamp/set")]
        self.scene = Scene({"name": "Relax", "id_v1": "1", "owner": SimpleNamespace(username="user"),
                            "lights": [weakref.ref(light) for light in self.lights]})
        for light in self.lights:
            self.scene.lightstates[light] = {"on": True, "bri": 50, "ct": 300}

    def recall(self, data):
        """Recall the scene and return the transitiontime sent to each light."""
        self.sent.clear()
        self.scene.activate(data)
        states = []
        for sent in self.sent:
            # native_multi and mqtt lights are sent together, in "lights"
            states.extend(sent["lights"].values() if "lights" in sent else [sent])
        return [state.get("transitiontime") for state in states]

    def test_next_recall_does_not_use_the_transition(self):
        for data, transitiontime in (
            (SLOW_RECALL, 600),  # app, smart scene
            ({"recall": {"action": "active"}, "minutes": 30}, 18000),  # automation
            ({"seconds": 1, "minutes": 0}, 10),  # switch, motion sensor
        ):
            with self.subTest(data=data):
                self.assertEqual(self.recall(data), [transitiontime] * 3)
                self.assertEqual(self.recall(RECALL), [None] * 3)

    def test_recall_does_not_change_the_scene(self):
        before = deepcopy((self.scene.getV1Api(), self.scene.save()))
        self.recall(SLOW_RECALL)
        self.assertEqual((self.scene.getV1Api(), self.scene.save()), before)

    def test_transitiontime_stored_by_a_v1_client_is_still_used(self):
        for state in self.scene.lightstates.values():
            state["transitiontime"] = 20
        self.assertEqual(self.recall(RECALL), [20] * 3)
        self.assertEqual(self.recall(SLOW_RECALL), [600] * 3)
        self.assertEqual(self.recall(RECALL), [20] * 3)


if __name__ == "__main__":
    unittest.main()
