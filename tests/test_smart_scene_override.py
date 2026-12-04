"""
Natural-light smart scene override behaviour, mirroring the BSB002 firmware
script behaviord/scripts/external/hue-smart-scene/src/natural_light.js:

- grouped_light turned off (any origin) or dimmed to 0 via CLIP v2 -> deactivate
- a light of the group turned off via CLIP v2 -> deactivate
- the night (last) timeslot recalls its scene; it does not switch the group off
"""
import json
import uuid
import weakref
from unittest.mock import MagicMock

HEADERS = {"hue-application-key": "testkey"}


def _put(client, path, body):
    return client.put(path, headers=HEADERS, data=json.dumps(body))


def _add_room_with_light(bridge_cfg, group_id="1", light_id="1"):
    from HueObjects.Group import Group
    from HueObjects.Light import Light
    light = Light({"name": "lamp" + light_id, "modelid": "LCT015", "id_v1": light_id,
                   "id_v2": str(uuid.uuid4()), "protocol": "dummy"})
    bridge_cfg["lights"][light_id] = light
    group = Group({"name": "room" + group_id, "id_v1": group_id, "type": "Room",
                   "class": "living_room"})
    group.lights.append(weakref.ref(light))
    bridge_cfg["groups"][group_id] = group
    return group, light


def _add_natural_light(bridge_cfg, group, scene_id="1"):
    from HueObjects.SmartScene import SmartScene
    timeslots = [
        {"start_time": {"kind": "time", "time": {"hour": 7, "minute": 0, "second": 0}},
         "target": {"rid": str(uuid.uuid4()), "rtype": "scene"}},
        {"start_time": {"kind": "time", "time": {"hour": 21, "minute": 0, "second": 0}},
         "target": {"rid": str(uuid.uuid4()), "rtype": "scene"}},
    ]
    smart_scene = SmartScene({
        "name": "Natural light", "id_v1": scene_id, "state": "active",
        "group": {"rid": group.getV2Room()["id"], "rtype": "room"},
        "timeslots": timeslots,
        "recurrence": ["monday", "tuesday", "wednesday", "thursday",
                       "friday", "saturday", "sunday"],
    })
    bridge_cfg["smart_scene"][scene_id] = smart_scene
    return smart_scene


class TestGroupOffDeactivates:
    def test_v2_grouped_light_off(self, app_client, bridge_cfg):
        group, _ = _add_room_with_light(bridge_cfg)
        smart_scene = _add_natural_light(bridge_cfg, group)
        resp = _put(app_client, f"/clip/v2/resource/grouped_light/{group.id_v2}",
                    {"on": {"on": False}})
        assert resp.status_code == 200
        assert smart_scene.state == "inactive"

    def test_v2_grouped_light_brightness_zero(self, app_client, bridge_cfg):
        group, _ = _add_room_with_light(bridge_cfg)
        smart_scene = _add_natural_light(bridge_cfg, group)
        _put(app_client, f"/clip/v2/resource/grouped_light/{group.id_v2}",
             {"dimming": {"brightness": 0}})
        assert smart_scene.state == "inactive"

    def test_v1_group_action_off(self, app_client, bridge_cfg):
        group, _ = _add_room_with_light(bridge_cfg)
        smart_scene = _add_natural_light(bridge_cfg, group)
        app_client.put("/api/testkey/groups/1/action", data=json.dumps({"on": False}))
        assert smart_scene.state == "inactive"

    def test_switch_or_rule_off(self, app_client, bridge_cfg):
        group, _ = _add_room_with_light(bridge_cfg)
        smart_scene = _add_natural_light(bridge_cfg, group)
        group.setV1Action({"on": False})
        assert smart_scene.state == "inactive"

    def test_group_on_keeps_scene_active(self, app_client, bridge_cfg):
        group, _ = _add_room_with_light(bridge_cfg)
        smart_scene = _add_natural_light(bridge_cfg, group)
        _put(app_client, f"/clip/v2/resource/grouped_light/{group.id_v2}",
             {"on": {"on": True}})
        assert smart_scene.state == "active"

    def test_other_group_scene_untouched(self, app_client, bridge_cfg):
        group_a, _ = _add_room_with_light(bridge_cfg, group_id="1", light_id="1")
        group_b, _ = _add_room_with_light(bridge_cfg, group_id="2", light_id="2")
        scene_b = _add_natural_light(bridge_cfg, group_b, scene_id="2")
        group_a.setV1Action({"on": False})
        assert scene_b.state == "active"

    def test_deactivation_emits_sse_update(self, app_client, bridge_cfg):
        import HueObjects
        group, _ = _add_room_with_light(bridge_cfg)
        smart_scene = _add_natural_light(bridge_cfg, group)
        HueObjects.eventstream.clear()
        group.setV1Action({"on": False})
        updates = [item for event in HueObjects.eventstream if event["type"] == "update"
                   for item in event["data"] if item.get("type") == "smart_scene"]
        assert updates == [{"id": smart_scene.id_v2, "id_v1": "/smart_scene/1",
                            "type": "smart_scene", "state": "inactive"}]


class TestLightOffDeactivates:
    def test_v2_light_off(self, app_client, bridge_cfg):
        group, light = _add_room_with_light(bridge_cfg)
        smart_scene = _add_natural_light(bridge_cfg, group)
        resp = _put(app_client, f"/clip/v2/resource/light/{light.id_v2}",
                    {"on": {"on": False}})
        assert resp.status_code == 200
        assert smart_scene.state == "inactive"

    def test_v2_light_color_change_keeps_scene_active(self, app_client, bridge_cfg):
        group, light = _add_room_with_light(bridge_cfg)
        smart_scene = _add_natural_light(bridge_cfg, group)
        _put(app_client, f"/clip/v2/resource/light/{light.id_v2}",
             {"dimming": {"brightness": 50}})
        assert smart_scene.state == "active"


class TestNightTimeslot:
    def test_last_timeslot_recalls_scene_instead_of_off(self, app_client, bridge_cfg, monkeypatch):
        import services.scheduler as scheduler
        group, _ = _add_room_with_light(bridge_cfg)
        smart_scene = _add_natural_light(bridge_cfg, group)
        night_scene = MagicMock()
        monkeypatch.setattr(scheduler, "getObject", lambda rtype, rid: night_scene)
        group_off = MagicMock()
        monkeypatch.setattr(group, "setV1Action", group_off)

        smart_scene.active_timeslot = len(smart_scene.timeslots) - 1
        scheduler.recallTimeslotScene(smart_scene)

        night_scene.activate.assert_called_once_with(
            {"recall": {"action": "active", "duration": smart_scene.speed}})
        group_off.assert_not_called()
        assert smart_scene.state == "active"
