"""PUT /scenes/<id>/lightstates/<light> changes the state of that light only.

Run with: PYTHONPATH=BridgeEmulator python -m unittest discover -s tests -v
"""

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
from flask import Flask  # noqa: E402
from flask_restful import Api  # noqa: E402
from flaskUI import restful  # noqa: E402
from HueObjects.Light import Light  # noqa: E402
from HueObjects.Scene import Scene  # noqa: E402
from lights.protocols import native  # noqa: E402

OLD_STATE = {"on": True, "bri": 50, "ct": 300}
NEW_STATE = {"on": True, "bri": 200, "ct": 200}


class SceneLightstatesPutTests(unittest.TestCase):
    def setUp(self):
        lights = {id_v1: Light({"name": "Lamp " + id_v1, "modelid": "LCT015", "id_v1": id_v1, "protocol": "native",
                                "protocol_cfg": {"ip": "192.0.2." + id_v1}}) for id_v1 in ("1", "2", "3")}
        self.scene = Scene({"name": "Reading", "id_v1": "1", "owner": SimpleNamespace(username="user"),
                            "lights": [weakref.ref(light) for light in lights.values()]})
        for light in lights.values():
            self.scene.lightstates[light] = dict(OLD_STATE)
        config = patch.object(restful, "bridgeConfig", {
            "apiUsers": {"user": SimpleNamespace(last_use_date=None)}, "lights": lights, "scenes": {"1": self.scene}})
        config.start()
        self.addCleanup(config.stop)
        app = Flask(__name__)
        Api(app).add_resource(
            restful.ElementParamId,
            "/api/<string:username>/<string:resource>/<string:resourceid>/<string:param>/<string:paramid>")
        self.client = app.test_client()

    def put(self, light):
        response = self.client.put("/api/user/scenes/1/lightstates/" + light, json=NEW_STATE)
        self.assertIn({"success": {"/scenes/1/lightstates/" + light + "/bri": 200}}, response.json)

    def test_other_lights_keep_their_state(self):
        self.put("1")
        expected = {"1": NEW_STATE, "2": OLD_STATE, "3": OLD_STATE}
        self.assertEqual(self.scene.getV1Api()["lightstates"], expected)
        self.assertEqual(self.scene.save()["lightstates"], expected)

        with patch.object(native, "set_light") as set_light:
            self.scene.activate({})
        self.assertEqual({call.args[0].id_v1: call.args[1] for call in set_light.call_args_list}, expected)

    def test_light_removed_from_the_scene_is_not_kept(self):
        self.scene.lights.pop()  # lamp 3
        self.put("1")
        self.assertEqual(self.scene.save()["lightstates"], {"1": NEW_STATE, "2": OLD_STATE})

    def test_deleted_light_is_not_kept(self):
        self.put("1")
        del restful.bridgeConfig["lights"]["1"]
        self.assertEqual(self.scene.save()["lightstates"], {"2": OLD_STATE, "3": OLD_STATE})


if __name__ == "__main__":
    unittest.main()
