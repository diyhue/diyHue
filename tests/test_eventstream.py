"""CLIP v2 event stream: fan-out to every client, keepalive, key check, event shape.

Run with: PYTHONPATH=BridgeEmulator:tests python -m unittest test_eventstream
"""
import gc
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

if not isinstance(sys.modules.get("configManager"), SimpleNamespace):
    sys.modules["configManager"] = SimpleNamespace(bridgeConfig=SimpleNamespace(
        yaml_config={}, mark_dirty=Mock(), save_config=Mock()))

import logManager  # noqa: E402
logManager.logger.configure_logger("CRITICAL")
import HueObjects  # noqa: E402
from HueObjects import ApiUser, StreamEvent  # noqa: E402
from HueObjects.EntertainmentConfiguration import EntertainmentConfiguration  # noqa: E402
from HueObjects.Group import Group  # noqa: E402
from flask import Flask  # noqa: E402
from flask_restful import Api  # noqa: E402
from flaskUI import restful, v2restapi  # noqa: E402
from services import eventStreamer  # noqa: E402

PATH = "/eventstream/clip/v2"


def parse(chunk):
    """Return (id, [event]) of one SSE chunk, or the comment text."""
    text = chunk.decode() if isinstance(chunk, bytes) else chunk
    if text.startswith(":"):
        return text
    lines = dict(line.split(": ", 1) for line in text.strip().split("\n"))
    return lines["id"], json.loads(lines["data"])


class EventStreamTests(unittest.TestCase):
    def setUp(self):
        self.config = {"apiUsers": {"appkey": ApiUser.ApiUser("appkey", "Sync app", "CLIENTKEY")}}
        p = patch.object(v2restapi, "bridgeConfig", self.config)
        p.start()
        self.addCleanup(p.stop)
        app = Flask(__name__)
        app.register_blueprint(eventStreamer.stream)
        self.client = app.test_client()
        self.headers = {"hue-application-key": "appkey"}
        # every stream unsubscribes when it is closed (cleanups run last-in first-out)
        self.addCleanup(lambda: self.assertEqual(HueObjects._subscribers, ()))

    def open_stream(self):
        response = self.client.get(PATH, headers=self.headers)
        self.addCleanup(response.close)
        return response, iter(response.response)

    def test_two_clients_get_every_event_exactly_once(self):
        a, chunks_a = self.open_stream()
        b, chunks_b = self.open_stream()
        self.assertEqual(parse(next(chunks_a)), ": hi\n\n")
        self.assertEqual(parse(next(chunks_b)), ": hi\n\n")
        self.assertEqual(len(HueObjects._subscribers), 2)

        sent = [{"id": "e%d" % n, "type": "update", "data": [{"n": n}]} for n in range(3)]
        for event in sent:
            StreamEvent(event)

        with patch.object(eventStreamer, "KEEPALIVE_INTERVAL", 0.05):
            for chunks in (chunks_a, chunks_b):
                received = [parse(next(chunks)) for _ in sent]
                self.assertEqual([events for _, events in received], [[event] for event in sent])
                ids = [event_id for event_id, _ in received]
                self.assertEqual(len(set(ids)), len(ids))
                for event_id in ids:
                    self.assertRegex(event_id, r"^\d+:\d+$")
                # nothing sent twice: the next chunk is a keepalive comment
                self.assertEqual(parse(next(chunks)), ": keepalive\n\n")

        a.close()
        self.assertEqual(len(HueObjects._subscribers), 1)
        StreamEvent({"id": "late", "type": "update", "data": []})
        self.assertEqual(parse(next(chunks_b))[1], [{"id": "late", "type": "update", "data": []}])
        b.close()
        self.assertEqual(HueObjects._subscribers, ())

    def test_keepalive_interval_comes_from_the_config(self):
        self.assertEqual(eventStreamer.keepaliveInterval(), 15)        # no config block at all
        self.config["config"] = {}
        self.assertEqual(eventStreamer.keepaliveInterval(), 15)
        for stored, seconds in ((4, 4), ("4", 4), (2.5, 2.5), (0, 1), (-3, 1), (600, 60),
                                ("soon", 15), (None, 15), ([4], 15)):
            with self.subTest(stored=stored):
                self.config["config"]["eventstream_keepalive"] = stored
                self.assertEqual(eventStreamer.keepaliveInterval(), seconds)

    def test_configured_keepalive_is_used_by_an_open_stream(self):
        self.config["config"] = {"eventstream_keepalive": 1}
        response, chunks = self.open_stream()
        self.assertEqual(parse(next(chunks)), ": hi\n\n")
        with patch.object(eventStreamer, "KEEPALIVE_INTERVAL", 3600):   # the default would never fire here
            self.assertEqual(parse(next(chunks)), ": keepalive\n\n")

    def test_keepalive_without_events_and_no_end(self):
        response, chunks = self.open_stream()
        next(chunks)
        with patch.object(eventStreamer, "KEEPALIVE_INTERVAL", 0.01):
            for _ in range(5):
                self.assertEqual(parse(next(chunks)), ": keepalive\n\n")

    def test_content_type_once(self):
        response, _ = self.open_stream()
        self.assertEqual(response.headers["Content-Type"], "text/event-stream; charset=utf-8")

    def test_key_required(self):
        for headers in ({}, {"hue-application-key": "wrong"}):
            with self.subTest(headers=headers):
                response = self.client.get(PATH, headers=headers)
                self.assertEqual(response.status_code, 403)
        self.assertEqual(HueObjects._subscribers, ())

    def test_client_key_is_accepted(self):
        response = self.client.get(PATH, headers={"hue-application-key": "CLIENTKEY"})
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 200)

    def test_slow_client_queue_drops_oldest(self):
        events = HueObjects.subscribeEvents()
        self.addCleanup(HueObjects.unsubscribeEvents, events)
        with patch.object(HueObjects, "EVENT_QUEUE_SIZE", 3):
            for n in range(5):
                StreamEvent({"n": n})
        self.assertEqual([events.get_nowait()["n"] for _ in range(events.qsize())], [2, 3, 4])

    def test_history_stays_bounded(self):
        for n in range(HueObjects.eventstream.maxlen + 10):
            StreamEvent({"n": n})
        self.assertEqual(len(HueObjects.eventstream), HueObjects.eventstream.maxlen)
        HueObjects.eventstream.clear()


class EntertainmentEventShapeTests(unittest.TestCase):
    def setUp(self):
        HueObjects.eventstream.clear()
        self.addCleanup(HueObjects.eventstream.clear)

    def test_grouped_light_update_keeps_state_inside_data(self):
        area = EntertainmentConfiguration({"name": "TV", "id_v1": "7"})
        HueObjects.eventstream.clear()
        area.genStreamEvent({"on": {"on": True}})
        event = HueObjects.eventstream[-1]
        self.assertNotIn("id_v1", event)
        self.assertNotIn("on", event)
        self.assertEqual(event["data"], [{"id": area.id_v2, "id_v1": "/groups/7",
                                          "type": "grouped_light", "on": {"on": True}}])

    def test_delete_events_carry_id_v1_inside_data(self):
        area = EntertainmentConfiguration({"name": "TV", "id_v1": "8"})
        area_id = area.getV2Api()["id"]
        HueObjects.eventstream.clear()
        del area
        gc.collect()
        deletes = [event for event in HueObjects.eventstream if event["type"] == "delete"]
        self.assertEqual(len(deletes), 2)
        for event in deletes:
            self.assertNotIn("id_v1", event)
            self.assertEqual(event["data"][0]["id_v1"], "/groups/8")
        self.assertEqual(deletes[1]["data"][0]["id"], area_id)


class V1CreateEventTests(unittest.TestCase):
    def test_v1_post_sends_the_complete_object_to_the_stream(self):
        user = ApiUser.ApiUser("appkey", "App", None)
        config = {"apiUsers": {"appkey": user}, "lights": {}, "scenes": {},
                  "groups": {"0": Group({"id_v1": "0", "name": "Group 0", "type": "LightGroup"})}}
        with patch.object(restful, "bridgeConfig", config):
            app = Flask(__name__)
            Api(app).add_resource(restful.ResourceElements, "/api/<string:username>/<string:resource>")
            HueObjects.eventstream.clear()
            response = app.test_client().post("/api/appkey/groups", json={"name": "Kitchen", "type": "Room"})
            self.assertEqual(response.json, [{"success": {"id": "1"}}])
        room = config["groups"]["1"].getV2Room()
        updates = [event for event in HueObjects.eventstream if event["type"] == "update"
                   and event["data"][0].get("type") == "room"]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0]["data"], [room])
        self.assertNotIn("id_v1", updates[0])
        self.assertNotIn("temp", config)
        config["groups"].clear()
        HueObjects.eventstream.clear()


if __name__ == "__main__":
    unittest.main()
