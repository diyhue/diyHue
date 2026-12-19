import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

# The guard keeps the shared configManager stub of the other test modules intact.
if not isinstance(sys.modules.get("configManager"), SimpleNamespace):
    sys.modules["configManager"] = SimpleNamespace(bridgeConfig=SimpleNamespace(
        yaml_config={}, mark_dirty=Mock(), save_config=Mock()))

import logManager  # noqa: E402
logManager.logger.configure_logger("CRITICAL")
from services import mqtt  # noqa: E402
from sensors import sensor_types  # noqa: E402
from sensors import discover as sensors_discover  # noqa: E402
from HueObjects import Sensor  # noqa: E402


def device(model_id, friendly_name, ieee_address):
    return {
        "model_id": model_id,
        "friendly_name": friendly_name,
        "ieee_address": ieee_address,
        "definition": {"model": model_id},
    }


class OsramMotionSensorTests(unittest.TestCase):
    """OSRAM/LEDVANCE Smart+ Motion Sensor (Zigbee2MQTT: 'Motion Sensor-A').

    The sensor only reports occupancy, temperature and battery, so it is
    emulated like a Hue motion sensor with the same three sub-sensors: one
    presence sensor, one ambient light sensor and one temperature sensor.
    """

    def setUp(self):
        self.config = {"config": {"mqtt": {"enabled": True}, "alarm": {"enabled": False, "email": "", "lasttriggered": 0}}, "sensors": {}, "lights": {}, "groups": {}}
        self.sensors = self.config["sensors"]
        # The bridge keeps a daylight sensor with id 1; a motion sensor
        # without a lux value takes its light level from there. It has to be
        # a real sensor object, because the id is what the other sensors
        # are numbered after.
        daylight = Sensor.Sensor({
            "name": "Daylight", "id_v1": "1", "protocol": "mqtt", "modelid": "PHDL00",
            "type": "Daylight", "protocol_cfg": {}, "uniqueid": "00:17:88:01:02:00",
        })
        self.sensors["1"] = daylight
        for module in (mqtt, sensors_discover):
            patcher = patch.object(module, "bridgeConfig", self.config)
            patcher.start()
            self.addCleanup(patcher.stop)
        # The device cache is a module global; a stale entry from another test
        # would make the discovery skip the sensor.
        patcher = patch.object(mqtt, "devices_ids", {}, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def discover(self, devices):
        msg = SimpleNamespace(topic=mqtt.getBaseTopic() + "/bridge/devices", payload=json.dumps(devices).encode())
        mqtt.on_message(None, None, msg)

    def send_state(self, friendly_name, payload):
        msg = SimpleNamespace(topic=mqtt.getBaseTopic() + "/" + friendly_name, payload=json.dumps(payload).encode())
        mqtt.on_message(None, None, msg)

    def types(self):
        return {sensor.type for sensor in self.motion_sensors()}

    def motion_sensors(self):
        return [sensor for sensor in self.sensors.values() if getattr(sensor, "modelid", "") == "Motion Sensor-A"]

    def test_motion_sensor_has_the_three_sub_sensors(self):
        self.discover([device("Motion Sensor-A", "Jerrys Katzenklo", "0x0017880100000099")])
        self.assertEqual(
            self.types(),
            {"ZLLPresence", "ZLLLightLevel", "ZLLTemperature"},
            "OSRAM motion sensor was not imported as a motion sensor",
        )

    def test_keeps_its_model_id(self):
        self.discover([device("Motion Sensor-A", "Jerrys Katzenklo", "0x0017880100000099")])
        self.assertEqual(
            {sensor.modelid for sensor in self.motion_sensors()},
            {"Motion Sensor-A"},
        )

    def test_is_a_motion_sensor_for_the_v2_api(self):
        # The three sub-sensors belong to one CLIP v2 motion device, so the
        # app shows a single motion sensor instead of three loose sensors.
        self.discover([device("Motion Sensor-A", "Jerrys Katzenklo", "0x0017880100000099")])
        self.assertIn("Motion Sensor-A", sensor_types.MOTION_SENSOR_MODELS)
        device_ids = {sensor.v2DeviceId() for sensor in self.motion_sensors()}
        self.assertEqual(len(device_ids), 1)

    def test_occupancy_updates_the_presence_sensor(self):
        self.discover([device("Motion Sensor-A", "Jerrys Katzenklo", "0x0017880100000099")])
        presence = next(s for s in self.motion_sensors() if s.type == "ZLLPresence")
        self.send_state("Jerrys Katzenklo", {"occupancy": True, "temperature": 21.5, "battery": 90})
        self.assertTrue(presence.state["presence"])
        self.assertEqual(presence.config["battery"], 90)

    def test_temperature_updates_the_temperature_sensor(self):
        self.discover([device("Motion Sensor-A", "Bad - Bewegungsmelder", "0x0017880100000098")])
        temperature = next(s for s in self.motion_sensors() if s.type == "ZLLTemperature")
        self.send_state("Bad - Bewegungsmelder", {"occupancy": False, "temperature": 19.5, "battery": 88})
        self.assertEqual(temperature.state["temperature"], 1950)

    def test_second_sensor_is_imported_as_well(self):
        self.discover([
            device("Motion Sensor-A", "Jerrys Katzenklo", "0x0017880100000099"),
            device("Motion Sensor-A", "Bad - Bewegungsmelder", "0x0017880100000098"),
        ])
        names = [sensor.name for sensor in self.motion_sensors()]
        self.assertTrue(any("Jerrys Katzenklo" in name for name in names), names)
        self.assertTrue(any("Bad - Bewegungsmelder" in name for name in names), names)


if __name__ == "__main__":
    unittest.main()
