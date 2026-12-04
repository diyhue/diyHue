"""
Behavior instance execution engine.

A *behavior instance* is the Hue v2 API concept for a programmable automation
rule attached to a physical device (switch, dial, motion sensor).  Think of it
as a webhook handler: when the bridge sees a sensor event it calls
``checkBehaviorInstances`` which finds every enabled behavior instance that
references that device and executes the configured action.

Supported action types per button:
  - ``time_based_extended``   — recalls a different scene depending on the time of day
  - ``recall_single_extended``— always recalls the same scene
  - ``scene_cycle_extended``  — cycles through a list of scenes on repeated presses
  - ``action: "all_off"``     — turns all lights in the room off
  - ``action: "dim_up/down"`` — adjusts brightness by a fixed step

The rotary encoder on a tap dial switch always maps to brightness dim up/down
(``ZLLRelativeRotary`` sensor type).

Motion sensors (``ZLLPresence``) trigger a time-slot based scene recall on
motion-start and a countdown-then-off on motion-end.
"""

import logManager
import configManager
import uuid
import random
from datetime import datetime
from threading import Thread
from time import sleep, monotonic
logging = logManager.logger.get_logger(__name__)
bridgeConfig = configManager.bridgeConfig.yaml_config

# Dial-to-off then up within this window "recovers" to a minimal level.
ROTARY_RECOVERY_WINDOW = 3
_dial_dimmed_off = {}                # group rid -> monotonic time dialled to off

ROTARY_STEP_RATIO = 1.06             # perceived brightness change per detent (~6%)
ROTARY_STEP_UNIT = 8                 # action_step_size counting as one detent


def rotaryWeberInc(current_bri, device_step, up):
    """Weber (ratio) bri_inc (0-254) for one rotary event: equal perceived step,
    scaled by current brightness and by spin speed (device_step); min ±1."""
    n = max(1.0, device_step / ROTARY_STEP_UNIT)
    cur = max(1, current_bri)
    if up:
        inc = round(cur * (ROTARY_STEP_RATIO ** n - 1))
        return inc if inc >= 1 else 1
    inc = round(cur * (1 - ROTARY_STEP_RATIO ** -n))
    return -inc if inc >= 1 else -1


def findTriggerTime(times):
    numberOfIntervals = len(times)
    now = datetime.now()
    for i in range(numberOfIntervals - 1):
        start = now.replace(hour=times[i]["hour"], minute=times[i]["minute"], second=0)
        end = now.replace(hour=times[i + 1]["hour"], minute=times[i + 1]["minute"], second=0)
        if start <= now <= end:
            return times[i]["actions"]
    return times[-1]["actions"]

        

def callScene(scene):
   logging.info("callling scene " + scene)
   for key, obj in bridgeConfig["scenes"].items():
        if obj.id_v2 == scene:
            obj.activate({"seconds": 1, "minutes": 0})

def findGroup(rid, rtype):
    for key, obj in bridgeConfig["groups"].items():
        if str(uuid.uuid5(uuid.NAMESPACE_URL, obj.id_v2 + rtype)) == rid:
            return obj
    logging.info("Group not found!!!!")

def _noMotionDelay(actionsToExecute):
    after = actionsToExecute.get("after", {})
    return after.get("minutes", 0) * 60 + after.get("seconds", 0)


def _hasAllOff(actionsToExecute):
    return any(action["action"] == "all_off" for action in actionsToExecute.get("recall_single", []))


def threadNoMotion(actionsToExecute, device, group):
    secondsCounter = _noMotionDelay(actionsToExecute)
    while device.state["presence"] == False:
        if secondsCounter == 0 and _hasAllOff(actionsToExecute):
            group.setV1Action({"on": False, "transistiontime": 100})
            logging.info("No motion, turning lights off" )
            return
        secondsCounter -= 1
        sleep(1)
    logging.info("Motion detected, cancel the counter..." )
    

SIMPLE_GROUP_ACTIONS = {
    "all_off": {"on": False},
    "dim_up": {"bri_inc": +30},
    "dim_down": {"bri_inc": -30},
}

# buttonevent % 1000 -> action key, per configuration format.
NEW_FORMAT_BUTTON_ACTIONS = {
    0: "on_initial_press",
    1: "on_long_press",     # hold — fires while held, before release
    2: "on_short_release",
    3: "on_long_release",   # hold_release — fires on release after hold
}
OLD_FORMAT_BUTTON_ACTIONS = {
    0: "on_short_press",
    1: "on_repeat",
    2: "on_short_release",
    3: "on_long_press",
}


class _DialEvent:
    def __init__(self, device):
        self.direction = device.state.get("direction", "clock_wise")
        self.step = device.state.get("rotary_step_size", 8)
        self.transition = device.state.get("rotary_transition", 4)  # centiseconds
        self.now = monotonic()


def _buttonNumber(buttonevent):
    if buttonevent < 2000:
        return 1
    if buttonevent < 3000:
        return 2
    if buttonevent < 4000:
        return 3
    return 4


def _recallScenes(actions):
    for action in actions:
        target = action["action"]
        if "recall" in target and target["recall"]["rtype"] == "scene":
            callScene(target["recall"]["rid"])


def _buttonTimeSlots(slots):
    return [{"hour": s["start_time"]["hour"], "minute": s["start_time"]["minute"], "actions": s["actions"]} for s in slots]


def _motionTimeSlots(slots):
    allSlots = []
    for slot in slots:
        start = slot["start_time"]["time"]
        actions = {"on_motion": slot["on_motion"], "on_no_motion": slot["on_no_motion"]}
        allSlots.append({"hour": start["hour"], "minute": start["minute"], "actions": actions})
    return allSlots


def _whereGroups(where):
    """Yield the group for each "group" entry in where. Can yield None."""
    for resource in where:
        if "group" in resource:
            yield findGroup(resource["group"]["rid"], resource["group"]["rtype"])


def _applySimpleAction(group, act):
    if act in SIMPLE_GROUP_ACTIONS:
        group.setV1Action(dict(SIMPLE_GROUP_ACTIONS[act]))


def _deviceIds(device):
    """All id_v2 values that a behavior instance can use to reference this device."""
    device_ids = {device.id_v2}
    if device.parent_id_v2:
        device_ids.add(device.parent_id_v2)
    if not device.uniqueid:
        return device_ids
    for sensor in bridgeConfig["sensors"].values():
        if sensor.uniqueid == device.uniqueid and sensor.type == device.type:
            device_ids.add(sensor.id_v2)
    return device_ids


def _referencesDevice(instance, device_ids):
    config = instance.configuration
    try:
        if "source" in config:
            ref = config["source"]
        elif "device" in config:
            ref = config["device"]
        else:
            return False
        return ref["rtype"] == "device" and ref["rid"] in device_ids
    except KeyError:
        return False


def _matchingInstances(device):
    device_ids = _deviceIds(device)
    instances = bridgeConfig["behavior_instance"].values()
    return [i for i in instances if i.enabled == True and _referencesDevice(i, device_ids)]


def _newFormatTimeBased(cfg, group):
    any_on = group.update_state()["any_on"]
    if any_on and cfg.get("with_off", {}).get("enabled", False):
        group.setV1Action({"on": False})
        return
    allTimes = _buttonTimeSlots(cfg.get("slots", []))
    _recallScenes(findTriggerTime(allTimes))


def _newFormatAction(action_cfg, group):
    if "time_based_extended" in action_cfg:
        _newFormatTimeBased(action_cfg["time_based_extended"], group)
    elif "recall_single_extended" in action_cfg:
        _recallScenes(action_cfg["recall_single_extended"].get("actions", []))
    elif "scene_cycle_extended" in action_cfg:
        slots = action_cfg["scene_cycle_extended"].get("slots", [])
        if slots:
            callScene(random.choice(slots)[0]["action"]["recall"]["rid"])
    elif "action" in action_cfg:
        _applySimpleAction(group, action_cfg["action"])


def _newFormatButton(device, instance):
    """Per-button configuration format (RDM002 / H56)."""
    buttonevent = device.state.get("buttonevent")
    if buttonevent is None:
        return
    button_key = "button" + str(_buttonNumber(buttonevent))
    if button_key not in instance.configuration:
        return
    button_cfg = instance.configuration[button_key]
    buttonAction = NEW_FORMAT_BUTTON_ACTIONS.get(buttonevent % 1000)
    if buttonAction is None or buttonAction not in button_cfg:
        return
    action_cfg = button_cfg[buttonAction]
    for group in _whereGroups(button_cfg.get("where", [])):
        if group is not None:
            _newFormatAction(action_cfg, group)


def _oldFormatTimeBased(time_based, where):
    """Return True when lights were on and are now off."""
    any_on = False
    for group in _whereGroups(where):
        if group.update_state()["any_on"] == True:
            any_on = True
            group.setV1Action({"on": False})
    if any_on:
        return True
    _recallScenes(findTriggerTime(_buttonTimeSlots(time_based)))
    return False


def _oldFormatButton(device, instance):
    """Hue dimmer switch, old configuration format.

    Return True when the caller must not process more behavior instances.
    """
    buttonevent = device.state["buttonevent"]
    button = str(uuid.uuid5(uuid.NAMESPACE_URL, device.id_v2 + 'button' + str(_buttonNumber(buttonevent))))
    buttons = instance.configuration["buttons"]
    if button not in buttons:
        return False
    buttonAction = OLD_FORMAT_BUTTON_ACTIONS.get(buttonevent % 1000)
    if buttonAction not in buttons[button]:
        return False
    action_cfg = buttons[button][buttonAction]
    if "time_based" in action_cfg:
        return _oldFormatTimeBased(action_cfg["time_based"], instance.configuration["where"])
    if "scene_cycle" in action_cfg:
        callScene(random.choice(action_cfg["scene_cycle"])[0]["action"]["recall"]["rid"])
    elif "action" in action_cfg:
        for group in _whereGroups(instance.configuration["where"]):
            _applySimpleAction(group, action_cfg["action"])
    return False


def _avrBri254(state):
    return round(state.get("avr_bri", 0) / 100 * 254)


def _dimOnItem(group, act, transition):
    """Apply one on_dim_on item. Return True when the item is a known action."""
    if isinstance(act, dict) and act.get("recall", {}).get("rtype") == "scene":
        callScene(act["recall"]["rid"])
        return True
    if act == "last_on":
        group.setV1Action({"on": True, "transitiontime": transition})
        return True
    if act in ("all_off", "home_off"):
        group.setV1Action({"on": False})
        return True
    return act == "do_nothing"


def _dialUpFromOff(group, rotary_cfg, dial):
    """Use on_dim_on (scene, last_on or enum). Else, set the group on at the step level."""
    handled = False
    for item in rotary_cfg.get("on_dim_on", {}).get("recall_single", []):
        if _dimOnItem(group, item.get("action"), dial.transition):
            handled = True
    if not handled:
        group.setV1Action({"on": True, "bri": max(1, dial.step), "transitiontime": dial.transition})


def _dialDown(group, gid, state, rotary_cfg, dial):
    any_on = state.get("any_on", False)
    if any_on and state.get("avr_bri", 0) > 1:
        inc = rotaryWeberInc(_avrBri254(state), dial.step, up=False)
        group.setV1Action({"bri_inc": inc, "transitiontime": dial.transition})
        return
    _dial_dimmed_off[gid] = dial.now                 # arm recovery
    if rotary_cfg.get("on_dim_off", {}).get("action") == "all_off":
        group.setV1Action({"on": False})


def _dialGroup(group, gid, rotary_cfg, dial):
    state = group.update_state()
    if dial.direction == "counter_clock_wise":
        _dialDown(group, gid, state, rotary_cfg, dial)
    elif state.get("any_on", False):
        inc = rotaryWeberInc(_avrBri254(state), dial.step, up=True)
        group.setV1Action({"bri_inc": inc, "transitiontime": dial.transition})
    elif (dial.now - _dial_dimmed_off.pop(gid, 0)) <= ROTARY_RECOVERY_WINDOW:
        # up right after dial-to-off: recover to a minimal level
        group.setV1Action({"on": True, "bri": 1, "transitiontime": dial.transition})
    else:
        _dialUpFromOff(group, rotary_cfg, dial)


def _rotary(device, instance):
    """Hue tap dial switch, rotary part."""
    dial = _DialEvent(device)
    rotary_cfg = instance.configuration.get("rotary", {})
    for resource in rotary_cfg.get("where", []):
        if "group" not in resource:
            continue
        group = findGroup(resource["group"]["rid"], resource["group"]["rtype"])
        if group is not None:
            _dialGroup(group, resource["group"]["rid"], rotary_cfg, dial)


def _presence(device, instance):
    """Motion sensor."""
    motion = device.state["presence"]
    any_on = False
    for group in _whereGroups(instance.configuration["where"]):
        if group.update_state()["any_on"] == True:
            any_on = True
    if "timeslots" not in instance.configuration["when"]:
        return
    actions = findTriggerTime(_motionTimeSlots(instance.configuration["when"]["timeslots"]))
    if motion:
        if not any_on and "recall_single" in actions["on_motion"]:
            _recallScenes(actions["on_motion"]["recall_single"])
        return
    logging.info("no motion")
    if any_on:
        # group is the last group in "where".
        Thread(target=threadNoMotion, args=[actions["on_no_motion"], device, group]).start()


def _runInstance(device, instance):
    """Return True when the caller must not process more behavior instances."""
    if device.type == "ZLLSwitch" and "button1" in instance.configuration:
        _newFormatButton(device, instance)
    elif device.type == "ZLLSwitch":
        return _oldFormatButton(device, instance)
    elif device.type == "ZLLRelativeRotary":
        _rotary(device, instance)
    elif device.type == "ZLLPresence":
        _presence(device, instance)
    return False


def checkBehaviorInstances(device):
    for instance in _matchingInstances(device):
        stop = _runInstance(device, instance)
        if stop:
            return
