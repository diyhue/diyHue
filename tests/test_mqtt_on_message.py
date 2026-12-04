"""Characterization tests for services.mqtt.on_message branches not covered elsewhere."""
import json
import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, "BridgeEmulator")

MOTION_MODEL = "TRADFRI motion sensor"


def _load_mqtt(cfg):
    log_mod = types.ModuleType("logManager")
    log_mod.logger = MagicMock()
    log_mod.logger.get_logger.return_value = MagicMock()
    sys.modules["logManager"] = log_mod
    cfg_mod = types.ModuleType("configManager")
    cfg_mod.bridgeConfig = MagicMock(yaml_config=cfg)
    sys.modules["configManager"] = cfg_mod
    for k in list(sys.modules.keys()):
        if k.startswith("HueObjects") or k.startswith("functions.") or k == "services.mqtt":
            del sys.modules[k]
    import services.mqtt as mqtt
    mqtt.bridgeConfig = cfg
    mqtt.devices_ids = {}
    return mqtt


def _msg(topic, payload):
    return SimpleNamespace(topic=topic, payload=json.dumps(payload).encode())


def _sensor(**kw):
    obj = SimpleNamespace(state={}, dxState={}, config={"on": True}, name="dev",
                          modelid=MOTION_MODEL, type="ZLLPresence", uniqueid="aa-02-0406",
                          protocol="mqtt", protocol_cfg={})
    obj.__dict__.update(kw)
    obj.getObjectPath = lambda: {"resource": "sensors"}
    return obj


@pytest.fixture()
def env(monkeypatch):
    daylight = SimpleNamespace(state={"daylight": True})
    cfg = {"lights": {}, "groups": {}, "scenes": {}, "sensors": {"1": daylight},
           "behavior_instance": {}, "rules": {},
           "config": {"mqtt": {"enabled": True},
                      "alarm": {"enabled": False, "lasttriggered": 0, "email": "a@b"}}}
    mqtt = _load_mqtt(cfg)
    rec = SimpleNamespace(cfg=cfg, mqtt=mqtt, devices={}, rules=MagicMock(),
                          behavior=MagicMock(), state_updates=[], post=MagicMock(),
                          threads=[], group_events=[])
    monkeypatch.setattr(mqtt, "getObject", lambda name: rec.devices.get(name, False))
    monkeypatch.setattr(mqtt, "rulesProcessor", rec.rules)
    monkeypatch.setattr(mqtt, "checkBehaviorInstances", rec.behavior)
    monkeypatch.setattr(mqtt, "on_state_update", lambda msg: rec.state_updates.append(msg.topic))
    monkeypatch.setattr(mqtt.requests, "post", rec.post)
    monkeypatch.setattr(mqtt, "streamGroupEvent", lambda dev, st: rec.group_events.append(dict(st)))
    monkeypatch.setattr(mqtt, "Thread",
                        lambda target, args: SimpleNamespace(start=lambda: rec.threads.append(target)))
    return rec


def _motion_setup(env, light_cfg=None):
    motion = _sensor()
    light = _sensor(type="ZLLLightLevel", state={"dark": True},
                    config={"tholddark": 10000}, protocol_cfg=light_cfg or {"lightSensor": "off"})
    temp = _sensor(type="ZLLTemperature")
    env.devices["hall"] = motion
    env.mqtt.findLightSensor = lambda dev: light
    env.mqtt.findTempSensor = lambda dev: temp
    return motion, light, temp


class TestDisabled:
    def test_mqtt_disabled_ignores_message(self, env):
        env.cfg["config"]["mqtt"]["enabled"] = False
        env.devices["hall"] = _sensor()
        env.mqtt.on_message(None, None, _msg("zigbee2mqtt/hall", {"occupancy": True}))
        assert env.state_updates == []
        env.rules.assert_not_called()


class TestMotionSensor:
    def test_lux_sets_lightlevel_and_presence(self, env):
        motion, light, temp = _motion_setup(env)
        env.mqtt.on_message(None, None, _msg("zigbee2mqtt/hall",
                                             {"occupancy": True, "illuminance_lux": 1000, "temperature": 21.5}))
        assert motion.state["presence"] is True
        assert light.state["lightlevel"] == 30000
        assert light.state["dark"] is False
        assert light.state["daylight"] is True
        assert "dark" in light.dxState
        assert temp.state["temperature"] == 2150
        assert "presence" in motion.dxState
        env.rules.assert_called_once()
        env.behavior.assert_not_called()
        assert env.state_updates == ["zigbee2mqtt/hall"]

    def test_zero_lux_is_dark(self, env):
        motion, light, _ = _motion_setup(env)
        env.mqtt.on_message(None, None, _msg("zigbee2mqtt/hall", {"occupancy": False, "illuminance_lux": 0}))
        assert light.state["lightlevel"] == 0
        assert light.state["dark"] is True
        assert "dark" not in light.dxState

    def test_no_lux_uses_daylight_sensor(self, env):
        _, light, _ = _motion_setup(env, light_cfg={"lightSensor": "on"})
        env.mqtt.on_message(None, None, _msg("zigbee2mqtt/hall", {"occupancy": False}))
        assert light.state["lightlevel"] == 25000
        assert light.state["dark"] is False

    def test_no_lux_no_light_sensor_is_dark(self, env):
        _, light, _ = _motion_setup(env)
        env.mqtt.on_message(None, None, _msg("zigbee2mqtt/hall", {"occupancy": False}))
        assert light.state["lightlevel"] == 6000
        assert light.state["dark"] is True

    def test_alarm_posts_and_records_time(self, env):
        _motion_setup(env)
        env.cfg["config"]["alarm"]["enabled"] = True
        env.mqtt.on_message(None, None, _msg("zigbee2mqtt/hall", {"occupancy": True}))
        env.post.assert_called_once()
        assert env.post.call_args.kwargs["json"] == {"to": "a@b", "sensor": "dev"}
        assert env.cfg["config"]["alarm"]["lasttriggered"] > 0

    def test_battery_is_stored(self, env):
        motion, _, _ = _motion_setup(env)
        env.mqtt.on_message(None, None, _msg("zigbee2mqtt/hall", {"occupancy": False, "battery": 77}))
        assert motion.config["battery"] == 77


class TestSensorEarlyReturns:
    def test_sensor_off_stores_battery_and_stops(self, env):
        dev = _sensor(config={"on": False})
        env.devices["hall"] = dev
        env.mqtt.on_message(None, None, _msg("zigbee2mqtt/hall", {"battery": 50, "occupancy": True}))
        assert dev.config["battery"] == 50
        assert dev.state == {}
        assert env.state_updates == []

    def test_empty_action_stops(self, env):
        dev = _sensor(modelid="other")
        env.devices["hall"] = dev
        env.mqtt.on_message(None, None, _msg("zigbee2mqtt/hall", {"action": ""}))
        assert dev.state == {}
        assert env.state_updates == []

    def test_unknown_device_still_records_state(self, env):
        env.mqtt.on_message(None, None, _msg("zigbee2mqtt/nobody", {"x": 1}))
        assert env.state_updates == ["zigbee2mqtt/nobody"]


class TestButtonLongPress:
    def test_long_press_starts_repeat_thread(self, env):
        dev = _sensor(modelid="TRADFRI on/off switch", type="ZLLSwitch")
        env.devices["dimmer"] = dev
        env.mqtt.on_message(None, None, _msg("zigbee2mqtt/dimmer", {"action": "brightness_up"}))
        assert dev.state["buttonevent"] == 1001
        assert env.threads == [env.mqtt.longPressButton]
        env.behavior.assert_called_once_with(dev)

    def test_z2m_hold_model_gets_no_repeat_thread(self, env):
        dev = _sensor(modelid="RWL021", type="ZLLSwitch")
        env.devices["dimmer"] = dev
        env.mqtt.on_message(None, None, _msg("zigbee2mqtt/dimmer", {"action": "on_hold"}))
        assert env.threads == []
        env.behavior.assert_called_once_with(dev)


def _light():
    obj = SimpleNamespace(state={}, events=[], name="lamp", id_v1="5")
    obj.getObjectPath = lambda: {"resource": "lights"}
    obj.genStreamEvent = lambda st: obj.events.append(dict(st))
    return obj


class TestLight:
    def test_state_and_brightness(self, env):
        lamp = _light()
        env.devices["lamp"] = lamp
        env.mqtt.on_message(None, None, _msg("zigbee2mqtt/lamp", {"state": "ON", "brightness": 127}))
        assert lamp.state == {"reachable": True, "on": True, "bri": 127}
        assert lamp.events == [{"on": {"on": True}},
                               {"on": {"on": True}, "dimming": {"brightness": 50.0}}]
        assert env.group_events == [{"on": {"on": True}, "dimming": {"brightness": 50.0}}]
        assert env.state_updates == ["zigbee2mqtt/lamp"]

    def test_off_without_brightness(self, env):
        lamp = _light()
        env.devices["lamp"] = lamp
        env.mqtt.on_message(None, None, _msg("zigbee2mqtt/lamp", {"state": "OFF"}))
        assert lamp.state == {"reachable": True, "on": False}
        assert lamp.events == [{"on": {"on": False}}]

    def test_no_state_keys(self, env):
        lamp = _light()
        env.devices["lamp"] = lamp
        env.mqtt.on_message(None, None, _msg("zigbee2mqtt/lamp", {"linkquality": 3}))
        assert lamp.state == {"reachable": True}
        assert lamp.events == []
        assert env.group_events == [{}]


class TestBridgeLog:
    def _light(self, mode, on=True):
        lamp = SimpleNamespace(name="lamp", state={"on": on, "reachable": True},
                               config={"startup": {"mode": mode}},
                               protocol_cfg={"command_topic": "zigbee2mqtt/lamp/set"})
        return lamp

    def test_powerfail_restores_state(self, env):
        env.devices["lamp"] = self._light("powerfail", on=False)
        client = MagicMock()
        env.mqtt.on_message(client, None, _msg("zigbee2mqtt/bridge/log",
                                             {"type": "device_announced", "meta": {"friendly_name": "lamp"}}))
        client.publish.assert_called_once_with("zigbee2mqtt/lamp/set", '{"state": "OFF"}')
        assert env.state_updates == []

    def test_announce_without_powerfail_does_nothing(self, env):
        env.devices["lamp"] = self._light("safety")
        client = MagicMock()
        env.mqtt.on_message(client, None, _msg("zigbee2mqtt/bridge/log",
                                             {"type": "device_announced", "meta": {"friendly_name": "lamp"}}))
        client.publish.assert_not_called()

    def test_publish_error_marks_unreachable(self, env):
        lamp = self._light("safety")
        env.devices["lamp"] = lamp
        env.mqtt.on_message(None, None, _msg("zigbee2mqtt/bridge/log",
                                             {"type": "zigbee_publish_error", "meta": {"friendly_name": "lamp"}}))
        assert lamp.state["reachable"] is False


class TestBridgeDevices:
    def test_motion_sensor_is_added(self, env, monkeypatch):
        added = []
        monkeypatch.setattr(env.mqtt, "addHueMotionSensor", lambda *a: added.append(a))
        env.mqtt.on_message(None, None, _msg("zigbee2mqtt/bridge/devices", [
            {"model_id": MOTION_MODEL, "friendly_name": "hall", "ieee_address": "0x01"},
            {"model_id": "unknown", "friendly_name": "x"},
            {"friendly_name": "no model"},
        ]))
        assert added == [("hall", "mqtt", {"modelid": MOTION_MODEL, "lightSensor": "on", "friendly_name": "hall"})]

    def test_known_device_is_not_added_again(self, env, monkeypatch):
        added = []
        monkeypatch.setattr(env.mqtt, "addHueMotionSensor", lambda *a: added.append(a))
        env.devices["hall"] = _sensor()
        env.mqtt.on_message(None, None, _msg("zigbee2mqtt/bridge/devices", [
            {"model_id": MOTION_MODEL, "friendly_name": "hall"}]))
        assert added == []
