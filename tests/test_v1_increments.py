"""v1 state requests may carry several increments (bri_inc, ct_inc, hue_inc, sat_inc).

Run with: PYTHONPATH=BridgeEmulator python -m unittest discover -s tests -v
"""

from pathlib import Path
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
from flask import Flask  # noqa: E402
from flask_restful import Api  # noqa: E402
from flaskUI import restful  # noqa: E402
from HueObjects import incProcess, setGroupAction  # noqa: E402
from HueObjects import Light as light_module  # noqa: E402
from HueObjects.Light import Light  # noqa: E402


def make_light(modelid="LCT015"):
    light = Light({"name": "Lamp", "modelid": modelid, "id_v1": "1",
                   "protocol": "dummy", "protocol_cfg": {}})
    light.state.update({"on": True, "bri": 100})
    if "ct" in light.state:
        light.state.update({"ct": 300, "hue": 1000, "sat": 100})
    return light


class FakeLight:
    def __init__(self, id_v1):
        self.id_v1 = id_v1
        self.modelid = "LCT015"
        self.protocol = "native"
        self.protocol_cfg = {"ip": "127.0.0.1"}
        self.config = {}
        self.state = {"on": True, "bri": 100, "ct": 300}
        self.updateLightState = Mock()
        self.setV1State = Mock()


class FakeGroup:
    def __init__(self, lights):
        self.id_v1 = "1"
        self.lights = [lambda light=light: light for light in lights]
        self.action = {"on": True, "bri": 100, "hue": 1000, "sat": 100, "ct": 300}
        self.state = {}

    def update_state(self):
        return {}


class IncrementTests(unittest.TestCase):
    def setUp(self):
        events = patch.object(light_module, "StreamEvent", Mock())
        events.start()
        self.addCleanup(events.stop)

    def test_every_increment_in_one_request_is_applied(self):
        state = {"bri": 100, "ct": 300, "hue": 1000, "sat": 100}
        data = incProcess(state, {"bri_inc": 10, "ct_inc": 20, "hue_inc": 30, "sat_inc": 40})
        self.assertEqual(data, {"bri": 110, "ct": 320, "hue": 1030, "sat": 140})
        self.assertEqual(state, {"bri": 110, "ct": 320, "hue": 1030, "sat": 140})

    def test_light_applies_brightness_and_color_temperature_increments(self):
        light = make_light()
        light.setV1State({"bri_inc": 10, "ct_inc": 20})
        self.assertEqual(light.state["bri"], 110)
        self.assertEqual(light.state["ct"], 320)

    def test_increment_the_light_has_no_value_for_is_skipped(self):
        light = make_light("LWB010")  # dimmable only, no ct in its state
        light.setV1State({"bri_inc": 10, "ct_inc": 20})
        self.assertEqual(light.state["bri"], 110)
        self.assertNotIn("ct", light.state)

    def test_group_action_applies_every_increment(self):
        bulb = FakeLight("1")
        group = FakeGroup([bulb])
        setGroupAction(group, {"bri_inc": 10, "ct_inc": 20})
        self.assertEqual(group.action["bri"], 110)
        self.assertEqual(group.action["ct"], 320)
        sent = bulb.setV1State.call_args.args[0]
        self.assertEqual(sent, {"bri": 110, "ct": 320})

    def test_put_light_state_with_two_increments(self):
        light = make_light()
        config = {"apiUsers": {"user": SimpleNamespace(last_use_date=None)}, "lights": {"1": light}}
        app = Flask(__name__)
        Api(app).add_resource(
            restful.ElementParam,
            '/api/<string:username>/<string:resource>/<string:resourceid>/<string:param>/',
            strict_slashes=False)
        with patch.object(restful, "bridgeConfig", config):
            response = app.test_client().put("/api/user/lights/1/state",
                                             json={"bri_inc": 10, "ct_inc": 20})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(light.state["bri"], 110)
        self.assertEqual(light.state["ct"], 320)
        self.assertIn({"success": {"/lights/1/state/ct": 320}}, response.json)
        self.assertIn({"success": {"/lights/1/state/bri": 110}}, response.json)


if __name__ == "__main__":
    unittest.main()
