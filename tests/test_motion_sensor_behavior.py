"""Motion sensor automations made in the Hue app; "where" can list several rooms.

Run with: PYTHONPATH=BridgeEmulator python -m unittest discover -s tests -v
"""

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

# Reuse the stubbed configManager if another test installed it; never load a
# user's bridge configuration or parse the test runner's CLI arguments.
if not isinstance(sys.modules.get("configManager"), SimpleNamespace):
    sys.modules["configManager"] = SimpleNamespace(bridgeConfig=SimpleNamespace(
        yaml_config={}, mark_dirty=Mock(), save_config=Mock()))

import logManager  # noqa: E402
logManager.logger.configure_logger("CRITICAL")
from functions import behavior_instance  # noqa: E402

# The dict the module actually reads, whichever stub was installed first.
CONFIG = behavior_instance.bridgeConfig
DEVICE_ID = "11111111-1111-1111-1111-111111111111"


def room(any_on):
    group = Mock()
    group.update_state.return_value = {"any_on": any_on}
    return group


class MotionSensorBehaviorTests(unittest.TestCase):
    def setUp(self):
        self._saved = dict(CONFIG)
        self.addCleanup(lambda: (CONFIG.clear(), CONFIG.update(self._saved)))
        self.rooms = {"hall": room(any_on=True), "kitchen": room(any_on=False)}
        for p in (patch.object(behavior_instance, "findGroup", side_effect=lambda rid, rtype: self.rooms.get(rid)),
                  # run the countdown right away, not in a thread
                  patch.object(behavior_instance, "Thread", side_effect=lambda target, args: Mock(start=lambda: target(*args)))):
            p.start()
            self.addCleanup(p.stop)

    def no_motion(self, *rooms):
        config = SimpleNamespace(enabled=True, configuration={
            "source": {"rtype": "device", "rid": DEVICE_ID},
            "where": [{"group": {"rtype": "room", "rid": rid}} for rid in rooms],
            "when": {"timeslots": [{
                "start_time": {"type": "time", "time": {"hour": 0, "minute": 0}},
                "on_motion": {"recall_single": []},
                "on_no_motion": {"after": {"minutes": 0}, "recall_single": [{"action": "all_off"}]}}]}})
        CONFIG.update({"sensors": {}, "behavior_instance": {"1": config}})
        behavior_instance.checkBehaviorInstances(SimpleNamespace(
            type="ZLLPresence", id_v2=DEVICE_ID, parent_id_v2=None, uniqueid=None, state={"presence": False}))

    def test_every_room_is_turned_off(self):
        self.no_motion("hall", "kitchen")
        for name, group in self.rooms.items():
            with self.subTest(room=name):
                group.setV1Action.assert_called_once_with({"on": False, "transitiontime": 100})

    def test_room_that_no_longer_exists_is_skipped(self):
        self.no_motion("hall", "deleted room")
        self.rooms["hall"].setV1Action.assert_called_once_with({"on": False, "transitiontime": 100})

    def test_nothing_is_sent_when_every_room_is_off(self):
        self.no_motion("kitchen")
        self.rooms["kitchen"].setV1Action.assert_not_called()


if __name__ == "__main__":
    unittest.main()
