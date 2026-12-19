
import configManager
import logManager
from flask_restful import Resource
from flask import request
from functions.rules import rulesProcessor
from sensors.discover import addHueMotionSensor, addHueSwitch, addHueRotarySwitch
from datetime import datetime, timezone
from threading import Thread
from time import sleep
from functions.behavior_instance import checkBehaviorInstances

logging = logManager.logger.get_logger(__name__)

bridgeConfig = configManager.bridgeConfig.yaml_config


def noMotion(sensor):
    bridgeConfig["sensors"][sensor].protocol_cfg["threaded"] = True
    logging.info("Monitor the sensor for no motion")

    while (datetime.now() - bridgeConfig["sensors"][sensor].dxState["presence"]).total_seconds() < 60:
        sleep(1)
    bridgeConfig["sensors"][sensor].state["presence"] = False
    current_time = datetime.now()
    bridgeConfig["sensors"][sensor].dxState["presence"] = current_time
    rulesProcessor(bridgeConfig["sensors"][sensor], current_time)
    bridgeConfig["sensors"][sensor].protocol_cfg["threaded"] = False


class Switch(Resource):
    def get(self):
        args = request.args
        if "mac" in args:
            current_time = datetime.now()
            mac = args["mac"]
            if "devicetype" in args:  # device registration if is new
                deviceIsNew = True
                existingdevice = ''
                for device, obj in bridgeConfig["sensors"].items():
                    if "mac" in obj.protocol_cfg and obj.protocol_cfg["mac"] == mac:
                        deviceIsNew = False
                        existingdevice = obj.type
                        break
                if deviceIsNew:
                    if args["devicetype"] in ["ZLLSwitch", "ZGPSwitch"]:
                        sensor = addHueSwitch("", args["devicetype"])
                        sensor.protocol_cfg["mac"] = mac
                        logging.info("%s device registered", args["devicetype"])
                        return {"success": "device registered"}
                    elif args["devicetype"] in ["ZLLTemperature", "ZLLPresence", "ZLLLightLevel"]:
                        sensor = addHueMotionSensor("Hue Motion Sensor", "native", {
                                                    "mac": mac, "threaded": False})
                        logging.info("%s device registered", args["devicetype"])
                        return {"success": "device registered"}
                    elif args["devicetype"] == "ZLLRelativeRotary":
                        sensor = addHueRotarySwitch({"mac": mac})
                        logging.info("%s device registered", args["devicetype"])
                        return {"success": "device registered"}
                    else:
                        logging.info("%s unknown device", args["devicetype"])
                        return {"fail": "unknown device"}
                else:
                    if args["devicetype"] == existingdevice:
                        logging.info("%s device already registerd", args["devicetype"])
                        return {"fail": "device already registerd"}
                    else:
                        logging.info("%s device not registerd as already %s", args["devicetype"], existingdevice)
                        return {"fail": "device not registerd as already "+existingdevice}
            else:
                result = {""}
                for device, obj in bridgeConfig["sensors"].items():
                    try:
                        if "mac" in obj.protocol_cfg:
                            if obj.protocol_cfg["mac"] == mac:
                                if obj.type == "ZLLLightLevel":
                                    #ZLLLightLevel part of ("ZLLLightLevel", "ZLLPresence", "ZLLTemperature")
                                    if "lightlevel" in args:
                                        obj.state["lightlevel"] = int(args["lightlevel"])
                                        obj.dxState["lightlevel"] = current_time
                                        obj.dxState["lastupdated"] = current_time
                                        obj.state["lastupdated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                                        result = {"success": "command applied"}
                                    if "dark" in args:
                                        dark = True if args["dark"] == "true" else False
                                        if obj.state["dark"] != dark:
                                            obj.dxState["dark"] = current_time
                                            obj.state["dark"] = dark
                                            obj.dxState["lastupdated"] = current_time
                                            obj.state["lastupdated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                                            result = {"success": "command applied"}
                                    if "daylight" in args:
                                        daylight = True if args["daylight"] == "true" else False
                                        if obj.state["daylight"] != daylight:
                                            obj.dxState["daylight"] = current_time
                                            obj.state["daylight"] = daylight
                                            obj.dxState["lastupdated"] = current_time
                                            obj.state["lastupdated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                                            result = {"success": "command applied"}
                                    if (not("lightlevel" in args) and not("dark" in args) and not("daylight" in args)
                                            and not("battery" in args) and not("presence" in args)
                                            and not("temperature" in args)):
                                        result = {"fail": "device "+obj.type+" unknown argument"}
                                elif obj.type == "ZLLPresence":
                                    #ZLLPresence part of ("ZLLLightLevel", "ZLLPresence", "ZLLTemperature")
                                    if "battery" in args:
                                        obj.config["battery"] = int(args["battery"])
                                        result = {"success": "command applied"}
                                    if "presence" in args:
                                        presence = True if args["presence"] == "true" else False
                                        if obj.state["presence"] != presence:
                                            obj.state["presence"] = presence
                                            obj.dxState["presence"] = current_time
                                            obj.dxState["lastupdated"] = current_time
                                            obj.state["lastupdated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                                            result = {"success": "command applied"}
                                            if obj.protocol_cfg["threaded"] == False:
                                              Thread(target=noMotion, args=[device]).start()
                                    if (not("lightlevel" in args) and not("dark" in args) and not("daylight" in args)
                                            and not("battery" in args) and not("presence" in args)
                                            and not("temperature" in args)):
                                        result = {"fail": "device "+obj.type+" unknown argument"}
                                elif obj.type == "ZLLTemperature":
                                    #ZLLTemperature part of ("ZLLLightLevel", "ZLLPresence", "ZLLTemperature")
                                    if "temperature" in args:
                                        obj.state["temperature"] = int(args["temperature"])
                                        obj.dxState["temperature"] = current_time
                                        obj.dxState["lastupdated"] = current_time
                                        obj.state["lastupdated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                                        result = {"success": "command applied"}
                                    if (not("lightlevel" in args) and not("dark" in args) and not("daylight" in args)
                                            and not("battery" in args) and not("presence" in args)
                                            and not("temperature" in args)):
                                        result = {"fail": "device "+obj.type+" unknown argument"}
                                elif obj.type in ["ZLLSwitch", "ZGPSwitch"]:
                                    #ZLLSwitch or ZGPSwitch or ZLLSwitch part of ("ZLLRelativeRotary", "ZLLSwitch")
                                    if "button" in args:
                                        obj.update_attr({"state":{"buttonevent":int(args["button"])}})
                                        #obj.state["buttonevent"] = int(args["button"])
                                        obj.dxState["buttonevent"] = current_time
                                        obj.dxState["lastupdated"] = current_time
                                        obj.state["lastupdated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                                        result = {"success": "command applied"}
                                    if "battery" in args:
                                        obj.update_attr({"config":{"battery":int(args["battery"])}})
                                        #obj.config["battery"] = int(args["battery"])
                                        result = {"success": "command applied"}
                                    if (not("button" in args) and not("rotary" in args) and not("battery" in args)):
                                        result = {"fail": "device "+obj.type+" unknown argument"}
                                elif obj.type == "ZLLRelativeRotary":
                                    #ZLLRelativeRotary of ("ZLLRelativeRotary", "ZLLSwitch")
                                    if "rotary" in args:
                                        obj.state["rotaryevent"] = int(args["rotary"])
                                        obj.state["expectedrotation"] = int(args["rotation"])
                                        obj.state["expectedeventduration"] = int(args["duration"])
                                        obj.dxState["rotaryevent"] = current_time
                                        obj.dxState["lastupdated"] = current_time
                                        obj.state["lastupdated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                                        result = {"success": "command applied"}
                                    if (not("button" in args) and not("rotary" in args) and not("battery" in args)):
                                        result = {"fail": "device "+obj.type+" unknown argument"}
                                else:
                                    result = {"fail": "unknown device"}

                                rulesProcessor(obj, current_time)
                                checkBehaviorInstances(obj)

                    except Exception as e:
                        logging.warning(self.name + obj.type + "  error, details: %s", e)
                        result = {"fail": "argument error"}

                if result == {""}:
                    logging.info("fail: device not registered %s", args)
                    result = {"fail": "device not registered"}
                elif result == {"success": "command applied"}:
                    logging.info("%s device", args)
                else:
                    logging.info("fail: device argument %s", args)
                return result

        else:
            logging.info("fail: missing mac address in %s", args)
            return {"fail": "missing mac address"}
