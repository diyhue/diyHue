from pathlib import Path
import socket
import sys
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import paho.mqtt.client as paho

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

# Import the real MQTT service without loading a user's bridge configuration or
# parsing the test runner's CLI arguments (same approach as the other tests).
if not isinstance(sys.modules.get("configManager"), SimpleNamespace):
    sys.modules["configManager"] = SimpleNamespace(bridgeConfig=SimpleNamespace(
        yaml_config={}, mark_dirty=Mock(), save_config=Mock()))

import logManager  # noqa: E402
logManager.logger.configure_logger("CRITICAL")
from services import mqtt  # noqa: E402


class MqttConnectionTests(unittest.TestCase):
    def setUp(self):
        self.mqtt_config = {"enabled": True, "mqttServer": "127.0.0.1"}
        self.client = Mock()
        for target, value in (
                ("bridgeConfig", {"config": {"mqtt": self.mqtt_config}}),
                ("client", self.client),
                ("discoveryPrefix", "homeassistant")):
            patcher = patch.object(mqtt, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_only_the_server_is_required(self):
        mqtt.mqttServer()
        self.client.username_pw_set.assert_not_called()
        self.client.loop_forever.assert_called_once()
        # The light and entertainment code reads these keys directly.
        self.assertEqual(self.mqtt_config["mqttPort"], 1883)
        self.assertEqual(self.mqtt_config["mqttUser"], "")
        self.assertEqual(self.mqtt_config["mqttPassword"], "")

    def test_configured_values_are_kept(self):
        self.mqtt_config.update(mqttPort=1884, mqttUser="hue", mqttPassword="test")
        mqtt.mqttServer()
        self.client.username_pw_set.assert_called_once_with("hue", "test")
        self.assertEqual(self.mqtt_config["mqttPort"], 1884)

    def test_missing_server_is_logged_and_not_connected(self):
        del self.mqtt_config["mqttServer"]
        with patch.object(mqtt.logging, "error") as error:
            mqtt.mqttServer()
        error.assert_called_once()
        self.client.loop_forever.assert_not_called()
        self.assertEqual(self.mqtt_config["mqttUser"], "")

    def test_blank_discovery_prefix_keeps_the_default(self):
        self.mqtt_config["discoveryPrefix"] = ""
        mqtt.mqttServer()
        self.assertEqual(mqtt.discoveryPrefix, "homeassistant")

    def test_configured_discovery_prefix_is_subscribed(self):
        self.mqtt_config["discoveryPrefix"] = "custom"
        mqtt.mqttServer()
        mqtt.on_connect(self.client, None, None, 0)
        topics = [call.args[0] for call in self.client.subscribe.call_args_list]
        self.assertIn("custom/light/+/light/config", topics)
        self.assertIn("custom/switch/+/+/config", topics)

    def test_first_connection_is_retried_until_the_broker_is_up(self):
        # Bound but not listening: the port is reserved and refuses connections.
        broker = socket.socket()
        self.addCleanup(broker.close)
        broker.bind(("127.0.0.1", 0))
        broker.settimeout(10)
        self.mqtt_config["mqttPort"] = broker.getsockname()[1]

        client = paho.Client()
        refused = Event()
        with patch.object(mqtt, "client", client), \
                patch.object(mqtt.logging, "warning", side_effect=lambda *_: refused.set()):
            thread = Thread(target=mqtt.mqttServer, daemon=True)
            thread.start()
            self.assertTrue(refused.wait(5), "the failed connection was not logged")
            broker.listen()
            connection, _ = broker.accept()
            self.assertEqual(connection.recv(1), b"\x10")  # MQTT CONNECT
            client.disconnect()
            connection.close()
            thread.join(5)
        self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
