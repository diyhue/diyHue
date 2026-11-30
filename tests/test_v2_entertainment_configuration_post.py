"""Run with: PYTHONPATH=BridgeEmulator python -m unittest discover -s tests -v."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

# Reuse the stubbed configManager if another test installed it; never load a
# user's bridge configuration or parse the test runner's CLI arguments.
if not isinstance(sys.modules.get("configManager"), SimpleNamespace):
    sys.modules["configManager"] = SimpleNamespace(bridgeConfig=SimpleNamespace(
        yaml_config={}, mark_dirty=Mock(), save_config=Mock()))

import logManager  # noqa: E402
logManager.logger.configure_logger("CRITICAL")
from flask import Flask  # noqa: E402
from flaskUI import v2restapi  # noqa: E402

# The dict the API module actually reads, whichever stub was installed first.
CONFIG = v2restapi.bridgeConfig
HEADERS = {"hue-application-key": "test"}


class EntertainmentConfigurationPostTests(unittest.TestCase):
    def setUp(self):
        self._saved = dict(CONFIG)
        self.addCleanup(lambda: (CONFIG.clear(), CONFIG.update(self._saved)))
        CONFIG["apiUsers"] = {"test": SimpleNamespace(username="test", client_key="test-key")}
        for key in ("lights", "groups", "scenes", "sensors", "geofence_clients", "smart_scene"):
            CONFIG[key] = {}
        v2restapi.v2Resources["entertainment_configuration"].clear()
        self.app = Flask(__name__)

    def post_area(self):
        body = {"metadata": {"name": "Test area"}, "configuration_type": "screen"}
        with self.app.test_request_context(method="POST", json=body, headers=HEADERS):
            return v2restapi.ClipV2Resource().post("entertainment_configuration")

    def test_post_returns_the_id_of_the_new_area(self):
        response = self.post_area()

        self.assertEqual(response["errors"], [])
        self.assertEqual(response["data"][0]["rtype"], "entertainment_configuration")
        with self.app.test_request_context(method="GET", headers=HEADERS):
            areas = v2restapi.ClipV2Resource().get("entertainment_configuration")["data"]
        self.assertEqual([area["metadata"]["name"] for area in areas], ["Test area"])
        self.assertEqual(response["data"][0]["rid"], areas[0]["id"])

    def test_returned_id_can_be_read_back(self):
        rid = self.post_area()["data"][0]["rid"]

        with self.app.test_request_context(method="GET", headers=HEADERS):
            area = v2restapi.ClipV2ResourceId().get("entertainment_configuration", rid)["data"]
        self.assertEqual(len(area), 1)
        self.assertEqual(area[0]["id"], rid)
        self.assertEqual(area[0]["metadata"]["name"], "Test area")


if __name__ == "__main__":
    unittest.main()
