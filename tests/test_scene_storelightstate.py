"""PUT /scenes/<id> {"storelightstate": true} stores the lights' current state.

Run with: PYTHONPATH=BridgeEmulator python -m unittest discover -s tests -v
"""

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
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


def make_light(id_v1):
    light = Light({"name": "Lamp " + id_v1, "modelid": "LCT015", "id_v1": id_v1})
    light.state.update({"on": True, "bri": 50, "ct": 300, "colormode": "ct"})
    return light


class LightSceneStoreLightStateTests(unittest.TestCase):
    def setUp(self):
        self.lamp_a = make_light("1")
        self.lamp_b = make_light("2")
        # A v1 LightScene keeps weak references to its lights, as restful.py
        # and configHandler.py create it.
        self.scene = Scene({"name": "Reading", "id_v1": "1", "owner": SimpleNamespace(username="user"),
                            "lights": [weakref.ref(self.lamp_a), weakref.ref(self.lamp_b)]})
        self.scene.lightstates[self.lamp_a] = {"on": True, "bri": 50, "ct": 300}
        self.scene.lightstates[self.lamp_b] = {"on": True, "bri": 50, "ct": 300}

    def test_storelightstate_saves_the_current_light_states(self):
        self.lamp_a.state.update({"bri": 200, "ct": 200})
        self.lamp_b.state.update({"on": False})

        self.scene.update_attr({"storelightstate": True})

        self.assertEqual(self.scene.lightstates[self.lamp_a], {"on": True, "ct": 200, "bri": 200})
        self.assertEqual(self.scene.lightstates[self.lamp_b], {"on": False, "ct": 300, "bri": 50})
        self.assertEqual(self.scene.getV1Api()["lightstates"]["1"]["bri"], 200)


if __name__ == "__main__":
    unittest.main()
