"""PUT of a CLIP v2 entertainment_configuration: locations, name and type.

Run with: PYTHONPATH=BridgeEmulator:tests python -m unittest test_v2_entertainment_configuration
"""
import gc
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

if not isinstance(sys.modules.get("configManager"), SimpleNamespace):
    sys.modules["configManager"] = SimpleNamespace(bridgeConfig=SimpleNamespace(
        yaml_config={}, mark_dirty=Mock(), save_config=Mock()))
configManager = sys.modules["configManager"]

import logManager  # noqa: E402
logManager.logger.configure_logger("CRITICAL")
import HueObjects  # noqa: E402
from HueObjects import ApiUser  # noqa: E402
from HueObjects.EntertainmentConfiguration import EntertainmentConfiguration  # noqa: E402
from HueObjects.Light import Light  # noqa: E402
from flask import Flask  # noqa: E402
from flask_restful import Api  # noqa: E402
from flaskUI import v2restapi  # noqa: E402

BRIDGE_ID = "001788FFFE000001"


def entertainment_id(light):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, light.id_v2 + "entertainment"))


class EntertainmentConfigurationPutTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "apiUsers": {"appkey": ApiUser.ApiUser("appkey", "app", None)},
            "config": {"bridgeid": BRIDGE_ID},
            "lights": {}, "groups": {}, "sensors": {}, "scenes": {}, "geofence_clients": {},
            "behavior_instance": {}, "smart_scene": {},
        }
        self.mark_dirty = Mock()
        for p in (patch.object(v2restapi, "bridgeConfig", self.config),
                  patch.object(configManager.bridgeConfig, "yaml_config", self.config),
                  patch.object(configManager.bridgeConfig, "mark_dirty", self.mark_dirty)):
            p.start()
            self.addCleanup(p.stop)
        for cache in v2restapi.v2Resources.values():
            cache.clear()
        self.addCleanup(self.cleanup)
        for lid in ("1", "2"):
            self.config["lights"][lid] = Light({"id_v1": lid, "modelid": "LCT015", "name": "Light " + lid,
                                                "protocol": "dummy", "protocol_cfg": {}})
        self.light1, self.light2 = self.config["lights"]["1"], self.config["lights"]["2"]
        self.area = EntertainmentConfiguration({"id_v1": "5", "name": "TV"})
        self.area.add_light(self.light1)
        self.config["groups"]["5"] = self.area
        self.area_id = self.area.getV2Api()["id"]
        app = Flask(__name__)
        api = Api(app)
        api.add_resource(v2restapi.ClipV2ResourceId, "/clip/v2/resource/<string:resource>/<string:resourceid>")
        self.client = app.test_client()

    def cleanup(self):
        self.area.lights.clear()
        self.config["groups"].clear()
        self.config["lights"].clear()
        for cache in v2restapi.v2Resources.values():
            cache.clear()
        self.area = self.light1 = self.light2 = None
        gc.collect()

    def put(self, body):
        return self.client.put("/clip/v2/resource/entertainment_configuration/" + self.area_id,
                               json=body, headers={"hue-application-key": "appkey"})

    def locations(self, *entries):
        return {"locations": {"service_locations": [
            {"service": {"rid": entertainment_id(light), "rtype": "entertainment"},
             "positions": [position], "equalization_factor": 1} for light, position in entries]}}

    def test_locations_are_applied_and_announced(self):
        HueObjects.eventstream.clear()
        response = self.put(self.locations((self.light2, {"x": -0.5, "y": 0.8, "z": 0}),
                                           (self.light1, {"x": 0.5, "y": 0.8, "z": 0.2})))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, {"data": [{"rid": self.area_id, "rtype": "entertainment_configuration"}],
                                         "errors": []})
        # the member that stays keeps its channel, the new one follows
        self.assertEqual([light() for light in self.area.lights], [self.light1, self.light2])
        api = self.area.getV2Api()
        positions = {loc["service"]["rid"]: loc["positions"] for loc in api["locations"]["service_locations"]}
        self.assertEqual(positions[entertainment_id(self.light1)], [{"x": 0.5, "y": 0.8, "z": 0.2}])
        self.assertEqual(positions[entertainment_id(self.light2)], [{"x": -0.5, "y": 0.8, "z": 0}])
        self.assertEqual(api["channels"][0]["position"], {"x": 0.5, "y": 0.8, "z": 0.2})
        self.assertEqual(api["channels"][1]["position"], {"x": -0.5, "y": 0.8, "z": 0})
        update = HueObjects.eventstream[-1]
        self.assertEqual(update["type"], "update")
        self.assertEqual(update["data"][0]["id"], self.area_id)
        self.mark_dirty.assert_called_with("groups")

    def test_members_missing_from_the_list_are_removed(self):
        self.area.add_light(self.light2)
        self.assertEqual(self.put(self.locations((self.light2, {"x": 1, "y": 0, "z": 0}))).status_code, 200)
        self.assertEqual([light() for light in self.area.lights], [self.light2])
        self.assertEqual(self.area.save()["locations"], {"2": [{"x": 1, "y": 0, "z": 0}]})

    def test_single_position_of_older_clients(self):
        body = {"locations": {"service_locations": [
            {"service": {"rid": entertainment_id(self.light1), "rtype": "entertainment"},
             "position": {"x": 0.1, "y": 0.2, "z": 0.3}}]}}
        self.assertEqual(self.put(body).status_code, 200)
        self.assertEqual(self.area.locations[self.light1], [{"x": 0.1, "y": 0.2, "z": 0.3}])

    def test_name_and_configuration_type(self):
        response = self.put({"metadata": {"name": "Cinema"}, "configuration_type": "3dspace"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.area.name, "Cinema")
        self.assertEqual(self.area.getV2Api()["metadata"]["name"], "Cinema")
        self.assertEqual(self.area.configuration_type, "3dspace")
        self.assertEqual(self.area.getV1Api()["class"], "Free")
        self.assertEqual(self.put({"configuration_type": "nonsense"}).status_code, 400)
        self.assertEqual(self.area.configuration_type, "3dspace")

    def test_default_type_and_class(self):
        self.assertEqual(self.area.configuration_type, "screen")
        self.assertEqual(self.area.getV1Api()["class"], "TV")
        self.assertEqual(self.area.save()["configuration_type"], "screen")

    def test_locations_are_refused_while_streaming(self):
        self.area.stream["active"] = True
        self.addCleanup(self.area.stream.update, {"active": False})
        before = self.area.getV2Api()
        response = self.put(self.locations((self.light1, {"x": 1, "y": 1, "z": 1})))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["data"], [])
        self.assertTrue(response.json["errors"][0]["description"])
        self.assertEqual(self.area.getV2Api()["locations"], before["locations"])

        # unchanged locations and other fields are accepted while streaming
        same = self.locations((self.light1, {"x": 0, "y": 0, "z": 0}))
        self.assertEqual(self.put(same).status_code, 200)
        self.assertEqual(self.put({"metadata": {"name": "Live"}}).status_code, 200)
        self.assertEqual(self.area.name, "Live")

    def test_invalid_requests_change_nothing(self):
        for body in ({"locations": {}},
                     {"locations": {"service_locations": [{"service": {"rid": "nope", "rtype": "entertainment"},
                                                           "positions": [{"x": 0, "y": 0, "z": 0}]}]}},
                     self.locations((self.light2, {"x": "left", "y": 0, "z": 0})),
                     self.locations((self.light2, {"x": 0, "y": 0, "z": 0}), (self.light2, {"x": 1, "y": 0, "z": 0})),
                     {"metadata": {"name": 5}}, {"metadata": {"name": " "}}):
            with self.subTest(body=body):
                self.assertEqual(self.put(body).status_code, 400)
        not_finite = '{"locations": {"service_locations": [{"service": {"rid": "%s", "rtype": "entertainment"}, ' \
                     '"positions": [{"x": NaN, "y": 0, "z": 0}]}]}}' % entertainment_id(self.light2)
        response = self.client.put("/clip/v2/resource/entertainment_configuration/" + self.area_id, data=not_finite,
                                   headers={"hue-application-key": "appkey"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual([light() for light in self.area.lights], [self.light1])
        self.assertEqual(self.area.name, "TV")


if __name__ == "__main__":
    unittest.main()
