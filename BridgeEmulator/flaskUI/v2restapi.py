import configManager
import logManager
from HueObjects import Group, EntertainmentConfiguration, Scene, BehaviorInstance, GeofenceClient, SmartScene, StreamEvent, bridgeEntertainmentId
import uuid
import json
import math
import weakref
from flask_restful import Resource
from flask import request
from services.entertainment import entertainmentService
from services.updateManager import bridge_software_version
from threading import Thread, Event
from functions.core import nextFreeId
from datetime import datetime, timezone
from functions.scripts import behaviorScripts
from lights.discover import scanForLights
from functions.daylightSensor import daylightSensor

logging = logManager.logger.get_logger(__name__)

bridgeConfig = configManager.bridgeConfig.yaml_config

# Longest wait of an entertainment start for the DTLS server (was a fixed 1 s).
ENTERTAINMENT_READY_TIMEOUT = 1.0

v2Resources = {"light": {}, "scene": {}, "smart_scene": {}, "grouped_light": {}, "room": {}, "zone": {
}, "entertainment": {}, "entertainment_configuration": {}, "zigbee_connectivity": {}, "zigbee_device_discovery": {}, "device": {}, "device_power": {},
"geofence_client": {}, "motion": {}, "light_level": {}, "temperature": {}, "relative_rotary": {}, "button": {}, "contact": {}}


def stopSmartScenesOn(group):
    """A scene recalled on a group replaces any smart scene running on it."""
    from functions.scripts import findGroup
    for smart_scene in bridgeConfig["smart_scene"].values():
        if smart_scene.state == "active" and smart_scene.group and findGroup(smart_scene.group["rid"]) is group:
            smart_scene.stop()
            configManager.bridgeConfig.mark_dirty("smart_scene")


def getObject(element, v2uuid):
    if element in ["behavior_instance"]:
        return bridgeConfig[element].get(v2uuid, False)
    elif element in v2Resources and v2uuid in v2Resources[element]:
        logging.debug("Cache Hit for " + element)
        return v2Resources[element][v2uuid]()
    elif element in ["light", "scene", "grouped_light", "smart_scene"]:
        for v1Element in ["lights", "groups", "scenes", "smart_scene"]:
            for key, obj in bridgeConfig[v1Element].items():
                if obj.id_v2 == v2uuid:
                    v2Resources[element][v2uuid] = weakref.ref(obj)
                    logging.debug("Cache Miss " + element)
                    return obj
    elif element in ["entertainment"]:
        for key, obj in bridgeConfig["lights"].items():
            if str(uuid.uuid5(uuid.NAMESPACE_URL, obj.id_v2 + 'entertainment')) == v2uuid:
                v2Resources[element][v2uuid] = weakref.ref(obj)
                return obj
    else:
        for v1Element in ["lights", "groups", "scenes", "sensors", "geofence_clients"]:
            for key, obj in bridgeConfig[v1Element].items():
                if str(uuid.uuid5(uuid.NAMESPACE_URL, obj.id_v2 + element)) == v2uuid:
                    logging.debug("Cache Miss " + element)
                    v2Resources[element][v2uuid] = weakref.ref(obj)
                    return obj
                elif obj.id_v2 == v2uuid:
                    logging.debug("Cache Miss " + element)
                    v2Resources[element][v2uuid] = weakref.ref(obj)
                    return obj
    logging.warning("getObject element '" + element + "' v2uuid " + v2uuid + " not found!")
    return False


def authorizeV2(headers):
    if "hue-application-key" in headers:
        key = headers["hue-application-key"]
        user = bridgeConfig["apiUsers"].get(key)
        if user is None:
            # Devices that pair through the v2 flow (for example the HDMI Sync
            # Box) send the client key instead of the API username.
            for candidate in bridgeConfig["apiUsers"].values():
                if candidate.matches_key(key):
                    user = candidate
                    break
        if user is not None:
            user.last_use_date = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            return {"user": user, "key": key}
    return []

def v2BridgeEntertainment():
    # The same id as in the bridge device's services and in the stream_proxy
    # node of the entertainment configurations.
    return {"id": bridgeEntertainmentId(bridgeConfig["config"]["bridgeid"]),
            "owner": {
                "rid": str(uuid.uuid5(uuid.NAMESPACE_URL, bridgeConfig["config"]["bridgeid"] + 'device')),
                "rtype": "device"
                },
            "renderer": False,
            "proxy": True,
            "equalizer": False,
            "max_streams": 1,
            "type": "entertainment"
            }



def v2HomeKit():
    return {"id": str(uuid.uuid5(uuid.NAMESPACE_URL, bridgeConfig["config"]["bridgeid"] + 'homekit')),
            "status": "unpaired",
            "status_values": [
                "pairing",
                "paired",
                "unpaired"
            ],
        "type": "homekit"
    }


def v2BridgeZigBee():
    return {"id": str(uuid.uuid5(
        uuid.NAMESPACE_URL, bridgeConfig["config"]["bridgeid"] + 'zigbee_connectivity')),
            "owner": {
                "rid": str(uuid.uuid5(uuid.NAMESPACE_URL, bridgeConfig["config"]["bridgeid"] + 'device')),
                "rtype": "device"
                },
            "status": "connected",
            "mac_address": bridgeConfig["config"]["mac"][:8] + ":01:01:" +  bridgeConfig["config"]["mac"][9:],
            "channel": {
                "value": "channel_25",
                "status": "set"
                },
            "type": "zigbee_connectivity"
            }

def v2BridgeZigBeeDiscovery():
    return{"id": str(uuid.uuid5(
        uuid.NAMESPACE_URL, bridgeConfig["config"]["bridgeid"] + 'zigbee_device_discovery')),
        "owner": {
            "rid": str(uuid.uuid5(uuid.NAMESPACE_URL, bridgeConfig["config"]["bridgeid"] + 'device')),
            "rtype": "device"
        },
        "action": {
            "action_type_values": [
                "search"
            ]
        },
        "status": bridgeConfig["config"]["zigbee_device_discovery_info"]["status"],
        "type": "zigbee_device_discovery",
        }


def v2GeofenceClient():
    user = authorizeV2(request.headers)
    result = {
      "id": str(uuid.uuid5(uuid.NAMESPACE_URL, user["key"])),
      "name": user["user"].name,
      "type": "geofence_client"
    }
    return result


def v2BridgeHome():
    result = {}
    result["children"] = []
    result["children"].append({"rid": str(uuid.uuid5(uuid.NAMESPACE_URL, bridgeConfig["config"]["bridgeid"] + 'device')), "rtype": "device"})
    #result["grouped_services"] = []
    #if len(bridgeConfig["lights"]) > 0:
    #    result["grouped_services"].append({
    #        "rid": bridgeConfig["groups"]["0"].id_v2,
    #        "rtype": "grouped_light"
    #    })
    result["id"] = str(uuid.uuid5(uuid.NAMESPACE_URL,
                                  bridgeConfig["groups"]["0"].id_v2 + 'bridge_home'))
    result["id_v1"] = "/groups/0"
    result["services"] = []
    result["type"] = "bridge_home"
    for key, light in bridgeConfig["lights"].items():
        result["services"].append(light.getBridgeHome())
        result["children"].append({"rid": light.getDevice()["id"], "rtype": "device"})
    for key, group in bridgeConfig["groups"].items():
        if group.type == "Room":
            result["children"].append({"rid": group.getV2Room()["id"], "rtype": "room"})
    for key, sensor in bridgeConfig["sensors"].items():
        if sensor.getBridgeHome():
            result["services"].append(sensor.getBridgeHome())
    result["services"].append({"rid": bridgeConfig["groups"]["0"].id_v2 ,"rtype": "grouped_light"})
    return result


def v2Bridge():
    bridge_id = bridgeConfig["config"]["bridgeid"]
    return {
        "bridge_id": bridge_id.lower(),
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, bridge_id + 'bridge')),
        "owner": {"rid": str(uuid.uuid5(uuid.NAMESPACE_URL, bridge_id + 'device')), "rtype": "device"},
        "time_zone": {"time_zone": bridgeConfig["config"]["timezone"]},
        "type": "bridge"
    }

def geoLocation():
    return {
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, bridgeConfig["config"]["bridgeid"] + 'geolocation')),
        "is_configured": bridgeConfig["sensors"]["1"].config["configured"],
        "sun_today": {
            "sunset_time": bridgeConfig["sensors"]["1"].config["sunset"] if "lat" in bridgeConfig["sensors"]["1"].protocol_cfg else "",
            "day_type": "normal_day"
        },
        "type": "geolocation"
    }


def v2BridgeDevice():
    config = bridgeConfig["config"]
    bridge_id = config["bridgeid"]
    # A real bridge has no id_v1 on its device and bridge resources.
    result = {"id": str(uuid.uuid5(uuid.NAMESPACE_URL, bridge_id + 'device')), "type": "device"}
    result["metadata"] = {"archetype": "bridge_v2", "name": config["name"]}
    result["identify"] = {}
    result["product_data"] = {
        "certified": True,
        "manufacturer_name": "Signify Netherlands B.V.",
        "model_id": "BSB002",
        "product_archetype": "bridge_v2",
        "product_name": "Philips hue",
        "software_version": bridge_software_version(config["apiversion"], config["swversion"])
    }
    result["services"] = [
        {"rid": str(uuid.uuid5(uuid.NAMESPACE_URL, bridge_id + 'bridge')), "rtype": "bridge"},
        {"rid": str(uuid.uuid5(uuid.NAMESPACE_URL, bridge_id + 'zigbee_connectivity')), "rtype": "zigbee_connectivity"},
        {"rid": str(uuid.uuid5(uuid.NAMESPACE_URL, bridge_id + 'zigbee_device_discovery')), "rtype": "zigbee_device_discovery"},
        {"rid": bridgeEntertainmentId(bridge_id), "rtype": "entertainment"}
    ]
    return result

def v2DiyHueBridge():
    bridge_id = bridgeConfig["config"]["bridgeid"]
    return {
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, bridge_id + 'diyhue')),
        "id_v1": "",
        "owner": {"rid": str(uuid.uuid5(uuid.NAMESPACE_URL, bridge_id + 'device')), "rtype": "device"},
        "type": "diyhue",
        "hue_essentials_key": bridgeConfig["config"]["Hue Essentials key"], 
        "remote_api_enabled": bridgeConfig["config"]["Remote API enabled"],
        "remote_discovery": bridgeConfig["config"]["discovery"]
    }

# diyhue resource property -> bridge config key; hue_essentials_key is read-only
DIYHUE_WRITABLE = {"remote_api_enabled": "Remote API enabled", "remote_discovery": "discovery"}

def _v2Error(description, status):
    return {"errors": [{"description": description}], "data": []}, status

ENTERTAINMENT_CONFIGURATION_TYPES = ("screen", "monitor", "music", "3dspace", "other")

def _isCoordinate(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

def entertainmentConfigurationChanges(area, putDict):
    """Validate an entertainment configuration for POST (area is None) or PUT.

    Returns (attributes, locations, error). locations is the new member list as
    [(light, positions, factor)], or None when the request does not change it.
    service_locations is the complete member list: members that stay keep
    their place (and channel order), new ones follow in request order.
    """
    attributes = {}
    if "metadata" in putDict:
        metadata = putDict["metadata"]
        if not isinstance(metadata, dict):
            return None, None, _v2Error("metadata must be an object", 400)
        if "name" in metadata:
            if not isinstance(metadata["name"], str) or not metadata["name"].strip():
                return None, None, _v2Error("metadata.name must be a non-empty string", 400)
            attributes["name"] = metadata["name"]
    if "configuration_type" in putDict:
        if putDict["configuration_type"] not in ENTERTAINMENT_CONFIGURATION_TYPES:
            return None, None, _v2Error("invalid configuration_type", 400)
        attributes["configuration_type"] = putDict["configuration_type"]
    if "locations" not in putDict:
        return attributes, None, None
    serviceLocations = putDict["locations"].get("service_locations") if isinstance(putDict["locations"], dict) else None
    if not isinstance(serviceLocations, list) or (area is not None and not serviceLocations):
        return None, None, _v2Error("locations.service_locations must list the entertainment services", 400)
    requested = {}
    for element in serviceLocations:
        service = element.get("service") if isinstance(element, dict) else None
        light = False
        if isinstance(service, dict) and service.get("rtype") == "entertainment":
            light = getObject("entertainment", service.get("rid"))
        if not light:
            return None, None, _v2Error("unknown entertainment service in locations", 400)
        if light in requested:
            return None, None, _v2Error("entertainment service listed twice in locations", 400)
        positions = element.get("positions")
        if positions is None and "position" in element:  # older clients send a single position
            positions = [element["position"]]
        if not isinstance(positions, list) or not positions or not all(
                isinstance(position, dict) and all(_isCoordinate(position.get(axis)) for axis in "xyz") for position in positions):
            return None, None, _v2Error("positions need finite numbers x, y and z", 400)
        factor = area.equalization_factors.get(light, 1) if area is not None else 1
        if "equalization_factor" in element:
            try:
                factor = EntertainmentConfiguration.equalization_factor(element["equalization_factor"])
            except ValueError as error:
                return None, None, _v2Error(str(error), 400)
        requested[light] = ([{axis: position[axis] for axis in "xyz"} for position in positions], factor)
    if area is None:
        return attributes, [(light, *values) for light, values in requested.items()], None
    current = [(ref(), area.locations.get(ref()), area.equalization_factors.get(ref(), 1))
               for ref in area.lights if ref()]
    order = [light for light, _, _ in current if light in requested]
    order += [light for light in requested if light not in order]
    locations = [(light, *requested[light]) for light in order]
    if locations == current:
        return attributes, None, None
    if area.stream["active"]:
        # The running stream maps its channels to these lights.
        return None, None, _v2Error("Cannot change the locations of an entertainment configuration while it is streaming", 409)
    return attributes, locations, None

def getDiyHue(resourceid):
    if "user" not in authorizeV2(request.headers):
        return "", 403
    resource = v2DiyHueBridge()
    if resourceid != resource["id"]:
        return _v2Error("Not Found", 404)
    return {"errors": [], "data": [resource]}

def putDiyHue(resourceid=None):
    """PUT /clip/v2/resource/diyhue[/<id>]: change the diyHue specific settings."""
    if "user" not in authorizeV2(request.headers):
        return "", 403
    resource = v2DiyHueBridge()
    if resourceid is not None and resourceid != resource["id"]:
        return _v2Error("Not Found", 404)
    putDict = request.get_json(force=True, silent=True)
    if not isinstance(putDict, dict) or not putDict:
        return _v2Error("Body must be a JSON object", 400)
    for key, value in putDict.items():
        if key not in DIYHUE_WRITABLE:
            return _v2Error("Property " + key + " can not be changed", 400)
        if not isinstance(value, bool):
            return _v2Error("Property " + key + " must be a boolean", 400)
    for key, value in putDict.items():
        bridgeConfig["config"][DIYHUE_WRITABLE[key]] = value
    configManager.bridgeConfig.mark_dirty("config")
    event = {"id": resource["id"], "id_v1": "", "type": "diyhue"}
    event.update(putDict)
    StreamEvent({"creationtime": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                 "data": [event],
                 "id": str(uuid.uuid4()),
                 "type": "update"})
    return {"errors": [], "data": [{"rid": resource["id"], "rtype": "diyhue"}]}

class AuthV1(Resource):
    def get(self):
        authorisation = authorizeV2(request.headers)
        if "user" in authorisation:
            logging.debug("Auth 200")
            return {}, 200, {'hue-application-id': authorisation["key"]}

        else:
            logging.info("Auth 403")
            return '', 403


class ClipV2(Resource):
    def get(self):
        authorisation = authorizeV2(request.headers)
        if "user" not in authorisation:
            return "", 403
        data = []
        # homekit
        data.append(v2HomeKit())
        # device
        data.append(v2BridgeDevice())
        for key, light in bridgeConfig["lights"].items():
            data.append(light.getDevice())
        for key, sensor in bridgeConfig["sensors"].items():
            if sensor.getDevice() != None:
                data.append(sensor.getDevice())
        # bridge
        data.append(v2Bridge())
        data.append(v2DiyHueBridge())
        # zigbee
        data.append(v2BridgeZigBee())
        for key, light in bridgeConfig["lights"].items():
            data.append(light.getZigBee())
        for key, sensor in bridgeConfig["sensors"].items():
            if sensor.getZigBee() != None:
                data.append(sensor.getZigBee())
        data.append(v2BridgeZigBeeDiscovery())
        # entertainment
        data.append(v2BridgeEntertainment())
        for key, light in bridgeConfig["lights"].items():
            data.append(light.getV2Entertainment())
        # scenes
        for key, scene in bridgeConfig["scenes"].items():
            data.append(scene.getV2Api())
        # smart_scene
        for key, smartscene in bridgeConfig["smart_scene"].items():
            data.append(smartscene.getV2Api())
        # lights
        for key, light in bridgeConfig["lights"].items():
            data.append(light.getV2Api())
        # room
        for key, group in bridgeConfig["groups"].items():
            if group.type == "Room":
                data.append(group.getV2Room())
            elif group.type == "Zone":
                data.append(group.getV2Zone())
        # behavior_instance
        for key, instance in bridgeConfig["behavior_instance"].items():
            data.append(instance.getV2Api())
        # entertainment_configuration
        for key, group in bridgeConfig["groups"].items():
            if group.type == "Entertainment":
                data.append(group.getV2Api())
        # group
            else:
                data.append(group.getV2GroupedLight())
        # bridge home
        data.append(v2BridgeHome())
        data.append(v2GeofenceClient())
        data.append(geoLocation())
        for script in behaviorScripts():
            data.append(script)
        for key, sensor in bridgeConfig["sensors"].items():
            motion = sensor.getMotion()
            if motion != None:
                data.append(motion)
            buttons = sensor.getButtons()
            if len(buttons) != 0:
                for button in buttons:
                    data.append(button)
            power = sensor.getDevicePower()
            if power != None:
                data.append(power)
            rotarys = sensor.getRotary()
            if len(rotarys) != 0:
                for rotary in rotarys:
                    data.append(rotary)
            temperature = sensor.getTemperature()
            if temperature != None:
                data.append(temperature)
            lightlevel = sensor.getLightlevel()
            if lightlevel != None:
                data.append(lightlevel)

        return {"errors": [], "data": data}


def v2ResourceFromCollection(resource, resourceid):
    """Find a resource by id in its collection. Covers the resources of the
    bridge itself (bridge, device, zigbee_connectivity, entertainment ...),
    which getObject does not resolve."""
    response = ClipV2Resource().get(resource)
    if isinstance(response, dict):
        for item in response.get("data", []):
            if item.get("id") == resourceid:
                return item
    return None


class ClipV2Resource(Resource):
    def get(self, resource):
        # logging.debug(request.headers)
        authorisation = authorizeV2(request.headers)
        if "user" not in authorisation:
            return "", 403
        response = {"data": [], "errors": []}
        if resource == "scene":
            for key, scene in bridgeConfig["scenes"].items():
                response["data"].append(scene.getV2Api())
        elif resource == "smart_scene":
            for key, smartscene in bridgeConfig["smart_scene"].items():
                response["data"].append(smartscene.getV2Api())
        elif resource == "light":
            for key, light in bridgeConfig["lights"].items():
                response["data"].append(light.getV2Api())
        elif resource == "room":
            for key, group in bridgeConfig["groups"].items():
                if group.type == "Room":
                    response["data"].append(group.getV2Room())
        elif resource == "zone":
            for key, group in bridgeConfig["groups"].items():
                if group.type == "Zone":
                    response["data"].append(group.getV2Zone())
        elif resource == "grouped_light":
            for key, group in bridgeConfig["groups"].items():
                response["data"].append(group.getV2GroupedLight())
        elif resource == "zigbee_connectivity":
            for key, light in bridgeConfig["lights"].items():
                zigbee = light.getZigBee()
                if zigbee != None:
                    response["data"].append(zigbee)
            for key, sensor in bridgeConfig["sensors"].items():
                zigbee = sensor.getZigBee()
                if zigbee != None:
                    response["data"].append(zigbee)
            response["data"].append(v2BridgeZigBee())  # the bridge
        elif resource == "entertainment":
            for key, light in bridgeConfig["lights"].items():
                response["data"].append(light.getV2Entertainment())
            response["data"].append(v2BridgeEntertainment())
        elif resource == "entertainment_configuration":
            for key, group in bridgeConfig["groups"].items():
                if group.type == "Entertainment":
                    response["data"].append(group.getV2Api())
        elif resource == "device":
            for key, light in bridgeConfig["lights"].items():
                response["data"].append(light.getDevice())
            for key, sensor in bridgeConfig["sensors"].items():
                device = sensor.getDevice()
                if device != None:
                    response["data"].append(device)
            response["data"].append(v2BridgeDevice())  # the bridge
        elif resource == "zigbee_device_discovery":
            response["data"].append(v2BridgeZigBeeDiscovery())
        elif resource == "bridge":
            response["data"].append(v2Bridge())
        elif resource == "diyhue":
            response["data"].append(v2DiyHueBridge())
        elif resource == "bridge_home":
            response["data"].append(v2BridgeHome())
        elif resource == "homekit":
            response["data"].append(v2HomeKit())
        elif resource == "geolocation":
            response["data"].append(geoLocation())
        elif resource == "behavior_instance":
            for key, instance in bridgeConfig["behavior_instance"].items():
                response["data"].append(instance.getV2Api())
        elif resource == "geofence_client":
            response["data"].append(v2GeofenceClient())
        elif resource == "behavior_script":
            for script in behaviorScripts():
                response["data"].append(script)
        elif resource == "motion":
            for key, sensor in bridgeConfig["sensors"].items():
                motion = sensor.getMotion()
                if motion != None:
                    response["data"].append(motion)
        elif resource == "contact":
            for key, sensor in bridgeConfig["sensors"].items():
                contact = sensor.getContact()
                if contact != None:
                    response["data"].append(contact)
        elif resource == "device_power":
            for key, sensor in bridgeConfig["sensors"].items():
                power = sensor.getDevicePower()
                if power != None:
                    response["data"].append(power)
        elif resource == "button":
            for key, sensor in bridgeConfig["sensors"].items():
                buttons = sensor.getButtons()
                if len(buttons) != 0:
                    for button in buttons:
                        response["data"].append(button)
        elif resource == "relative_rotary":
            for key, sensor in bridgeConfig["sensors"].items():
                rotarys = sensor.getRotary()
                if len(rotarys) != 0:
                    for rotary in rotarys:
                        response["data"].append(rotary)
        elif resource == "temperature":
            for key, sensor in bridgeConfig["sensors"].items():
                temperature = sensor.getTemperature()
                if temperature != None:
                    response["data"].append(temperature)
        elif resource == "light_level":
            for key, sensor in bridgeConfig["sensors"].items():
                lightlevel = sensor.getLightlevel()
                if lightlevel != None:
                    response["data"].append(lightlevel)
        else:
            logging.warning("ClipV2Resource() get '%s' not found in list", resource)
            response["errors"].append({"description": "Not Found"})
            del response["data"]

        return response

    def put(self, resource):
        if resource == "diyhue":  # singleton, like the Hue bridge resource
            return putDiyHue()
        return _v2Error("The method is not allowed for this resource", 405)

    def post(self, resource):
        # logging.debug(request.headers)
        authorisation = authorizeV2(request.headers)
        if "user" not in authorisation:
            return "", 403
        apiUser = authorisation["user"]
        postDict = request.get_json(force=True)
        logging.info(postDict)
        newObject = None
        if resource == "scene":
            new_object_id = nextFreeId(bridgeConfig, "scenes")
            objCreation = {
                "id_v1": new_object_id,
                "name": postDict["metadata"]["name"],
                "image": postDict["metadata"]["image"]["rid"] if "image" in postDict["metadata"] else None,
                "owner": apiUser,
            }
            if "group" in postDict:
                objCreation["group"] = weakref.ref(
                    getObject(postDict["group"]["rtype"], postDict["group"]["rid"]))
                objCreation["type"] = "GroupScene"
                del postDict["group"]
            elif "lights" in postDict:
                objCreation["type"] = "LightScene"
                objLights = []
                for light in postDict["lights"]:
                    objLights.append(getObject(light["rtype"], light["rid"]))
                objCreation["lights"] = objLights
            objCreation.update(postDict)
            newObject = Scene.Scene(objCreation)
            bridgeConfig["scenes"][new_object_id] = newObject
            configManager.bridgeConfig.mark_dirty("scenes")
            if "actions" in postDict:
                for action in postDict["actions"]:
                    if "target" in action:
                        if action["target"]["rtype"] == "light":
                            lightObj = getObject(
                                "light",  action["target"]["rid"])
                            sceneState = {}
                            scene = action["action"]
                            if "on" in scene:
                                sceneState["on"] = scene["on"]["on"]
                            if "dimming" in scene:
                                sceneState["bri"] = int(
                                    scene["dimming"]["brightness"] * 2.54)
                            if "color" in scene:
                                if "xy" in scene["color"]:
                                    sceneState["xy"] = [
                                        scene["color"]["xy"]["x"], scene["color"]["xy"]["y"]]
                            if "color_temperature" in scene:
                                if "mirek" in scene["color_temperature"]:
                                    sceneState["ct"] = scene["color_temperature"]["mirek"]
                            if "gradient" in scene:
                                sceneState["gradient"] = scene["gradient"]
                            newObject.lightstates[lightObj] = sceneState
            # Persist immediately so the scene survives a bridge restart.
            # The v1 REST API always saved after scene writes; the v2 path was missing this.
            configManager.bridgeConfig.save_config(backup=False, resource="scenes")
        elif resource == "smart_scene":
            new_object_id = nextFreeId(bridgeConfig, "smart_scene")
            objCreation = {
                "id_v1": new_object_id,
                "name": postDict["metadata"]["name"],
                "image": postDict["metadata"]["image"]["rid"] if "image" in postDict["metadata"] else None,
                "action": postDict["recall"]["action"],
                "timeslots": postDict["week_timeslots"][0]["timeslots"],
                "recurrence": postDict["week_timeslots"][0]["recurrence"]
            }
            del postDict["week_timeslots"]
            objCreation.update(postDict)
            newObject = SmartScene.SmartScene(objCreation)
            bridgeConfig["smart_scene"][new_object_id] = newObject
            configManager.bridgeConfig.mark_dirty("smart_scene")
        elif resource == "behavior_instance":
            newObject = BehaviorInstance.BehaviorInstance(postDict)
            bridgeConfig["behavior_instance"][newObject.id_v2] = newObject
            # Persist immediately — behavior instances define which switch buttons do what.
            # Without this save they are lost on restart, breaking all physical controls.
            configManager.bridgeConfig.save_config(backup=False, resource="behavior_instance")
        elif resource == "entertainment_configuration":
            attributes, locations, error = entertainmentConfigurationChanges(None, postDict)
            if error:
                return error
            if "name" not in attributes:
                return _v2Error("metadata.name is required", 400)
            new_object_id = nextFreeId(bridgeConfig, "groups")
            newObject = EntertainmentConfiguration.EntertainmentConfiguration({"id_v1": new_object_id, **attributes})
            if locations:
                newObject.set_service_locations(locations)
            bridgeConfig["groups"][new_object_id] = newObject
            configManager.bridgeConfig.mark_dirty("groups")
            # Fire update so clients see lights/channels added after constructor's initial empty event
            streamMessage = {"creationtime": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "data": [newObject.getV2Api()],
                             "id": str(uuid.uuid4()),
                             "type": "update"}
            StreamEvent(streamMessage)
        elif resource in ["room", "zone"]:
            new_object_id = nextFreeId(bridgeConfig, "groups")
            objCreation = {
                "id_v1": new_object_id,
                "name": postDict["metadata"]["name"],
                "owner": apiUser,
            }
            objCreation["type"] = "Room" if resource == "room" else "Zone"
            if "archetype" in postDict["metadata"]:
                objCreation["icon_class"] = postDict["metadata"]["archetype"].replace("_", " ").capitalize()
            objCreation.update(postDict)
            newObject = Group.Group(objCreation)
            if "children" in postDict:
                for children in postDict["children"]:
                    obj = getObject(
                        children["rtype"], children["rid"])
                    newObject.add_light(obj)

            bridgeConfig["groups"][new_object_id] = newObject
            configManager.bridgeConfig.mark_dirty("groups")
        elif resource == 'geofence_client':
            new_object_id = nextFreeId(bridgeConfig, "geofence_clients")
            objCreation = {
                "id_v1": new_object_id,
                "name": postDict["name"],
                "type": "geofence_client",
                "is_at_home": postDict.get("is_at_home", False)
            }
            newObject = GeofenceClient.GeofenceClient(objCreation)
            bridgeConfig["geofence_clients"][new_object_id] = newObject
            # NOTE: geofence_clients is memory-only — no backing YAML file, no save() method
        else:
            logging.warning("ClipV2Resource() post '%s' not found in list", resource)
            return {
                "errors": [{
                    "description": f"Resource type not supported: {resource}"
                }]
            }, 500

        # return message
        if resource == "entertainment_configuration":
            # The area's own id is derived from id_v2 (id_v2 is its grouped_light)
            rid = newObject.getV2Api()["id"]
        else:
            rid = newObject.id_v2
        returnMessage = {"data": [{
            "rid": rid,
            "rtype": resource}
        ], "errors": []}

        logging.debug(json.dumps(returnMessage, sort_keys=True, indent=4))
        return returnMessage


class ClipV2ResourceId(Resource):
    def get(self, resource, resourceid):
        if resource == "diyhue":
            return getDiyHue(resourceid)
        # logging.debug(request.headers)
        authorisation = authorizeV2(request.headers)
        if "user" not in authorisation:
            return "", 403
        object = getObject(resource, resourceid)
        if not object:
            item = v2ResourceFromCollection(resource, resourceid)
            if item is None:
                return _v2Error("Not Found", 404)
            return {"errors": [], "data": [item]}

        if resource in ["scene", "light", "smart_scene"]:
            return {"errors": [], "data": [object.getV2Api()]}
        elif resource == "room":
            return {"errors": [], "data": [object.getV2Room()]}
        elif resource == "zone":
            return {"errors": [], "data": [object.getV2Zone()]}
        elif resource == "grouped_light":
            return {"errors": [], "data": [object.getV2GroupedLight()]}
        elif resource == "device":
            return {"errors": [], "data": [object.getDevice()]}
        elif resource == "zigbee_connectivity":
            return {"errors": [], "data": [object.getZigBee()]}
        elif resource == "zigbee_device_discovery":
            return {"errors": [], "data": [object.getZigBeeDiscovery()]}
        elif resource == "entertainment":
            return {"errors": [], "data": [object.getV2Entertainment()]}
        elif resource == "entertainment_configuration":
            return {"errors": [], "data": [object.getV2Api()]}
        elif resource == "bridge":
            return {"errors": [], "data": [v2Bridge()]}
        elif resource == "motion":
            return {"errors": [], "data": [object.getMotion()]}
        elif resource == "contact":
            return {"errors": [], "data": [object.getContact()]}
        elif resource == "device_power":
            return {"errors": [], "data": [object.getDevicePower()]}
        elif resource == "button":
            return {"errors": [], "data": [object.getButtons()]}
        elif resource == "relative_rotary":
            return {"errors": [], "data": [object.getRotary()]}
        elif resource == "temperature":
            return {"errors": [], "data": [object.getTemperature()]}
        elif resource == "light_level":
            return {"errors": [], "data": [object.getLightlevel()]}
        else:
            logging.warning("ClipV2ResourceId() get '%s' not found in list", resource)

    def put(self, resource, resourceid):
        if resource == "diyhue":
            return putDiyHue(resourceid)
        logging.debug(request.headers)
        authorisation = authorizeV2(request.headers)
        if "user" not in authorisation:
            return "", 403
        putDict = request.get_json(force=True)
        logging.info(putDict)
        object = getObject(resource, resourceid)
        if not object and v2ResourceFromCollection(resource, resourceid) is None:
            return _v2Error("Not Found", 404)
        if resource == "light":
            object.setV2State(putDict)
        elif resource == "entertainment_configuration":
            attributes, locations, error = entertainmentConfigurationChanges(object, putDict)
            if error:
                return error
            if attributes or locations is not None:
                if locations is not None:
                    object.set_service_locations(locations)
                object.update_attr(attributes)  # sends the update event
                configManager.bridgeConfig.mark_dirty("groups")
            if "action" in putDict:
                if putDict["action"] == "start":
                    if not object.stream["active"]:
                        logging.info("start hue entertainment")
                        object.update_attr({"stream": {"active": True, "owner": authorisation["user"].username, "proxymode": "auto", "proxynode": "/bridge"}})
                        # Answer once the DTLS server listens (the worker sets
                        # the event): the client sends its ClientHello right
                        # after this answer.
                        ready = Event()
                        object.stream["_ready"] = ready
                        Thread(target=entertainmentService, args=[
                               object, authorisation["user"]]).start()
                        ready.wait(ENTERTAINMENT_READY_TIMEOUT)
                elif putDict["action"] == "stop":
                    logging.info("stop entertainment")
                    # active False ends the worker even if _proc is not stored yet.
                    # The worker releases streaming mode and restores the lights.
                    proc = object.stream.get("_proc")
                    if proc:
                        proc.kill()
                    object.update_attr({"stream": {"active": False}})
        elif resource == "scene":
            if "recall" in putDict:
                object.activate(putDict)
                if object.group is not None:
                    stopSmartScenesOn(object.group())
            if "speed" in putDict:
                object.speed = putDict["speed"]
            if "palette" in putDict:
                object.palette = putDict["palette"]
            if "metadata" in putDict:
                object.name = putDict["metadata"]["name"]
                configManager.bridgeConfig.mark_dirty("scenes")
        elif resource == "smart_scene":
            if "recall" in putDict and "action" in putDict["recall"]:
                object.activate(putDict)
            if "transition_duration" in putDict:
                object.speed = putDict["transition_duration"]
            if "week_timeslots" in putDict:
                if "timeslots" in putDict["week_timeslots"][0]:
                    object.timeslots = putDict["week_timeslots"][0]["timeslots"]
                if "recurrence" in putDict["week_timeslots"][0]:
                    object.recurrence = putDict["week_timeslots"][0]["recurrence"]
                configManager.bridgeConfig.mark_dirty("smart_scene")
            if "metadata" in putDict:
                object.name = putDict["metadata"]["name"]
                configManager.bridgeConfig.mark_dirty("smart_scene")
        elif resource == "grouped_light":
            object.setV2Action(putDict)
        elif resource == "geolocation":
            bridgeConfig["sensors"]["1"].protocol_cfg = {
                "lat": putDict["latitude"], "long": putDict["longitude"]}
            bridgeConfig["sensors"]["1"].config["configured"] = True
            configManager.bridgeConfig.mark_dirty("sensors")
            daylightSensor(bridgeConfig["config"]["timezone"], bridgeConfig["sensors"]["1"])
        elif resource == "behavior_instance":
            object.update_attr(putDict)
            # Keep the on-disk config in sync so edits survive a bridge restart.
            configManager.bridgeConfig.save_config(backup=False, resource="behavior_instance")
        elif resource in ["room", "zone"]:
            v1Api = {}
            if "metadata" in putDict:
                if "name" in putDict["metadata"]:
                    v1Api["name"] = putDict["metadata"]["name"]
                if "archetype" in putDict["metadata"]:
                    v1Api["icon_class"] = putDict["metadata"]["archetype"].replace("_", " ").capitalize()
            if "children" in putDict:
                light_ids = set(bridgeConfig["lights"].keys())
                new_light_map = {}
                new_device_children = []
                for child in putDict["children"]:
                    obj = getObject(child["rtype"], child["rid"])
                    if obj and any(obj is bridgeConfig["lights"][k] for k in light_ids):
                        new_light_map[child["rid"]] = obj
                    elif child["rtype"] == "device":
                        new_device_children.append(child["rid"])
                # Remove lights no longer in the new children list, deduplicate
                seen_ids = set()
                deduped = []
                for ref in object.lights:
                    if ref():
                        dev_info = ref().getDevice()
                        if dev_info and dev_info["id"] in new_light_map and dev_info["id"] not in seen_ids:
                            seen_ids.add(dev_info["id"])
                            deduped.append(ref)
                object.lights = deduped
                # Add only lights not already present
                existing_device_ids = set()
                for ref in object.lights:
                    if ref():
                        dev_info = ref().getDevice()
                        if dev_info:
                            existing_device_ids.add(dev_info["id"])
                for rid, obj in new_light_map.items():
                    if rid not in existing_device_ids:
                        object.add_light(obj)
                # Replace non-light device children (switches, sensors) wholesale
                object.device_children = new_device_children
            object.update_attr(v1Api)
            configManager.bridgeConfig.mark_dirty("groups")
        elif resource == 'geofence_client':
            attrs = {}
            if "name" in putDict:
                attrs['name'] = putDict['name']
            if 'is_at_home' in putDict:
                attrs['is_at_home'] = putDict['is_at_home']
            if hasattr(object, 'update_attr') and callable(getattr(object, 'update_attr')):
                object.update_attr(attrs)
        elif resource == "zigbee_device_discovery":
            if putDict["action"]["action_type"] == "search":
                bridgeConfig["config"]["zigbee_device_discovery_info"]["status"] = "active"
                configManager.bridgeConfig.mark_dirty("config")
                Thread(target=scanForLights).start()
        elif resource == "device":
            if "identify" in putDict and putDict["identify"]["action"] == "identify":
                object.setV1State({"alert": "select"})
            if "metadata" in putDict:
                if "name" in putDict["metadata"]:
                    if object:
                        object.name = putDict["metadata"]["name"]
                        configManager.bridgeConfig.mark_dirty("lights")
                    elif resourceid == v2BridgeDevice()["id"]:
                        bridgeConfig["config"]["name"] = putDict["metadata"]["name"]
                        configManager.bridgeConfig.mark_dirty("config")
                        streamMessage = {"creationtime": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                        "data": [{
                                            "id": resourceid,
                                            "metadata": {
                                                "name": bridgeConfig["config"]["name"]
                                                },
                                            "type": "device"
                                        }],
                                        "id": str(uuid.uuid4()),
                                        "type": "update"
                                        }
                        StreamEvent(streamMessage)
        elif resource == "motion":
            if "enabled" in putDict:
                object.update_attr({"config": {"on": putDict["enabled"]}})
                configManager.bridgeConfig.mark_dirty("sensors")
        elif resource == "contact":
            if "enabled" in putDict:
                object.update_attr({"config": {"on": putDict["enabled"]}})
                configManager.bridgeConfig.mark_dirty("sensors")
        else:
            logging.warning("ClipV2ResourceId() put '%s' not found in list", Resource)
            return {
                "errors": [{
                    "description": f"Resource type not supported: {resource}"
                }]
            }, 500

        response = {"data": [{
            "rid": resourceid,
            "rtype": resource
        }], "errors": []}

        return response

    def delete(self, resource, resourceid):
        # logging.debug(request.headers)
        authorisation = authorizeV2(request.headers)
        if "user" not in authorisation:
            return "", 403
        logging.info("delete request for '"+resource+"' "+resourceid)
        object = getObject(resource, resourceid)

        if hasattr(object, 'getObjectPath'):
            # getObjectPath returns V1 resource names (e.g. "lights", "groups")
            # which map directly to CONFIG_FILES keys
            v1_resource = object.getObjectPath()["resource"]
            try:
                del bridgeConfig[v1_resource][object.getObjectPath()["id"]]
                configManager.bridgeConfig.mark_dirty(v1_resource)
            except Exception as e:
                logging.warning("del bridgeConfig[v1_resource][] error, details: %s", e)

        else:
            # V2 resource type (e.g. "room", "smart_scene") — map to V1 key
            try:
                del bridgeConfig[resource][resourceid]
                yaml_resource = configManager.configHandler.Config.V2_TO_V1_RESOURCE.get(resource)
                if yaml_resource:
                    configManager.bridgeConfig.mark_dirty(yaml_resource)
            except Exception as e:
                logging.warning("del bridgeConfig[resource][resourceid] error, details: %s", e)

        # Persist deletions immediately for resources whose in-memory state must
        # survive a bridge restart (scenes, behavior instances).
        if resource == "behavior_instance":
            configManager.bridgeConfig.save_config(backup=False, resource="behavior_instance")
        elif resource == "scene":
            configManager.bridgeConfig.save_config(backup=False, resource="scenes")

        response = {"data": [{
            "rid": resourceid,
            "rtype": resource
        }]}
        return response
