"""Sensors imported from deCONZ must not break the v1 API (issue #1070).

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

# A dimmer switch as deCONZ reports it: the Hue model id with a ZHA type.
DECONZ_SWITCH = {
    "config": {"battery": 100, "on": True, "reachable": True},
    "manufacturername": "Philips",
    "modelid": "RWL021",
    "name": "Dimmer",
    "state": {"buttonevent": 1002, "lastupdated": "none"},
    "swversion": "6.1.1.28573",
    "type": "ZHASwitch",
    "uniqueid": "00:17:88:01:00:00:00:01-02-fc00",
}


class DeconzSensorApiTests(unittest.TestCase):
    def import_and_read(self, sensor):
        # Imported here: both bind the shared config when first imported, which
        # would hand other test modules the wrong stub during collection.
        from flaskUI import restful
        from services import deconz

        config = {
            "config": {"deconz": {"deconzHost": "host", "deconzPort": 80, "deconzUser": "key"}},
            "apiUsers": {"user": SimpleNamespace(last_use_date=None)},
            "lights": {}, "groups": {}, "scenes": {}, "rules": {},
            "resourcelinks": {}, "schedules": {}, "sensors": {},
        }
        responses = [Mock(json=Mock(return_value={"websocketport": 443})),
                     Mock(json=Mock(return_value={"5": dict(sensor)}))]
        app = Flask(__name__)
        api = Api(app)
        api.add_resource(restful.EntireConfig, "/api/<string:username>")
        api.add_resource(restful.ResourceElements, "/api/<string:username>/<string:resource>")
        with patch.object(deconz, "bridgeConfig", config), \
                patch.object(restful, "bridgeConfig", config), \
                patch.object(restful, "buildConfig", return_value={}), \
                patch.dict(deconz.devicesIds, {"sensors": {}, "lights": {}}), \
                patch.object(deconz.requests, "get", side_effect=responses):
            deconz.scanDeconz()
            client = app.test_client()
            return client.get("/api/user"), client.get("/api/user/sensors")

    def assert_sensor_listed(self, sensor):
        everything, sensors = self.import_and_read(sensor)
        self.assertEqual(everything.status_code, 200)
        self.assertEqual(sensors.status_code, 200)
        listed = everything.json["sensors"]["1"]
        self.assertEqual(listed, sensors.json["1"])
        for key in ("modelid", "type", "state", "manufacturername"):
            self.assertEqual(listed[key], sensor.get(key, "Philips"))

    def test_known_model_with_deconz_type_is_listed(self):
        self.assert_sensor_listed(DECONZ_SWITCH)

    def test_known_model_without_swversion_is_listed(self):
        sensor = {k: v for k, v in DECONZ_SWITCH.items() if k != "swversion"}
        self.assert_sensor_listed(sensor)


if __name__ == "__main__":
    unittest.main()
