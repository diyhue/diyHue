"""Characterization tests for one tick of services.scheduler.runScheduler."""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

# 2026-12-06 is a Sunday.
SUNDAY = datetime(2026, 12, 6, 7, 30, 0)
MONDAY = datetime(2026, 12, 7, 7, 30, 0)


class _StopLoop(Exception):
    pass


class _FakeThread:
    def __init__(self, started, target, args):
        self._started = started
        self._call = (target, args)

    def start(self):
        self._started.append(self._call)


def _fake_datetime(frozen):
    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen if tz is None else frozen.replace(tzinfo=tz)

        @classmethod
        def today(cls):
            return frozen

    return FakeDatetime


@pytest.fixture()
def tick(app_client, monkeypatch):
    import services.scheduler as scheduler

    cfg = {
        "schedules": {},
        "behavior_instance": {},
        "smart_scene": {},
        "sensors": {"1": SimpleNamespace(protocol_cfg={}, config={})},
        "config": {"timezone": "Europe/Vienna",
                   "swupdate2": {"autoinstall": {"on": False}}},
    }
    rec = SimpleNamespace(cfg=cfg, threads=[], send=MagicMock(),
                          update=MagicMock(), config_manager=MagicMock(),
                          recall=MagicMock())
    monkeypatch.setattr(scheduler, "bridgeConfig", cfg)
    monkeypatch.setattr(scheduler, "sendRequest", rec.send)
    monkeypatch.setattr(scheduler, "updateManager", rec.update)
    monkeypatch.setattr(scheduler, "configManager", rec.config_manager)
    monkeypatch.setattr(scheduler, "recallTimeslotScene", rec.recall)
    monkeypatch.setattr(scheduler, "Thread",
                        lambda target, args: _FakeThread(rec.threads, target, args))

    def stop(_seconds):
        raise _StopLoop()
    monkeypatch.setattr(scheduler, "sleep", stop)

    def run(frozen):
        monkeypatch.setattr(scheduler, "datetime", _fake_datetime(frozen))
        with pytest.raises(_StopLoop):
            scheduler.runScheduler()
        return rec

    rec.run = run
    rec.scheduler = scheduler
    return rec


def _schedule(localtime, status="enabled", starttime=None):
    return SimpleNamespace(
        status=status, localtime=localtime, starttime=starttime, autodelete=False,
        command={"address": "/api/x/groups/1/action", "method": "PUT", "body": {"on": True}})


def _behavior(configuration, active=False, enabled=True):
    return SimpleNamespace(name="routine", enabled=enabled, active=active,
                           configuration=configuration)


def _started_targets(rec):
    return [target for target, _args in rec.threads]


class TestSchedules:
    def test_weekly_fires_on_matching_day_and_time(self, tick):
        # Bit 0 is Sunday: 1 << (6 - weekday()) with weekday() == 6.
        tick.cfg["schedules"]["1"] = _schedule("W001/T07:30:00")
        tick.run(SUNDAY)
        tick.send.assert_called_once_with("/api/x/groups/1/action", "PUT", '{"on": true}', 1, 0)

    def test_weekly_skips_other_day(self, tick):
        tick.cfg["schedules"]["1"] = _schedule("W001/T07:30:00")
        tick.run(MONDAY)
        tick.send.assert_not_called()

    def test_disabled_schedule_does_not_fire(self, tick):
        tick.cfg["schedules"]["1"] = _schedule("W127/T07:30:00", status="disabled")
        tick.run(SUNDAY)
        tick.send.assert_not_called()

    def test_random_delay_is_passed(self, tick, monkeypatch):
        monkeypatch.setattr(tick.scheduler.random, "randrange", lambda lo, hi: hi - 1)
        tick.cfg["schedules"]["1"] = _schedule("W127/T07:30:00A00:01:05")
        tick.run(SUNDAY)
        assert tick.send.call_args.args[4] == 64

    def test_timer_fires_and_disables(self, tick):
        start = (SUNDAY - timedelta(minutes=5)).isoformat()
        obj = _schedule("PT00:05:00", starttime=start)
        tick.cfg["schedules"]["1"] = obj
        tick.run(SUNDAY)
        assert tick.send.call_count == 1
        assert obj.status == "disabled"

    def test_recurring_timer_restarts(self, tick):
        start = (SUNDAY - timedelta(seconds=30)).isoformat()
        obj = _schedule("R/PT00:00:30", starttime=start)
        tick.cfg["schedules"]["1"] = obj
        tick.run(SUNDAY)
        assert tick.send.call_count == 1
        assert obj.starttime == SUNDAY.isoformat()
        assert obj.status == "enabled"

    def test_absolute_time_fires(self, tick):
        tick.cfg["schedules"]["1"] = _schedule("2026-12-06T07:30:00")
        tick.run(SUNDAY)
        assert tick.send.call_count == 1

    def test_bad_schedule_does_not_stop_others(self, tick):
        tick.cfg["schedules"]["bad"] = _schedule("PTgarbage")
        tick.cfg["schedules"]["good"] = _schedule("2026-12-06T07:30:00")
        tick.run(SUNDAY)
        assert tick.send.call_count == 1


def _time_point(hour, minute, second=None):
    t = {"hour": hour, "minute": minute}
    if second is not None:
        t["second"] = second
    return {"type": "time", "time": t}


class TestBehaviorInstances:
    def test_when_time_point_fires(self, tick):
        tick.cfg["behavior_instance"]["1"] = _behavior({"when": {"time_point": _time_point(7, 30)}})
        tick.run(SUNDAY)
        assert _started_targets(tick) == [tick.scheduler.triggerScript]

    def test_when_respects_recurrence_days(self, tick):
        tick.cfg["behavior_instance"]["1"] = _behavior(
            {"when": {"recurrence_days": ["monday"], "time_point": _time_point(7, 30)}})
        tick.run(SUNDAY)
        assert tick.threads == []

    def test_fade_in_starts_early(self, tick):
        tick.cfg["behavior_instance"]["1"] = _behavior(
            {"when": {"time_point": _time_point(7, 40)}, "fade_in_duration": {"minutes": 10}})
        tick.run(SUNDAY)
        assert len(tick.threads) == 1

    def test_turn_off_after_when_active(self, tick):
        tick.cfg["behavior_instance"]["1"] = _behavior(
            {"when": {"time_point": _time_point(7, 0)}, "turn_lights_off_after": {"minutes": 30}},
            active=True)
        tick.run(SUNDAY)
        assert len(tick.threads) == 1

    def test_turn_off_after_inactive_without_fade_in_raises_and_skips(self, tick):
        tick.cfg["behavior_instance"]["1"] = _behavior(
            {"when": {"time_point": _time_point(7, 30)}, "turn_lights_off_after": {"minutes": 30}})
        tick.run(SUNDAY)
        assert tick.threads == []

    def test_when_extended_start_at_when_inactive(self, tick):
        tick.cfg["behavior_instance"]["1"] = _behavior({"when_extended": {
            "start_at": {"time_point": _time_point(7, 30, 0)},
            "end_at": {"time_point": _time_point(8, 0)}}})
        tick.run(SUNDAY)
        assert len(tick.threads) == 1

    def test_when_extended_end_at_when_active(self, tick):
        tick.cfg["behavior_instance"]["1"] = _behavior({"when_extended": {
            "start_at": {"time_point": _time_point(7, 0)},
            "end_at": {"time_point": _time_point(7, 30)}}}, active=True)
        tick.run(SUNDAY)
        assert len(tick.threads) == 1

    def test_when_extended_other_time_does_not_fire(self, tick):
        tick.cfg["behavior_instance"]["1"] = _behavior({"when_extended": {
            "start_at": {"time_point": _time_point(7, 0)}}})
        tick.run(SUNDAY)
        assert tick.threads == []

    def test_duration_starts_once(self, tick):
        obj = _behavior({"duration": {"seconds": 60}})
        tick.cfg["behavior_instance"]["1"] = obj
        tick.run(SUNDAY)
        assert obj.active is True
        assert len(tick.threads) == 1

    def test_disabled_instance_does_nothing(self, tick):
        tick.cfg["behavior_instance"]["1"] = _behavior({"duration": {}}, enabled=False)
        tick.run(SUNDAY)
        assert tick.threads == []


def _slot(kind, hour=0, minute=0, second=0):
    start = {"kind": kind}
    if kind == "time":
        start["time"] = {"hour": hour, "minute": minute, "second": second}
    return {"start_time": start, "target": {"rid": "x", "rtype": "scene"}}


def _smart_scene(timeslots, active_timeslot=0, state="active"):
    return SimpleNamespace(name="natural", timeslots=timeslots,
                           active_timeslot=active_timeslot, state=state)


class TestSmartScenes:
    def test_switches_to_current_slot_and_recalls(self, tick):
        obj = _smart_scene([_slot("time", 6), _slot("time", 7), _slot("time", 22)])
        tick.cfg["smart_scene"]["1"] = obj
        tick.run(SUNDAY)
        assert obj.active_timeslot == 1
        tick.recall.assert_called_once_with(obj)

    def test_inactive_scene_switches_without_recall(self, tick):
        obj = _smart_scene([_slot("time", 6), _slot("time", 7)], state="inactive")
        tick.cfg["smart_scene"]["1"] = obj
        tick.run(SUNDAY)
        assert obj.active_timeslot == 1
        tick.recall.assert_not_called()

    def test_unchanged_slot_does_not_recall(self, tick):
        obj = _smart_scene([_slot("time", 6), _slot("time", 7)], active_timeslot=1)
        tick.cfg["smart_scene"]["1"] = obj
        tick.run(SUNDAY)
        tick.recall.assert_not_called()

    def test_recurrence_excludes_day(self, tick):
        obj = _smart_scene([_slot("time", 6), _slot("time", 7)])
        obj.recurrence = ["monday"]
        tick.cfg["smart_scene"]["1"] = obj
        tick.run(SUNDAY)
        assert obj.active_timeslot == 0

    def test_slot_after_sunset_moves_to_sunset_plus_30(self, tick):
        # Sunset 21:00 (default). Slot 2 at 20:00 moves to 21:30.
        obj = _smart_scene([_slot("time", 6), _slot("sunset"), _slot("time", 20)])
        tick.cfg["smart_scene"]["1"] = obj
        tick.run(datetime(2026, 12, 6, 21, 15, 0))
        assert obj.active_timeslot == 1
        tick.run(datetime(2026, 12, 6, 21, 30, 0))
        assert obj.active_timeslot == 2

    def test_daylight_sensor_sunset_is_used(self, tick):
        tick.cfg["sensors"]["1"] = SimpleNamespace(protocol_cfg={"lat": 1}, config={"sunset": "16:00:00"})
        obj = _smart_scene([_slot("time", 6), _slot("sunset"), _slot("time", 23)])
        tick.cfg["smart_scene"]["1"] = obj
        tick.run(datetime(2026, 12, 6, 16, 0, 0))
        assert obj.active_timeslot == 1


class TestMaintenance:
    def test_default_update_time_is_set(self, tick):
        tick.run(SUNDAY)
        assert tick.cfg["config"]["swupdate2"]["autoinstall"]["updatetime"] == "T14:00:00"
        tick.update.versionCheck.assert_not_called()

    def test_update_check_at_update_time(self, tick):
        tick.cfg["config"]["swupdate2"]["autoinstall"] = {"on": True, "updatetime": "T07:30:00"}
        tick.run(SUNDAY)
        tick.update.versionCheck.assert_called_once()
        tick.update.githubCheck.assert_called_once()
        tick.update.githubInstall.assert_called_once()

    def test_update_check_without_install(self, tick):
        tick.cfg["config"]["swupdate2"]["autoinstall"] = {"on": False, "updatetime": "T07:30:00"}
        tick.run(SUNDAY)
        tick.update.githubInstall.assert_not_called()

    def test_hourly_save_and_daylight(self, tick):
        tick.run(datetime(2026, 12, 7, 9, 0, 10))
        tick.config_manager.bridgeConfig.save_config.assert_called_once_with()
        assert _started_targets(tick) == [tick.scheduler.daylightSensor]

    def test_sunday_23_backup(self, tick):
        tick.run(datetime(2026, 12, 6, 23, 0, 10))
        calls = tick.config_manager.bridgeConfig.save_config.call_args_list
        assert [c.kwargs for c in calls] == [{}, {"backup": True}]
