import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

# Keep the shared configManager stub of the other test modules intact.
if not isinstance(sys.modules.get("configManager"), SimpleNamespace):
    sys.modules["configManager"] = SimpleNamespace(bridgeConfig=SimpleNamespace(
        yaml_config={}, mark_dirty=Mock(), save_config=Mock()))

import logManager  # noqa: E402
logManager.logger.configure_logger("CRITICAL")
from services import mqtt  # noqa: E402
from sensors import discover as sensors_discover  # noqa: E402


def device(model_id, friendly_name, ieee_address):
    return {
        "model_id": model_id,
        "friendly_name": friendly_name,
        "ieee_address": ieee_address,
        "definition": {"model": model_id},
    }


class SwitchActionReplayTests(unittest.TestCase):
    """A Zigbee2MQTT message without an action must not repeat a button press.

    Since #1178 a message without an action no longer aborts the update, so
    the battery/linkquality/OTA report reached the triggers. They read the
    buttonevent of the last real press from the device state and ran that
    button's action again - the light switched itself on in the middle of the
    night. See #1187.
    """

    def setUp(self):
        self.config = {"config": {"mqtt": {"enabled": True}, "alarm": {"enabled": False, "email": "", "lasttriggered": 0}}, "sensors": {}, "lights": {}, "groups": {}, "rules": {}, "behavior_instance": {}}
        self.sensors = self.config["sensors"]
        for module in (mqtt, sensors_discover):
            patcher = patch.object(module, "bridgeConfig", self.config)
            patcher.start()
            self.addCleanup(patcher.stop)
        for module in (mqtt,):
            patcher = patch.object(module, "devices_ids", {}, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.rules = patch.object(mqtt, "rulesProcessor", Mock()).start()
        self.behaviors = patch.object(mqtt, "checkBehaviorInstances", Mock()).start()

    def discover(self, devices):
        msg = SimpleNamespace(topic=mqtt.getBaseTopic() + "/bridge/devices", payload=json.dumps(devices).encode())
        mqtt.on_message(None, None, msg)

    def send_state(self, friendly_name, payload):
        msg = SimpleNamespace(topic=mqtt.getBaseTopic() + "/" + friendly_name, payload=json.dumps(payload).encode())
        mqtt.on_message(None, None, msg)

    def only_sensor(self):
        self.assertEqual(len(self.sensors), 1)
        return list(self.sensors.values())[0]

    def dimmer(self):
        # RWL022 is the Hue dimmer switch gen 2, an alias of RWL021.
        self.discover([device("RWL022", "dimmer bedroom", "0x0017880100000022")])
        return self.only_sensor()

    def test_button_press_still_runs_the_triggers(self):
        sensor = self.dimmer()
        self.rules.reset_mock()
        self.behaviors.reset_mock()
        self.send_state("dimmer bedroom", {"action": "on_press_release", "battery": 100})
        self.assertEqual(sensor.state["buttonevent"], 1002)
        self.assertEqual(self.rules.call_count, 1)
        self.assertEqual(self.behaviors.call_count, 1)

    def test_battery_report_does_not_repeat_the_last_press(self):
        sensor = self.dimmer()
        self.send_state("dimmer bedroom", {"action": "on_press_release", "battery": 100})
        self.rules.reset_mock()
        self.behaviors.reset_mock()
        # A report without an action: battery, linkquality or an OTA check.
        self.send_state("dimmer bedroom", {"battery": 99, "linkquality": 68})
        self.assertEqual(self.rules.call_count, 0)
        self.assertEqual(self.behaviors.call_count, 0)

    def test_ota_check_does_not_repeat_the_last_press(self):
        sensor = self.dimmer()
        self.send_state("dimmer bedroom", {"action": "on_press_release", "battery": 100})
        self.rules.reset_mock()
        self.behaviors.reset_mock()
        self.send_state("dimmer bedroom", {"battery": 100, "linkquality": 68, "update": {"installed_version": 33565696, "latest_version": 33576193, "state": "available"}})
        self.assertEqual(self.rules.call_count, 0)
        self.assertEqual(self.behaviors.call_count, 0)

    def test_battery_only_report_is_still_applied(self):
        # The battery level is a config value and must keep working.
        sensor = self.dimmer()
        self.send_state("dimmer bedroom", {"battery": 87})
        self.assertEqual(sensor.config["battery"], 87)
        self.assertNotEqual(sensor.state["lastupdated"], "none")

    def test_state_keeps_the_last_buttonevent(self):
        # The stored buttonevent must not be cleared by a report without an
        # action - only the triggers are skipped.
        sensor = self.dimmer()
        self.send_state("dimmer bedroom", {"action": "on_press_release", "battery": 100})
        self.send_state("dimmer bedroom", {"battery": 99, "linkquality": 68})
        self.assertEqual(sensor.state["buttonevent"], 1002)


if __name__ == "__main__":
    unittest.main()
