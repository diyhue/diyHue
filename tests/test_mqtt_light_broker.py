from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

# Same configManager stub as the other tests: never load a user's bridge config.
if not isinstance(sys.modules.get("configManager"), SimpleNamespace):
    sys.modules["configManager"] = SimpleNamespace(bridgeConfig=SimpleNamespace(
        yaml_config={}, mark_dirty=Mock(), save_config=Mock()))

import logManager  # noqa: E402
logManager.logger.configure_logger("CRITICAL")
from lights.protocols import mqtt  # noqa: E402


def broker(host, port=1883, user="", password=""):
    return {"mqttServer": host, "mqttPort": port, "mqttUser": user, "mqttPassword": password}


class MqttLightBrokerTests(unittest.TestCase):
    def setUp(self):
        # A light as discovery stored it, with the broker of that time.
        self.light = SimpleNamespace(protocol_cfg={
            "command_topic": "zigbee2mqtt/lamp/set",
            "mqtt_server": broker("172.18.0.1", user="old", password="old-secret")})

    def publish_with(self, config):
        stub = SimpleNamespace(yaml_config={"config": config})
        with patch.object(sys.modules["configManager"], "bridgeConfig", stub), \
                patch.object(mqtt.publish, "multiple") as publish:
            mqtt.set_light(self.light, {"on": True})
        return publish.call_args.kwargs

    def test_existing_light_uses_the_changed_broker(self):
        sent = self.publish_with({"mqtt": broker("mosquitto", 8883, "new", "new-secret")})
        self.assertEqual(sent["hostname"], "mosquitto")
        self.assertEqual(sent["port"], 8883)
        self.assertEqual(sent["auth"], {"username": "new", "password": "new-secret"})

    def test_removed_credentials_are_not_sent(self):
        sent = self.publish_with({"mqtt": broker("mosquitto")})
        self.assertIsNone(sent["auth"])

    def test_stored_broker_is_used_when_none_is_configured(self):
        sent = self.publish_with({"mqtt": {"enabled": False, "baseTopic": "zigbee2mqtt"}})
        self.assertEqual(sent["hostname"], "172.18.0.1")
        self.assertEqual(sent["auth"], {"username": "old", "password": "old-secret"})


if __name__ == "__main__":
    unittest.main()
