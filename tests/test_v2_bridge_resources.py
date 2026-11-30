"""CLIP v2 resources of the bridge itself: ids, readback by id, PUT answers.

Run with: PYTHONPATH=BridgeEmulator:tests python -m unittest test_v2_bridge_resources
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
from services import updateManager  # noqa: E402

BRIDGE_ID = "001788FFFE000001"
UNKNOWN_ID = "00000000-0000-0000-0000-000000000000"


class V2BridgeTestCase(unittest.TestCase):
    def setUp(self):
        self.config = {
            "apiUsers": {"appkey": ApiUser.ApiUser("appkey", "app", None)},
            "config": {"bridgeid": BRIDGE_ID, "name": "Hue Bridge", "timezone": "Europe/London",
                       "mac": "00:17:88:00:00:01", "apiversion": "6.5.0", "swversion": "1978688000"},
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
        self.light = Light({"id_v1": "1", "modelid": "LCT015", "name": "Light 1",
                            "protocol": "dummy", "protocol_cfg": {}})
        self.config["lights"]["1"] = self.light
        app = Flask(__name__)
        api = Api(app)
        api.add_resource(v2restapi.ClipV2Resource, "/clip/v2/resource/<string:resource>")
        api.add_resource(v2restapi.ClipV2ResourceId, "/clip/v2/resource/<string:resource>/<string:resourceid>")
        self.client = app.test_client()
        self.headers = {"hue-application-key": "appkey"}

    def cleanup(self):
        self.config["groups"].clear()
        self.config["lights"].clear()
        for cache in v2restapi.v2Resources.values():
            cache.clear()
        self.light = None
        gc.collect()

    def get(self, resource, rid):
        return self.client.get("/clip/v2/resource/%s/%s" % (resource, rid), headers=self.headers)

    def put(self, resource, rid, body):
        return self.client.put("/clip/v2/resource/%s/%s" % (resource, rid), json=body, headers=self.headers)


class BridgeEntertainmentServiceTests(V2BridgeTestCase):
    def test_service_id_is_derived_from_the_bridge_id_and_used_everywhere(self):
        expected = str(uuid.uuid5(uuid.NAMESPACE_URL, BRIDGE_ID + "entertainment"))
        self.assertEqual(v2restapi.v2BridgeEntertainment()["id"], expected)
        services = {s["rtype"]: s["rid"] for s in v2restapi.v2BridgeDevice()["services"]}
        self.assertEqual(services["entertainment"], expected)
        collection = self.client.get("/clip/v2/resource/entertainment", headers=self.headers).json["data"]
        self.assertIn(expected, [item["id"] for item in collection])

    def test_stream_proxy_is_the_bridge(self):
        area = EntertainmentConfiguration({"name": "TV", "id_v1": "5"})
        area.add_light(self.light)
        self.assertEqual(area.getV2Api()["stream_proxy"], {
            "mode": "auto",
            "node": {"rid": v2restapi.v2BridgeEntertainment()["id"], "rtype": "entertainment"}})
        area.lights.clear()  # no light: stream_proxy does not depend on the lights
        self.assertEqual(area.getV2Api()["stream_proxy"]["node"]["rid"], v2restapi.v2BridgeEntertainment()["id"])

    def test_service_id_is_computed_once(self):
        HueObjects._bridgeEntertainmentIds.clear()
        with patch.object(HueObjects.uuid, "uuid5", wraps=uuid.uuid5) as uuid5:
            first = HueObjects.bridgeEntertainmentId(BRIDGE_ID)
            for _ in range(10):
                self.assertEqual(HueObjects.bridgeEntertainmentId(BRIDGE_ID), first)
        self.assertEqual(uuid5.call_count, 1)

    def test_bridge_and_bridge_device_have_no_empty_id_v1(self):
        self.assertNotIn("id_v1", v2restapi.v2BridgeDevice())
        self.assertNotIn("id_v1", v2restapi.v2Bridge())


class ResourceByIdTests(V2BridgeTestCase):
    def test_bridge_resources_by_id(self):
        for resource, item in (("bridge", v2restapi.v2Bridge()), ("device", v2restapi.v2BridgeDevice()),
                               ("zigbee_connectivity", v2restapi.v2BridgeZigBee()),
                               ("entertainment", v2restapi.v2BridgeEntertainment())):
            with self.subTest(resource=resource):
                response = self.get(resource, item["id"])
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json, {"errors": [], "data": [item]})

    def test_stored_objects_by_id_still_work(self):
        self.assertEqual(self.get("light", self.light.id_v2).json["data"][0]["id"], self.light.id_v2)
        entertainment = self.light.getV2Entertainment()
        self.assertEqual(self.get("entertainment", entertainment["id"]).json["data"], [entertainment])

    def test_unknown_ids_are_404(self):
        for resource in ("bridge", "light", "device", "entertainment", "behavior_instance"):
            with self.subTest(resource=resource):
                response = self.get(resource, UNKNOWN_ID)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.json, {"errors": [{"description": "Not Found"}], "data": []})

    def test_put_on_unknown_id_is_404(self):
        for resource in ("light", "grouped_light", "scene", "behavior_instance", "entertainment_configuration"):
            with self.subTest(resource=resource):
                response = self.put(resource, UNKNOWN_ID, {"on": {"on": True}})
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.json["errors"], [{"description": "Not Found"}])

    def test_put_answers_carry_errors(self):
        device_id = v2restapi.v2BridgeDevice()["id"]
        response = self.put("device", device_id, {"metadata": {"name": "New name"}})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, {"data": [{"rid": device_id, "rtype": "device"}], "errors": []})
        self.assertEqual(self.config["config"]["name"], "New name")


class VersionTests(V2BridgeTestCase):
    def test_v1_apiversion_stays_1x_with_6x_firmware(self):
        self.assertEqual(updateManager.v1_apiversion("6.5.0", "1978688000"), "1.78.0")
        self.assertEqual(v2restapi.v2BridgeDevice()["product_data"]["software_version"], "6.5.1978688000")

    def test_v1_apiversion_of_1x_firmware_is_unchanged(self):
        self.assertEqual(updateManager.v1_apiversion("1.67.0", "1967054020"), "1.67.0")
        self.assertEqual(updateManager.v1_apiversion("1.72.0", "1975104000"), "1.72.0")
        self.assertEqual(updateManager.v1_apiversion("6.5.0", "unknown"), "6.5.0")


class ApiUserDateTests(unittest.TestCase):
    def test_default_dates_are_the_creation_time(self):
        with patch.object(ApiUser, "datetime") as fake:
            fake.now.return_value.strftime.return_value = "2030-01-01T00:00:00"
            user = ApiUser.ApiUser("b", "app", None)
        self.assertEqual((user.create_date, user.last_use_date), ("2030-01-01T00:00:00",) * 2)
        kept = ApiUser.ApiUser("c", "app", None, "2020-01-01T00:00:00", "2021-01-01T00:00:00")
        self.assertEqual((kept.create_date, kept.last_use_date), ("2020-01-01T00:00:00", "2021-01-01T00:00:00"))


if __name__ == "__main__":
    unittest.main()
