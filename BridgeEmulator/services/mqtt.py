import logManager
import configManager
import json
import math
import weakref
import ssl
from HueObjects import Sensor
import paho.mqtt.client as mqtt
from datetime import datetime, timezone
from threading import Thread
from time import sleep
from functions.core import nextFreeId
from sensors.discover import addHueMotionSensor
from sensors.sensor_types import sensorTypes, MODEL_ALIASES
from lights.discover import addNewLight
from functions.rules import rulesProcessor
from functions.behavior_instance import checkBehaviorInstances
import requests

logging = logManager.logger.get_logger(__name__)
bridgeConfig = configManager.bridgeConfig.yaml_config
client = mqtt.Client()

devices_ids = {}

# Configuration stuff
discoveryPrefix = "homeassistant"
latestStates = {}
discoveredDevices = {}


motionSensors = ["TRADFRI motion sensor", "lumi.sensor_motion.aq2", "lumi.sensor_motion", "lumi.motion.ac02", "SML001"]
standardSensors = {
    "TRADFRI remote control": {
        "dataConversion": {
            "rootKey": "action",
            "toggle": {"buttonevent": 1002},
            "arrow_right_click": {"buttonevent": 5002},
            "arrow_right_hold": {"buttonevent": 5001},
            "arrow_left_click": {"buttonevent": 4002},
            "arrow_left_hold": {"buttonevent": 4001},
            "brightness_up_click": {"buttonevent": 2002},
            "brightness_up_hold": {"buttonevent": 2001},
            "brightness_down_click": {"buttonevent": 3002},
            "brightness_down_hold": {"buttonevent": 3001},
            "brightness_up_release": {"buttonevent": 2003},
            "brightness_down_release": {"buttonevent": 3003},
            "arrow_left_release": {"buttonevent": 4003},
            "arrow_right_release": {"buttonevent": 5003},
        }
    },
    "TRADFRI on/off switch": {
        "dataConversion": {
            "rootKey": "action",
            "on": {"buttonevent": 1002},
            "off": {"buttonevent": 2002},
            "brightness_up": {"buttonevent": 1001},
            "brightness_down": {"buttonevent": 2001},
            "brightness_stop": {"buttonevent": 3001},
        }
    },
    "TRADFRI wireless dimmer": {
        "dataConversion": {
            "rootKey": "action",
            "rotate_right_quick": {"buttonevent": 1002},
            "rotate_right": {"buttonevent": 2002},
            "rotate_left": {"buttonevent": 3002},
            "rotate_left_quick": {"buttonevent": 4002},
            "rotate_stop": {},
            "": {},
        }
    },
    "RWL021": {
        "dataConversion": {
            "rootKey": "action",
            "on_press": {"buttonevent": 1000},
            "on-press": {"buttonevent": 1000},
            "on_hold": {"buttonevent": 1001},
            "on-hold": {"buttonevent": 1001},
            "on_press_release": {"buttonevent": 1002},
            "on-press-release": {"buttonevent": 1002},
            "on_hold_release": {"buttonevent": 1003},
            "on-hold-release": {"buttonevent": 1003},
            "up_press": {"buttonevent": 2000},
            "up-press": {"buttonevent": 2000},
            "up_hold": {"buttonevent": 2001},
            "up-hold": {"buttonevent": 2001},
            "up_press_release": {"buttonevent": 2002},
            "up-press-release": {"buttonevent": 2002},
            "up_hold_release": {"buttonevent": 2003},
            "up-hold-release": {"buttonevent": 2003},
            "down_press": {"buttonevent": 3000},
            "down-press": {"buttonevent": 3000},
            "down_hold": {"buttonevent": 3001},
            "down-hold": {"buttonevent": 3001},
            "down_press_release": {"buttonevent": 3002},
            "down-press-release": {"buttonevent": 3002},
            "down_hold_release": {"buttonevent": 3003},
            "down-hold-release": {"buttonevent": 3003},
            "off_press": {"buttonevent": 4000},
            "off-press": {"buttonevent": 4000},
            "off_hold": {"buttonevent": 4001},
            "off-hold": {"buttonevent": 4001},
            "off_press_release": {"buttonevent": 4002},
            "off-press-release": {"buttonevent": 4002},
            "off_hold_release": {"buttonevent": 4003},
            "off-hold-release": {"buttonevent": 4003},
        }
    },
    "WXKG01LM": {
        "dataConversion": {
            "rootKey": "action",
            "single": {"buttonevent": 1001},
            "double": {"buttonevent": 1002},
            "triple": {"buttonevent": 1003},
            "quadruple": {"buttonevent": 1004},
            "hold": {"buttonevent": 2001},
            "release": {"buttonevent": 2002},
            "release": {"many": 2003},
        }
    },
    "Remote Control N2": {
        "dataConversion": {
            "rootKey": "action",
            "on": {"buttonevent": 1001},
            "off": {"buttonevent": 2001},
            "brightness_move_up": {"buttonevent": 1002},
            "brightness_stop": {"buttonevent": 1003},
            "brightness_move_down": {"buttonevent": 2002},
            "arrow_left_click": {"buttonevent": 3002},
            "arrow_right_click": {"many": 4002},
        }
    },
    "RDM002": {
        "dataConversion": {
            "rootKey": "action",
            "button_1_press": {"buttonevent": 1000},
            "button_1_hold": {"buttonevent": 1001},
            "button_1_press_release": {"buttonevent": 1002},
            "button_1_hold_release": {"buttonevent": 1003},
            "button_2_press": {"buttonevent": 2000},
            "button_2_hold": {"buttonevent": 2001},
            "button_2_press_release": {"buttonevent": 2002},
            "button_2_hold_release": {"buttonevent": 2003},
            "button_3_press": {"buttonevent": 3000},
            "button_3_hold": {"buttonevent": 3001},
            "button_3_press_release": {"buttonevent": 3002},
            "button_3_hold_release": {"buttonevent": 3003},
            "button_4_press": {"buttonevent": 4000},
            "button_4_hold": {"buttonevent": 4001},
            "button_4_press_release": {"buttonevent": 4002},
            "button_4_hold_release": {"buttonevent": 4003},
            # Two streams per detent. dial_rotate_* (proprietary telemetry) is
            # dropped in on_message; brightness_step_* (standard Level Control,
            # carries action_step_size) is the canonical dim event.
            "dial_rotate_left_step": {"rotaryevent": 1},
            "dial_rotate_left_slow": {"rotaryevent": 2},
            "dial_rotate_left_fast": {"rotaryevent": 2},
            "dial_rotate_right_step": {"rotaryevent": 1},
            "dial_rotate_right_slow": {"rotaryevent": 2},
            "dial_rotate_right_fast": {"rotaryevent": 2},
            "brightness_step_up": {"rotaryevent": 1},
            "brightness_step_down": {"rotaryevent": 1},
            "expectedrotation":90,
            "expectedeventduration":400
        }
    },
    "PTM 215Z": {
        "dataConversion": {
            "rootKey": "action",
            "press_1": {"buttonevent": 1000},
            "release_1": {"buttonevent": 1002},
            "press_2": {"buttonevent": 2000},
            "release_2": {"buttonevent": 2002},
            "press_3": {"buttonevent": 3000},
            "release_3": {"buttonevent": 3002},
            "press_4": {"buttonevent": 4000},
            "release_4": {"buttonevent": 4002},
            "press_1_and_3": {"buttonevent": 1010},
            "release_1_and_3": {"buttonevent": 1003},
            "press_2_and_4": {"buttonevent": 2010},
            "release_2_and_4": {"buttonevent": 2003},
            "press_energy_bar": {"buttonevent": 5000},
        }
    },
}



# WXKG01LM MiJia wireless switch https://www.zigbee2mqtt.io/devices/WXKG01LM.html

# Register the same model aliases used in sensor_types so MQTT auto-discovery
# resolves action mappings by any alternative model id (single source of truth).
for _alias, _canonical in MODEL_ALIASES.items():
    if _canonical in standardSensors:
        standardSensors[_alias] = standardSensors[_canonical]


def getClient():
    return client

def longPressButton(sensor, buttonevent):
    print("running.....")
    logging.info("long press detected")
    sleep(1)
    while sensor.state["buttonevent"] == buttonevent:
        logging.info("still pressed")
        current_time =  datetime.now()
        sensor.dxState["lastupdated"] = current_time
        rulesProcessor(sensor, current_time)
        checkBehaviorInstances(sensor)
        sleep(0.5)
    return

def streamGroupEvent(device, state):
    for id, group in bridgeConfig["groups"].items():
        if id != "0":
            for light in group.lights:
                if light().id_v1 == device.id_v1:
                    group.genStreamEvent(state)


def getObject(friendly_name):
    if friendly_name in devices_ids:
        logging.debug("Cache Hit for " + friendly_name)
        return devices_ids[friendly_name]()
    else:
        for resource in ["sensors", "lights"]:
            for key, device in bridgeConfig[resource].items():
                if device.protocol == "mqtt":
                    if "friendly_name" in device.protocol_cfg and device.protocol_cfg["friendly_name"] == friendly_name:
                        if device.modelid == "SML001" and device.type != "ZLLPresence":
                            continue
                        devices_ids[friendly_name] = weakref.ref(device)
                        logging.debug("Cache Miss " + friendly_name)
                        return device
                    elif "state_topic" in device.protocol_cfg and device.protocol_cfg["state_topic"] == "zigbee2mqtt/" + friendly_name:
                        devices_ids[friendly_name] = weakref.ref(device)
                        logging.debug("Cache Miss " + friendly_name)
                        return device
        logging.debug("Device not found for " + friendly_name)
        return False

# Will get called zero or more times depending on how many lights are available for autodiscovery
def on_autodiscovery_light(msg):
    data = json.loads(msg.payload)
    logging.info("Auto discovery message on: " + msg.topic)
    #logging.debug(json.dumps(data, indent=4))
    discoveredDevices[data['unique_id']] = data
    for key, data in discoveredDevices.items():
        device_new = True
        for light, obj in bridgeConfig["lights"].items():
            if obj.protocol == "mqtt" and obj.protocol_cfg["uid"] == key:
                device_new = False
                obj.protocol_cfg["command_topic"] = data["command_topic"]
                obj.protocol_cfg["state_topic"] = data["state_topic"]
                break

        if device_new:
            lightName = data["device"]["name"] if data["device"]["name"] is not None else data["name"]
            logging.debug("MQTT: Adding light " + lightName)

            # Device capabilities
            keys = data.keys()
            light_xy = "xy" in keys and data["xy"] == True
            light_brightness = "brightness" in keys and data["brightness"] == True
            light_ct = "color_temp" in keys and data["color_temp"] == True

            modelid = None
            if light_xy and light_ct:
                modelid = "LCT015"
            elif light_xy and not light_ct:
                modelid = "LLC010"
            elif light_xy: # Every light as LCT001? Or also support other lights
                modelid = "LCT001"
            elif light_ct:
                modelid = "LTW001"
            elif light_brightness:
                modelid = "LWB010"
            else:
                modelid = "LOM001"
            protocol_cfg = { "uid": data["unique_id"],
                                    "ip":"mqtt",
                                    "state_topic": data["state_topic"],
                                    "command_topic": data["command_topic"],
                                    "mqtt_server": bridgeConfig["config"]["mqtt"]}

            addNewLight(modelid, lightName, "mqtt", protocol_cfg)



def on_state_update(msg):
    logging.debug("MQTT: got state message on " + msg.topic)
    data = json.loads(msg.payload)
    latestStates[msg.topic] = data
    logging.debug(json.dumps(data, indent=4))

# on_message handler (linked to client below)
def getSensorsByIeeeAddr(ieeeAddr):
    """All mqtt sensors that share a Zigbee ieee address (one physical device)."""
    result = []
    for sensor in bridgeConfig["sensors"].values():
        if getattr(sensor, "protocol", None) == "mqtt" and \
                sensor.protocol_cfg.get("ieeeAddr") == ieeeAddr:
            result.append(sensor)
    return result


def renameAndDedupSensors(sensors, friendly_name):
    """
    Rename every sensor of a physical device to `friendly_name` and keep only
    one sensor per type (a renamed Z2M device can otherwise leave stale
    duplicates registered under the old friendly_name).
    """
    byType = {}
    for sensor in sensors:
        byType.setdefault(sensor.type, []).append(sensor)
    for group in byType.values():
        keeper = next((s for s in group
                       if s.protocol_cfg.get("friendly_name") == friendly_name), group[0])
        for sensor in group:
            if sensor is not keeper:
                for sid, obj in list(bridgeConfig["sensors"].items()):
                    if obj is sensor:
                        del bridgeConfig["sensors"][sid]
        keeper.name = friendly_name
        keeper.protocol_cfg["friendly_name"] = friendly_name


LONG_PRESS_EVENTS = (1001, 2001, 3001, 4001, 5001)


def _utcStamp():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _isSupportedSensor(key):
    return "model_id" in key and (key["model_id"] in standardSensors or key["model_id"] in motionSensors)


def _addStandardSensors(key):
    switchId = None
    for sensor_type in sensorTypes[key["model_id"]].keys():
        new_sensor_id = nextFreeId(bridgeConfig, "sensors")
        uniqueid = convertHexToMac(key["ieee_address"]) + "-01-1000"
        protocol_cfg = {"friendly_name": key["friendly_name"], "ieeeAddr": key["ieee_address"], "model": key["definition"]["model"]}
        sensorData = {"name": key["friendly_name"], "protocol": "mqtt", "modelid": key["model_id"], "type": sensor_type, "uniqueid": uniqueid, "protocol_cfg": protocol_cfg, "id_v1": new_sensor_id}
        # link the dial to its sibling switch (its
        # automation is configured on the switch device)
        if sensor_type == "ZLLRelativeRotary" and switchId is not None:
            sensorData["parent_id_v2"] = switchId
        sensor = Sensor.Sensor(sensorData)
        bridgeConfig["sensors"][new_sensor_id] = sensor
        if sensor_type == "ZLLSwitch":
            switchId = sensor.id_v2


def _registerSensor(key):
    existingByIeee = getSensorsByIeeeAddr(key["ieee_address"]) if "ieee_address" in key else []
    if existingByIeee:
        # ieee already registered (e.g. user renamed in Z2M):
        # rename in place and dedupe rather than adding again.
        renameAndDedupSensors(existingByIeee, key["friendly_name"])
        return
    if getObject(key["friendly_name"]) != False:
        return
    logging.info("MQTT: Add new mqtt sensor " + key["friendly_name"])
    if key["model_id"] in standardSensors:
        _addStandardSensors(key)
    else:
        ### TRADFRI Motion Sensor, Xiaomi motion sensor, etc
        logging.info("MQTT: add new motion sensor " + key["model_id"])
        addHueMotionSensor(key["friendly_name"], "mqtt", {"modelid": key["model_id"], "lightSensor": "on", "friendly_name": key["friendly_name"]})


def _onBridgeDevices(devices):
    for key in devices:
        if _isSupportedSensor(key):
            _registerSensor(key)


def _onBridgeLog(client, data):
    light = getObject(data["meta"]["friendly_name"])
    if data["type"] == "device_announced":
        if light.config["startup"]["mode"] == "powerfail":
            logging.info("set last state for " + light.name)
            payload = {"state": "ON" if light.state["on"] else "OFF"}
            client.publish(light.protocol_cfg['command_topic'], json.dumps(payload))
    elif data["type"] == "zigbee_publish_error":
        logging.info(light.name + " is unreachable")
        light.state["reachable"] = False


def _lightLevel(data, lightSensor):
    if "illuminance_lux" in data:
        lux = data["illuminance_lux"]
        hue_lightlevel = int(10000 * math.log10(lux)) if lux != 0 else 0
        return {"dark": hue_lightlevel <= lightSensor.config["tholddark"], "lightlevel": hue_lightlevel}
    if lightSensor.protocol_cfg["lightSensor"] == "on":
        dark = not bridgeConfig["sensors"]["1"].state["daylight"]
        return {"dark": dark, "lightlevel": 6000 if dark else 25000}
    # No light sensor: always dark.
    return {"dark": True, "lightlevel": 6000}


def _updateMotionCompanions(device, data, current_time):
    """Update the light level and temperature sensors of a motion sensor."""
    lightPayload = {"lastupdated": _utcStamp()}
    lightSensor = findLightSensor(device)
    if "temperature" in data:
        tempSensor = findTempSensor(device)
        tempSensor.state = {"temperature": int(data["temperature"] * 100), "lastupdated": _utcStamp()}
    lightPayload.update(_lightLevel(data, lightSensor))
    lightPayload["daylight"] = not lightPayload["dark"]
    if lightPayload["dark"] != lightSensor.state["dark"]:
        lightSensor.dxState["dark"] = current_time
    lightSensor.state.update(lightPayload)


def _checkAlarm(device, data, current_time):
    """Send an email when motion is detected, the alarm is enabled and the last email is older than 300 s."""
    alarm = bridgeConfig["config"]["alarm"]
    if data["occupancy"] and alarm["enabled"] and alarm["lasttriggered"] + 300 < current_time.timestamp():
        logging.info("Alarm triggered, sending email...")
        requests.post("https://diyhue.org/cdn/mailNotify.php", json={"to": alarm["email"], "sensor": device.name}, timeout=10)
        alarm["lasttriggered"] = int(current_time.timestamp())


def _standardConversion(modelid, data):
    conv = standardSensors[modelid]["dataConversion"]
    action = data.get(conv["rootKey"])
    return conv[action] if action in conv else {}


def _rotaryDetails(data, action):
    # Rotary dial: carry the real direction + magnitude from
    # the Hue 0xFC00 frame (Z2M action_direction/action_time)
    # instead of dropping them, so dimming can be proportional.
    details = {
        "direction": "counter_clock_wise" if "down" in action else "clock_wise",
        "rotary_step_size": data.get("action_step_size", 8),
    }
    # honour the device's own ramp time (seconds -> centiseconds)
    if data.get("action_transition_time") is not None:
        details["rotary_transition"] = max(1, int(round(data["action_transition_time"] * 100)))
    return details


def _rotarySibling(device, friendly_name):
    """The dial is a ZLLRelativeRotary sub-sensor that shares the friendly_name of the switch.
    Its state holds the rotary keys. Return it, or device when there is no such sensor."""
    if device.type == "ZLLRelativeRotary":
        return device
    for sensor in bridgeConfig["sensors"].values():
        if sensor.protocol == "mqtt" and sensor.protocol_cfg.get("friendly_name") == friendly_name and sensor.type == "ZLLRelativeRotary":
            return sensor
    return device


def _z2mSendsHold(device):
    # Z2M already emits discrete *_hold repeats for these devices,
    # so don't also start our own long-press repeat thread.
    if device.modelid not in standardSensors:
        return False
    return any(k.endswith("_hold") for k in standardSensors[device.modelid]["dataConversion"])


def _applySensorPayload(device, convertedPayload, current_time):
    for key in convertedPayload.keys():
        if device.state.get(key) != convertedPayload[key]:
            device.dxState[key] = current_time
    device.state.update(convertedPayload)
    logging.debug(convertedPayload)
    buttonevent = convertedPayload.get("buttonevent")
    if buttonevent in LONG_PRESS_EVENTS and not _z2mSendsHold(device):
        Thread(target=longPressButton, args=[device, buttonevent]).start()
    rulesProcessor(device, current_time)
    # Only run automations on a real input event, not on battery/
    # OTA-status messages — otherwise the stale buttonevent still in
    # state would re-fire the last button's scene on every message.
    if "buttonevent" in convertedPayload or "rotaryevent" in convertedPayload:
        checkBehaviorInstances(device)


def _onSensorMessage(device, friendly_name, data, current_time):
    """Return False when the message is dropped. A dropped message does not go to on_state_update."""
    if "battery" in data and isinstance(data["battery"], int):
        device.config["battery"] = data["battery"]
    if device.config["on"] == False:
        return False
    if data.get("action") == "" or data.get("click") == "":
        return False
    convertedPayload = {"lastupdated": _utcStamp()}
    if device.modelid in motionSensors:
        convertedPayload["presence"] = data["occupancy"]
        _updateMotionCompanions(device, data, current_time)
        _checkAlarm(device, data, current_time)
    elif device.modelid in standardSensors:
        convertedPayload.update(_standardConversion(device.modelid, data))
        if "rotaryevent" in convertedPayload:
            action = data.get("action", "")
            # dial_rotate_* is redundant telemetry for the same
            # detent; brightness_step_* is the canonical dim event
            # (it carries the device's exact action_step_size).
            if action.startswith("dial_rotate_"):
                return False
            convertedPayload.update(_rotaryDetails(data, action))
            device = _rotarySibling(device, friendly_name)
    _applySensorPayload(device, convertedPayload, current_time)
    return True


def _onLightMessage(device, data):
    state = {"reachable": True}
    v2State = {}
    if "state" in data:
        state["on"] = data["state"] == "ON"
        v2State.update({"on": {"on": state["on"]}})
        device.genStreamEvent(v2State)
    if "brightness" in data:
        state["bri"] = data["brightness"]
        v2State.update({"dimming": {"brightness": round(state["bri"] / 2.54, 2)}})
        device.genStreamEvent(v2State)
    device.state.update(state)
    streamGroupEvent(device, v2State)


def _onDeviceMessage(msg, data, current_time):
    friendly_name = msg.topic[msg.topic.index("/") + 1:]
    device = getObject(friendly_name)
    if device != False:
        resource = device.getObjectPath()["resource"]
        if resource == "sensors" and not _onSensorMessage(device, friendly_name, data, current_time):
            return
        if resource == "lights":
            _onLightMessage(device, data)
    on_state_update(msg)


def _handleMessage(client, msg):
    current_time = datetime.now()
    logging.debug("MQTT: got state message on " + msg.topic)
    data = json.loads(msg.payload)
    logging.debug(msg.payload)
    if msg.topic.startswith(discoveryPrefix + "/light/"):
        on_autodiscovery_light(msg)
    elif msg.topic == "zigbee2mqtt/bridge/devices":
        _onBridgeDevices(data)
    elif msg.topic == "zigbee2mqtt/bridge/log":
        _onBridgeLog(client, data)
    else:
        _onDeviceMessage(msg, data, current_time)


def on_message(client, userdata, msg):
    if not bridgeConfig["config"]["mqtt"]["enabled"]:
        return
    try:
        _handleMessage(client, msg)
    except Exception as e:
        logging.info("MQTT Exception | " + str(e))

def findLightSensor(sensor):
    lightSensorUID = sensor.uniqueid[:-1] + "0"
    for key, obj in bridgeConfig["sensors"].items():
        if obj.uniqueid == lightSensorUID:
            return obj

def findTempSensor(sensor):
    lightSensorUID = sensor.uniqueid[:-1] + "2"
    for key, obj in bridgeConfig["sensors"].items():
        if obj.uniqueid == lightSensorUID:
            return obj

def convertHexToMac(hexValue):
    s = '{0:016x}'.format(int(hexValue,16))
    s = ':'.join(s[i:i + 2] for i in range(0, 16, 2))
    return s

# on_connect handler (linked to client below)
def on_connect(client, userdata, flags, rc):
    logging.debug("Connected with result code "+str(rc))

    # Subscribing in on_connect() means that if we lose the connection and
    # reconnect then subscriptions will be renewed.
    # Start autodetection on lights
    autodiscoveryTopic = discoveryPrefix + "/light/+/light/config" # + in topic is wildcard
    client.subscribe(autodiscoveryTopic)
    client.subscribe("zigbee2mqtt/+")
    client.subscribe("zigbee2mqtt/bridge/devices")
    client.subscribe("zigbee2mqtt/bridge/log")

def mqttServer():

    logging.info("Starting MQTT service...")
    # ================= MQTT CLIENT Connection========================
    # Set user/password on client if supplied

    if bridgeConfig["config"]["mqtt"]["mqttUser"] != "" and bridgeConfig["config"]["mqtt"]["mqttPassword"] != "":
        client.username_pw_set(bridgeConfig["config"]["mqtt"]["mqttUser"],bridgeConfig["config"]["mqtt"]["mqttPassword"])

    if bridgeConfig["config"]["mqtt"]['discoveryPrefix'] is not None:
        discoveryPrefix = bridgeConfig["config"]["mqtt"]['discoveryPrefix']

    # defaults for TLS and certs
    if 'mqttCaCerts' not in bridgeConfig["config"]["mqtt"]:
        bridgeConfig["config"]["mqtt"]["mqttCaCerts"] = None
    if 'mqttCertfile' not in bridgeConfig["config"]["mqtt"]:
        bridgeConfig["config"]["mqtt"]["mqttCertfile"] = None
    if 'mqttKeyfile' not in bridgeConfig["config"]["mqtt"]:
        bridgeConfig["config"]["mqtt"]["mqttKeyfile"] = None
    if 'mqttTls' not in bridgeConfig["config"]["mqtt"]:
        bridgeConfig["config"]["mqtt"]["mqttTls"] = False
    if 'mqttTlsInsecure' not in bridgeConfig["config"]["mqtt"]:
        bridgeConfig["config"]["mqtt"]["mqttTlsInsecure"] = False
    # TLS set?
    if bridgeConfig["config"]["mqtt"]["mqttTls"]:
        mqttTlsVersion = ssl.PROTOCOL_TLS
        client.tls_set(ca_certs=bridgeConfig["config"]["mqtt"]["mqttCaCerts"], certfile=bridgeConfig["config"]["mqtt"]["mqttCertfile"], keyfile=bridgeConfig["config"]["mqtt"]["mqttKeyfile"], tls_version=mqttTlsVersion)
        # allow insecure
        if bridgeConfig["config"]["mqtt"]["mqttTlsInsecure"]:
            client.tls_insecure_set(bridgeConfig["config"]["mqtt"]["mqttTlsInsecure"])
    # Setup handlers
    client.on_connect = on_connect
    client.on_message = on_message
    # Connect to the server
    client.connect(bridgeConfig["config"]["mqtt"]["mqttServer"], bridgeConfig["config"]["mqtt"]["mqttPort"])

    # start the loop to keep receiving data
    client.loop_forever()
