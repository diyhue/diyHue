import logManager
import configManager
import json
import random
from time import sleep
from threading import Thread
from datetime import datetime, timedelta, time, timezone
from functions.request import sendRequest
from functions.daylightSensor import daylightSensor
from functions.scripts import triggerScript
from services import updateManager
from flaskUI.v2restapi import getObject
from copy import deepcopy

bridgeConfig = configManager.bridgeConfig.yaml_config
logging = logManager.logger.get_logger(__name__)

# The BSB002 firmware recalls the last (night) timeslot scene. It does not turn the group off.
def recallTimeslotScene(smart_scene):
    logging.info("execute smart_scene: " + smart_scene.name + " scene: " + str(smart_scene.active_timeslot))
    target = smart_scene.timeslots[smart_scene.active_timeslot]["target"]
    putDict = {"recall": {"action": "active", "duration": smart_scene.speed}}
    getObject(target["rtype"], target["rid"]).activate(putDict)

def _todayIn(days):
    return datetime.now().strftime("%A").lower() in days


def _isNow(moment):
    now = datetime.now()
    return (now.hour, now.minute, now.second) == (moment.hour, moment.minute, moment.second)


def _utcNowNaive():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _sendCommand(obj, delay):
    sendRequest(obj.command["address"], obj.command["method"], json.dumps(obj.command["body"]), 1, delay)


def _splitRandomDelay(localtime):
    """Return (schedule_time, delay). A suffix "A<hh>:<mm>:<ss>" adds a random delay up to that time."""
    if localtime[-9:-8] != "A":
        return localtime, 0
    window = int(localtime[-8:-6]) * 3600 + int(localtime[-5:-3]) * 60 + int(localtime[-2:])
    return localtime[:-9], random.randrange(0, window)


def _parseDuration(text):
    (h, m, s) = text.split(':')
    return timedelta(hours=int(h), minutes=int(m), seconds=int(s))


def _timerExpired(obj, duration):
    return obj.starttime == (_utcNowNaive() - duration).replace(microsecond=0).isoformat()


def _runWeekly(name, obj, schedule_time, delay):
    pices = schedule_time.split('/T')
    weekdayBit = 1 << (6 - datetime.today().weekday())
    if not int(pices[0][1:]) & weekdayBit:
        return
    if pices[1] == datetime.now().strftime("%H:%M:%S"):
        logging.info("execute schedule: " + name + " withe delay " + str(delay))
        _sendCommand(obj, delay)


def _runTimer(name, obj, schedule_time, delay):
    if not _timerExpired(obj, _parseDuration(schedule_time[2:])):
        return
    logging.info("execute timmer: " + name + " withe delay " + str(delay))
    _sendCommand(obj, delay)
    obj.status = "disabled"


def _runRecurringTimer(name, obj, schedule_time, delay):
    if not _timerExpired(obj, _parseDuration(schedule_time[4:])):
        return
    logging.info("execute timmer: " + name + " withe delay " + str(delay))
    obj.starttime = _utcNowNaive().replace(microsecond=0).isoformat()
    _sendCommand(obj, delay)


def _runAbsolute(name, obj, schedule_time, delay):
    if schedule_time != datetime.now().strftime("%Y-%m-%dT%H:%M:%S"):
        return
    logging.info("execute schedule: " + name + " withe delay " + str(delay))
    _sendCommand(obj, delay)
    if obj.autodelete:
        del obj  # This does not remove the schedule from bridgeConfig.


def _runSchedule(name, obj):
    if obj.status != "enabled":
        return
    schedule_time, delay = _splitRandomDelay(obj.localtime)
    if schedule_time.startswith("W"):
        _runWeekly(name, obj, schedule_time, delay)
    elif schedule_time.startswith("PT"):
        _runTimer(name, obj, schedule_time, delay)
    elif schedule_time.startswith("R/PT"):
        _runRecurringTimer(name, obj, schedule_time, delay)
    else:
        _runAbsolute(name, obj, schedule_time, delay)


def _durationDelta(duration):
    return timedelta(
        hours=duration.get("hours", 0),
        minutes=duration.get("minutes", 0),
        seconds=duration.get("seconds", 0))


def _whenTriggerTime(obj):
    """Return the trigger time of a "when" time point, or None when there is no time point."""
    when = obj.configuration["when"]
    if "time_point" not in when or when["time_point"]["type"] != "time":
        return None
    triggerTime = when["time_point"]["time"]
    trigger = datetime(year=1, month=1, day=1, hour=triggerTime["hour"], minute=triggerTime["minute"],
                       second=triggerTime.get("second", 0))
    config = obj.configuration
    if "turn_lights_off_after" in config and obj.active:
        return trigger + _durationDelta(config["turn_lights_off_after"])
    if "fade_in_duration" in config or "turn_lights_off_after" in config:
        # KeyError when only turn_lights_off_after is set. The caller logs it and skips the instance.
        return trigger - _durationDelta(config["fade_in_duration"])
    return trigger


def _runWhen(obj):
    when = obj.configuration["when"]
    if "recurrence_days" in when and not _todayIn(when["recurrence_days"]):
        return
    trigger = _whenTriggerTime(obj)
    if trigger is not None and _isNow(trigger):
        logging.info("execute timmer: " + obj.name)
        Thread(target=triggerScript, args=[obj]).start()


def _timePointAt(when, boundary):
    """Return the time of when[boundary]["time_point"], or None when it is not a time."""
    if boundary not in when or "time_point" not in when[boundary]:
        return None
    point = when[boundary]["time_point"]
    if point["type"] != "time":
        return None
    return time(hour=point["time"]["hour"], minute=point["time"]["minute"], second=point["time"].get("second", 0))


def _runWhenExtended(obj):
    when = obj.configuration["when_extended"]
    if "recurrence_days" in when and not _todayIn(when["recurrence_days"]):
        return
    if obj.active:
        trigger, message = _timePointAt(when, "end_at"), "end routine: "
    else:
        trigger, message = _timePointAt(when, "start_at"), "execute routine: "
    if trigger is not None and _isNow(trigger):
        logging.info(message + obj.name)
        Thread(target=triggerScript, args=[obj]).start()


def _runDuration(obj):
    if obj.active == False and obj.enabled == True:
        logging.info("execute timer: " + obj.name)
        obj.active = True
        Thread(target=triggerScript, args=[obj]).start()


def _runBehaviorInstance(obj):
    if not obj.enabled:
        return
    if "when" in obj.configuration:
        _runWhen(obj)
    elif "when_extended" in obj.configuration:
        _runWhenExtended(obj)
    elif "duration" in obj.configuration:
        _runDuration(obj)


def _sunsetTime():
    daylight = bridgeConfig["sensors"]["1"]
    return daylight.config["sunset"] if "lat" in daylight.protocol_cfg else "21:00:00"


def _slotStartTime(start, sunset):
    if start["kind"] == "time":
        t = start["time"]
        return time(hour=t["hour"], minute=t["minute"], second=t["second"]).strftime("%H:%M:%S")
    if start["kind"] == "sunset":
        return sunset
    return ""


def _resolvedTimeslots(timeslots, sunset):
    """Return a copy of timeslots. Each start_time gets "time" as "HH:MM:SS" and "instance" as its index."""
    slots = deepcopy(timeslots)
    sunset_slot = -1
    for index, slot in enumerate(slots):
        start = slot["start_time"]
        if start["kind"] == "sunset":
            sunset_slot = index
        start_time = _slotStartTime(start, sunset)
        # The slot after the sunset slot starts 30 minutes after sunset when it is earlier than sunset.
        if sunset_slot > 0 and index == sunset_slot + 1 and sunset > start_time:
            start_time = (datetime.strptime(sunset, "%H:%M:%S") + timedelta(minutes=30)).strftime("%H:%M:%S")
        start["time"] = start_time
        start["instance"] = index
    return slots


def _currentTimeslot(slots, fallback):
    ordered = sorted(slots, key=lambda x: datetime.strptime(x["start_time"]["time"], "%H:%M:%S"))
    now = datetime.now().strftime("%H:%M:%S")
    active_timeslot = fallback
    for slot in ordered:
        if now >= slot["start_time"]["time"]:
            active_timeslot = slot["start_time"]["instance"]
    return active_timeslot


def _runSmartScene(obj):
    if not hasattr(obj, "timeslots"):
        return
    sunset = _sunsetTime()
    if hasattr(obj, "recurrence") and not _todayIn(obj.recurrence):
        return
    slots = _resolvedTimeslots(obj.timeslots, sunset)
    active_timeslot = _currentTimeslot(slots, obj.active_timeslot)
    if obj.active_timeslot == active_timeslot:
        return
    obj.active_timeslot = active_timeslot
    if obj.state == "active":
        recallTimeslotScene(obj)


def _checkForUpdates():
    autoinstall = bridgeConfig["config"]["swupdate2"]["autoinstall"]
    if "updatetime" not in autoinstall:
        autoinstall["updatetime"] = "T14:00:00"
    if datetime.now().strftime("T%H:%M:%S") != autoinstall["updatetime"]:
        return
    updateManager.versionCheck()
    updateManager.githubCheck()
    if autoinstall["on"] == True:
        updateManager.githubInstall()


def _hourlyMaintenance():
    """Run at minute 00, second 10 of each hour. Save the configuration and refresh the daylight sensor."""
    now = datetime.now()
    if now.strftime("%M:%S") != "00:10":
        return
    configManager.bridgeConfig.save_config()
    Thread(target=daylightSensor, args=[bridgeConfig["config"]["timezone"], bridgeConfig["sensors"]["1"]]).start()
    if now.strftime("%H") == "23" and now.strftime("%A") == "Sunday":
        configManager.bridgeConfig.save_config(backup=True)


def _runSchedules():
    for name, obj in bridgeConfig["schedules"].items():
        try:
            _runSchedule(name, obj)
        except Exception as e:
            logging.info("Exception while processing the schedule " + name + " | " + str(e))


def _runBehaviorInstances():
    for obj in bridgeConfig["behavior_instance"].values():
        try:
            _runBehaviorInstance(obj)
        except Exception as e:
            logging.info("Exception while processing the behavior_instance " + obj.name + " | " + str(e))


def _runSmartScenes():
    for obj in bridgeConfig["smart_scene"].values():
        try:
            _runSmartScene(obj)
        except Exception as e:
            logging.info("Exception while processing the smart_scene " + obj.name + " | " + str(e))


def runScheduler():
    while True:
        _runSchedules()
        _runBehaviorInstances()
        _runSmartScenes()
        _checkForUpdates()
        _hourlyMaintenance()
        sleep(1)
