"""Entertainment frame loop: frame reader, WLED sender, worker and start handshake.

Run with: PYTHONPATH=BridgeEmulator:tests python -m unittest test_entertainment_stream
"""
from io import BytesIO
import gc
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, mock_open, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

CONFIG = {}
config_manager = SimpleNamespace(bridgeConfig=SimpleNamespace(
    yaml_config=CONFIG, mark_dirty=Mock(), save_config=Mock()))
sys.modules["configManager"] = config_manager

import logManager  # noqa: E402
logManager.logger.configure_logger("CRITICAL")
from HueObjects import eventstream  # noqa: E402
from HueObjects.Light import Light  # noqa: E402
from HueObjects.EntertainmentConfiguration import EntertainmentConfiguration  # noqa: E402
from flask import Flask  # noqa: E402
from flaskUI import v2restapi  # noqa: E402
from functions.colors import convert_xy  # noqa: E402
from lights.protocols import wled  # noqa: E402
from services import entertainment, entertainment_stream  # noqa: E402

AREA = b"cbd6da3c-d65c-5873-91da-96dc9659ae8a"


def v2_frame(channels, colorspace=0, seq=0):
    out = bytearray(b"HueStream") + bytes([2, 0, seq, 0, 0, colorspace, 0]) + AREA
    for cid, a, b, c in channels:
        out += bytes([cid]) + a.to_bytes(2, "big") + b.to_bytes(2, "big") + c.to_bytes(2, "big")
    return bytes(out)


def v1_frame(entries, colorspace=0):
    out = bytearray(b"HueStream") + bytes([1, 0, 0, 0, 0, colorspace, 0])
    for dev_type, dev_id, a, b, c in entries:
        out += bytes([dev_type]) + dev_id.to_bytes(2, "big")
        out += a.to_bytes(2, "big") + b.to_bytes(2, "big") + c.to_bytes(2, "big")
    return bytes(out)


class SyncBoxBackgroundTests(unittest.TestCase):
    def setUp(self):
        entertainment._syncbox_background.update({"checked": 0.0, "enabled": False})
        self.addCleanup(lambda: entertainment._syncbox_background.update({"checked": 0.0, "enabled": False}))

    def test_reads_background_lighting_of_the_current_mode(self):
        body = json.dumps({"mode": "game", "video": {"backgroundLighting": False},
                           "game": {"backgroundLighting": True}}).encode()
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = body
        with patch("builtins.open", mock_open(read_data='{"host":"192.0.2.1","token":"abc"}')), \
                patch.object(entertainment.urllib.request, "urlopen", return_value=response):
            self.assertTrue(entertainment.syncbox_background_lighting())

    def test_missing_sync_box_config_defaults_to_off(self):
        with patch("builtins.open", side_effect=FileNotFoundError):
            self.assertFalse(entertainment.syncbox_background_lighting())


class FrameReaderTests(unittest.TestCase):
    def test_two_frames_in_one_read(self):
        r = entertainment_stream.FrameReader()
        f1 = v2_frame([(i, 65535, 0, 0) for i in range(8)])
        f2 = v2_frame([(i, 0, 65535, 0) for i in range(8)], seq=1)
        self.assertEqual(r.feed(f1 + f2), [f1, f2])
        self.assertEqual(r.buf, bytearray())

    def test_single_frame_is_complete_without_waiting_for_the_next(self):
        r = entertainment_stream.FrameReader()
        f = v2_frame([(i, 1, 2, 3) for i in range(8)])
        self.assertEqual(r.feed(f), [f])

    def test_frame_split_over_two_reads(self):
        r = entertainment_stream.FrameReader()
        f = v2_frame([(i, 1, 2, 3) for i in range(8)])
        self.assertEqual(r.feed(f[:30]), [])
        self.assertEqual(r.feed(f[30:]), [f])

    def test_channel_count_change_keeps_stream_aligned(self):
        """A TV switched from 8 to 1 channel; fixed-size reads lost the frame boundaries."""
        r = entertainment_stream.FrameReader()
        eight = v2_frame([(i, 9, 9, 9) for i in range(8)])
        one = v2_frame([(0, 7, 7, 7)])
        frames = r.feed(eight + one + eight + one + one)
        self.assertEqual([len(f) for f in frames], [108, 59, 108, 59, 59])
        self.assertEqual(r.bad_frames, 0)

    def test_junk_before_and_between_frames_is_dropped_and_reported(self):
        r = entertainment_stream.FrameReader()
        f = v2_frame([(0, 1, 1, 1)])
        # Text after a frame makes it invalid; the frame waits for the next magic
        # and is then dropped (s_server prints such text only at session end).
        self.assertEqual(r.feed(b"ACCEPT\nCIPHER is PSK\n" + f + b"ERROR\n"), [])
        self.assertEqual(r.feed(f), [f])
        self.assertEqual(r.bad_frames, 1)
        self.assertTrue(any(b"ACCEPT" in j for j in r.take_junk()))
        self.assertEqual(r.take_junk(), [])

    def test_magic_split_across_reads(self):
        r = entertainment_stream.FrameReader()
        f = v2_frame([(0, 1, 1, 1)])
        self.assertEqual(r.feed(b"xx" + f[:5]), [])
        self.assertEqual(r.feed(f[5:]), [f])

    def test_garbage_without_magic_does_not_grow_buffer(self):
        r = entertainment_stream.FrameReader()
        for _ in range(100):
            r.feed(b"\x00" * 1000)
        self.assertLess(len(r.buf), 16)

    def test_oversized_tail_is_discarded(self):
        r = entertainment_stream.FrameReader()
        r.feed(b"HueStream" + bytes([2]) + b"\x00" * 3000)
        self.assertEqual(len(r.buf), 0)
        self.assertEqual(r.bad_frames, 1)

    def test_v1_frames(self):
        r = entertainment_stream.FrameReader()
        f = v1_frame([(0, 1, 1, 2, 3), (0, 2, 4, 5, 6)])
        self.assertEqual(r.feed(f + f), [f, f])


class ParseTests(unittest.TestCase):
    def test_parse_v2(self):
        cs, seq, area, ch = entertainment_stream.parse_v2(v2_frame([(3, 65535, 256, 1)], colorspace=1, seq=7))
        self.assertEqual((cs, seq, area), (1, 7, AREA))
        self.assertEqual(ch, [(3, 65535, 256, 1)])

    def test_parse_v1(self):
        cs, entries = entertainment_stream.parse_v1(v1_frame([(0, 5, 65535, 0, 512)]))
        self.assertEqual(cs, 0)
        self.assertEqual(entries, [(0, 5, 65535, 0, 512)])


class SenderTests(unittest.TestCase):
    def setUp(self):
        self.sock = Mock()
        patcher = patch.object(entertainment_stream.socket, "socket", return_value=self.sock)
        self.socket = patcher.start()
        self.addCleanup(patcher.stop)

    def test_one_drgb_packet_with_all_leds(self):
        s = entertainment_stream.WledStripSender("192.0.2.5", 59)
        s.fill(0, 7, (255, 0, 0))
        s.fill(52, 7, (0, 0, 255))
        self.assertTrue(s.send(now=1.0))
        pkt = self.sock.send.call_args[0][0]
        self.assertEqual(len(pkt), 2 + 59 * 3)
        self.assertEqual(pkt[:2], bytes([2, 2]))
        self.assertEqual(pkt[2:5], bytes([255, 0, 0]))
        self.assertEqual(pkt[-3:], bytes([0, 0, 255]))
        self.sock.connect.assert_called_once_with(("192.0.2.5", 21324))

    def test_socket_is_reused(self):
        s = entertainment_stream.WledStripSender("192.0.2.5", 3)
        for n in range(5):
            s.fill(0, 3, (n, n, n))
            s.send(now=float(n))
        self.assertEqual(self.socket.call_count, 1)
        self.assertEqual(self.sock.send.call_count, 5)

    def test_unchanged_frame_is_skipped_but_kept_alive(self):
        s = entertainment_stream.WledStripSender("192.0.2.5", 3)
        s.fill(0, 3, (1, 2, 3))
        self.assertTrue(s.send(now=1.0))
        self.assertFalse(s.send(now=1.2))
        self.assertTrue(s.send(now=1.6))          # keepalive before WLED's timeout
        s.fill(0, 1, (9, 9, 9))
        self.assertTrue(s.send(now=1.61))
        self.assertEqual(self.sock.send.call_count, 3)

    def test_large_strip_uses_dnrgb_chunks(self):
        s = entertainment_stream.WledStripSender("192.0.2.5", 600)
        pkts = s.packets()
        self.assertEqual([p[0] for p in pkts], [4, 4])
        self.assertEqual(int.from_bytes(pkts[1][2:4], "big"), 489)
        self.assertEqual(sum(len(p) - 4 for p in pkts), 600 * 3)

    def test_send_error_is_counted_not_raised(self):
        self.sock.send.side_effect = OSError("host unreachable")
        s = entertainment_stream.WledStripSender("192.0.2.5", 3)
        self.assertFalse(s.send(now=1.0))
        self.assertEqual(s.errors, 1)
        self.sock.close.assert_called_once()

    def test_fill_is_clamped_to_strip(self):
        s = entertainment_stream.WledStripSender("192.0.2.5", 4)
        s.fill(2, 10, (5, 5, 5))
        self.assertEqual(bytes(s.pixels), bytes([0] * 6 + [5] * 6))

    def test_layout_groups_lights_per_device(self):
        lights = [SimpleNamespace(protocol="wled", id_v1=str(i + 1),
                                  protocol_cfg={"ip": "192.0.2.5", "segment_start": i * 7, "ledCount": 7, "udp_port": 21324})
                  for i in range(3)]
        lights.append(SimpleNamespace(protocol="dummy", id_v1="9", protocol_cfg={}))
        senders, zones = entertainment_stream.build_wled_layout(lights)
        self.assertEqual(list(senders), ["192.0.2.5"])
        self.assertEqual(senders["192.0.2.5"].led_count, 21)
        self.assertEqual(zones["2"][1:], (7, 7))
        self.assertNotIn("9", zones)


class StatsTests(unittest.TestCase):
    def test_report_once_per_interval(self):
        st = entertainment_stream.StreamStats(interval=60)
        t = st.t0
        for i in range(10):
            st.frame(t + i * 0.016, t + i * 0.016 + 0.001)
        st.frame(t + 0.2, t + 0.201, count=2)
        self.assertIsNone(st.maybe_report(t + 1))
        text = st.maybe_report(t + 61)
        self.assertIn("12 frames", text)
        self.assertEqual(st.frames, 0)


class WorkerTests(unittest.TestCase):
    """The real frame loop with a WLED strip of three zones."""

    def setUp(self):
        # Other test modules may have imported these with a different config stub.
        for module in (entertainment, v2restapi):
            patcher = patch.object(module, "bridgeConfig", CONFIG)
            patcher.start()
            self.addCleanup(patcher.stop)
        CONFIG.clear()
        CONFIG.update({"lights": {}, "groups": {}, "behavior_instance": {},
                       "apiUsers": {}, "config": {"ipaddress": "127.0.0.1", "mqtt": {}}})
        self.group = EntertainmentConfiguration({"id_v1": "5", "name": "TV"})
        CONFIG["groups"]["5"] = self.group
        self.user = SimpleNamespace(username="test-user", client_key="00ff")
        for i in range(3):
            self.add_light("wled", {"ip": "192.0.2.5", "segmentId": i, "segment_start": i * 2,
                                    "ledCount": 2, "udp_port": 21324,
                                    "mdns_name": "wled-x._http._tcp.local."})
        eventstream.clear()
        entertainment.lastAppliedFrame.clear()
        self.sock = Mock()
        self.udp = Mock()
        for name, value in (("_OWN_PROCS", []), ("_UDP_SOCKET", self.udp)):
            p = patch.object(entertainment, name, value)
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        # drop the area before its lights: its delete events read the lights
        CONFIG["groups"].clear()
        self.group = None
        gc.collect()
        CONFIG.clear()

    def add_light(self, protocol, cfg, model="LST002"):
        lid = str(len(CONFIG["lights"]) + 1)
        light = Light({"id_v1": lid, "modelid": model, "name": "Zone " + lid,
                       "protocol": protocol, "protocol_cfg": cfg})
        CONFIG["lights"][lid] = light
        self.group.add_light(light)
        return light

    def run_worker(self, payload, select_result=None):
        self.group.stream["active"] = True
        proc = Mock(stdout=BytesIO(payload), stderr=BytesIO(), pid=1234)
        proc.poll.return_value = None
        self.proc = proc
        if select_result is None:
            select_result = ([proc.stdout], [], [])
        with patch.object(entertainment, "Popen", return_value=proc) as popen, \
                patch.object(entertainment, "_wait_udp_bound", return_value=True), \
                patch.object(entertainment_stream.socket, "socket", return_value=self.sock), \
                patch("lights.protocols.wled.set_light", Mock()), \
                patch.object(entertainment.select, "select", return_value=select_result):
            entertainment.entertainmentService(self.group, self.user)
        self.popen = popen
        return [c[0][0] for c in self.sock.send.call_args_list]

    def test_one_packet_per_read_with_all_zones(self):
        frame = v2_frame([(0, 65535, 0, 0), (1, 0, 65535, 0), (2, 0, 0, 65535)])
        pkts = self.run_worker(frame)
        self.assertEqual(pkts, [bytes([2, 2]) + bytes([255, 0, 0] * 2 + [0, 255, 0] * 2 + [0, 0, 255] * 2)])
        self.assertFalse(self.group.stream["active"])

    def test_rgb_equalization_is_per_light_and_leaves_black_off(self):
        self.group.equalization_factors[CONFIG["lights"]["1"]] = 0.5
        self.group.equalization_factors[CONFIG["lights"]["3"]] = 0.2
        frame = v2_frame([(0, 65535, 32768, 0), (1, 65535, 32768, 0), (2, 0, 0, 0)])
        packet = self.run_worker(frame)[0]
        self.assertEqual(packet[2:], bytes([128, 64, 0] * 2 + [255, 128, 0] * 2 + [0, 0, 0] * 2))
        self.assertFalse(CONFIG["lights"]["3"].state["on"])

    def test_v1_xy_equalization_scales_only_brightness(self):
        light = CONFIG["lights"]["2"]
        self.group.equalization_factors[light] = 0.25
        frame = v1_frame([(0, 2, 20000, 22000, 65535)], colorspace=1)
        packet = self.run_worker(frame)[0]
        xy = [20000 / 65535, 22000 / 65535]
        self.assertEqual(packet[8:11], bytes(round(c * 0.25) for c in convert_xy(*xy, 255)))
        self.assertEqual(light.state["xy"], xy)
        self.assertEqual(light.state["bri"], 64)

    def test_equalized_ha_color_updates_and_unscaled_restoration(self):
        from functions.entertainment import STOP_SCRIPT_ID
        from services.homeAssistantWS import HomeAssistantClient

        light = self.add_light("homeassistant_ws", {"entity_id": "light.desk"}, model="LCT015")
        light.state.update({"on": True, "bri": 210, "colormode": "ct", "ct": 320})
        self.group.equalization_factors[light] = 0.5
        CONFIG["behavior_instance"]["stop"] = SimpleNamespace(
            enabled=True, script_id=STOP_SCRIPT_ID,
            configuration={"end_state": "last_state", "where": [{"group": {
                "rid": self.group.getV2Api()["id"], "rtype": "entertainment_configuration"}}]})
        client = HomeAssistantClient("ws://127.0.0.1:1/api/websocket")
        self.addCleanup(client.sock.close)
        with patch("lights.protocols.homeassistant_ws.connect_and_authenticate", return_value=client), \
                patch.object(client, "_send") as send:
            self.run_worker(v2_frame([(3, 65535, 0, 0)]) + v2_frame([(3, 0, 32768, 0)]))
        commands = [call.args[0]["service_data"] for call in send.call_args_list]
        self.assertEqual([data["brightness"] for data in commands], [42, 21, 210])
        self.assertTrue(all("xy_color" in data for data in commands[:2]))

    def test_all_gradient_channels_share_the_service_factor(self):
        strip = self.add_light("native_multi", {"ip": "192.0.2.9", "light_nr": 1, "points_capable": 7}, model="LCX002")
        self.group.equalization_factors[strip] = 0.5
        self.run_worker(v2_frame([(3, 65535, 0, 0), (9, 0, 32768, 0)]))
        self.assertEqual(self.udp.sendto.call_args.args[0], bytes([0, 128, 0, 0, 6, 0, 64, 0]))

    def test_equalized_mqtt_color_includes_brightness(self):
        light, channel = self.mqtt_light_channel()
        self.group.equalization_factors[light] = 0.25
        with patch.object(entertainment.publish, "multiple") as publish:
            self.run_worker(v2_frame([(channel, 65535, 65535, 65535)]))
        data = json.loads(publish.call_args.args[0][0]["payload"])
        self.assertIn("color", data)
        self.assertEqual(data["brightness"], 64)

    def test_unknown_channel_and_other_frame_sizes_do_not_stop_the_stream(self):
        full = v2_frame([(0, 65535, 0, 0), (1, 0, 65535, 0), (2, 0, 0, 65535)])
        odd = v2_frame([(9, 1, 1, 1), (1, 65535, 65535, 65535)])     # unknown channel 9, zone 2 white
        pkts = self.run_worker(full + odd)
        # both frames arrive in ONE read: one packet with the newest state
        self.assertEqual(len(pkts), 1)
        self.assertEqual(pkts[0][2:], bytes([255, 0, 0] * 2 + [255, 255, 255] * 2 + [0, 0, 255] * 2))

    def test_xy_colorspace_is_converted(self):
        frame = v2_frame([(0, int(0.3127 * 65535), int(0.3290 * 65535), 65535)], colorspace=1)
        pkts = self.run_worker(frame)
        expected = convert_xy(int(0.3127 * 65535) / 65535, int(0.3290 * 65535) / 65535, 255)
        self.assertEqual(list(pkts[0][2:5]), [int(v) for v in expected])

    def test_v1_frame_with_unknown_light_is_skipped(self):
        frame = v1_frame([(0, 99, 65535, 65535, 65535), (0, 2, 0, 65535, 0)])
        pkts = self.run_worker(frame)
        self.assertEqual(pkts[0][2:], bytes([0, 0, 0] * 2 + [0, 255, 0] * 2 + [0, 0, 0] * 2))

    def test_native_lights_share_one_udp_socket(self):
        native = self.add_light("native_multi", {"ip": "192.0.2.9", "light_nr": 1}, model="LCT015")
        channel = len(self.group.getV2Api()["channels"]) - 1
        frame = v2_frame([(channel, 65535, 0, 0)])
        self.run_worker(frame + frame)
        self.assertEqual(self.udp.sendto.call_args_list[0].args,
                         (bytes([0, 255, 0, 0]), ("192.0.2.9", 2100)))
        self.assertEqual(self.udp.sendto.call_count, 2)
        self.assertEqual(native.state["mode"], "homeautomation")

    def test_wled_light_state_is_updated(self):
        self.run_worker(v2_frame([(0, 65535, 0, 0), (1, 0, 0, 0), (2, 0, 0, 0)]))
        # stop preference "unchanged": the last frame stays in the light state
        self.assertFalse(CONFIG["lights"]["2"].state["on"])

    def mqtt_light_channel(self):
        CONFIG["config"]["mqtt"] = {"mqttServer": "192.0.2.2", "mqttPort": 1883,
                                     "mqttUser": "", "mqttPassword": ""}
        light = self.add_light(
            "mqtt", {"command_topic": "test/light", "mqtt_server": {
                "mqttServer": "192.0.2.2", "mqttPort": 1883,
                "mqttUser": "", "mqttPassword": ""}},
            model="LCT015")
        return light, len(self.group.getV2Api()["channels"]) - 1

    def test_black_frame_switches_mqtt_light_off(self):
        light, channel = self.mqtt_light_channel()
        with patch.object(entertainment, "syncbox_background_lighting", return_value=False), \
                patch.object(entertainment.publish, "multiple") as publish:
            self.run_worker(v2_frame([(channel, 0, 0, 0)]))
        payloads = [json.loads(call.args[0][0]["payload"]) for call in publish.call_args_list]
        self.assertIn({"state": "OFF"}, payloads)

    def test_black_frame_keeps_mqtt_light_on_with_background_lighting(self):
        light, channel = self.mqtt_light_channel()
        with patch.object(entertainment, "syncbox_background_lighting", return_value=True), \
                patch.object(entertainment.publish, "multiple") as publish:
            self.run_worker(v2_frame([(channel, 0, 0, 0)]))
        publish.assert_not_called()

    def test_no_first_frame_ends_the_stream(self):
        with patch.object(entertainment, "HANDSHAKE_TIMEOUT", 0):
            pkts = self.run_worker(b"", select_result=([], [], []))
        self.assertEqual(pkts, [])
        self.assertFalse(self.group.stream["active"])

    def test_credentials_are_not_logged(self):
        with patch.object(entertainment, "logging") as log:
            self.run_worker(v2_frame([(0, 1, 1, 1)]))
        text = " ".join(str(arg) for c in log.mock_calls for arg in c.args)
        self.assertIn("-psk <redacted> -psk_identity <redacted>", text)
        self.assertNotIn("00ff", text)
        self.assertNotIn("test-user", text.replace("User: test-user", ""))

    def test_only_own_previous_server_is_stopped(self):
        old = Mock()
        old.poll.return_value = None
        entertainment._OWN_PROCS.append(old)
        with patch("subprocess.run") as run:
            self.run_worker(v2_frame([(0, 1, 1, 1)]))
        run.assert_not_called()              # no pkill on other programs' servers
        old.kill.assert_called_once()
        self.assertEqual(entertainment._OWN_PROCS, [self.proc])

    def test_start_request_waits_for_the_server_not_a_fixed_second(self):
        CONFIG["apiUsers"]["test-user"] = self.user
        self.user.matches_key = lambda key: False
        app = Flask(__name__)
        started = []

        def fake_thread(target, args):
            # the worker signals as soon as the server listens
            def start():
                timer = threading.Timer(0.05, entertainment._signal_ready, args=[self.group])
                started.append(timer)
                timer.start()
            return SimpleNamespace(start=start)

        with patch.object(v2restapi, "Thread", side_effect=fake_thread), \
                patch.object(v2restapi, "ENTERTAINMENT_READY_TIMEOUT", 5), \
                patch.object(v2restapi, "getObject", return_value=self.group), \
                app.test_request_context(method="PUT", json={"action": "start"},
                                         headers={"hue-application-key": "test-user"}):
            t0 = time.monotonic()
            v2restapi.ClipV2ResourceId().put("entertainment_configuration", self.group.id_v2)
            elapsed = time.monotonic() - t0
        self.assertEqual(len(started), 1)
        started[0].join()
        self.assertLess(elapsed, 1.0)
        self.assertNotIn("_ready", self.group.stream)
        self.group.stream["active"] = False

    def test_runtime_stream_keys_stay_out_of_the_v1_api(self):
        self.group.stream.update({"_ready": threading.Event(), "_proc": Mock(), "_hue": Mock()})
        stream = self.group.getV1Api()["stream"]
        self.assertEqual(set(stream), {"proxymode", "proxynode", "active", "owner"})
        json.dumps(stream)


class WledHttpTests(unittest.TestCase):
    def device(self):
        device = object.__new__(wled.WledDevice)
        device.url = "http://192.0.2.5"
        return device

    def response(self, payload):
        resp = Mock()
        resp.read.return_value = json.dumps(payload).encode()
        resp.__enter__ = Mock(return_value=resp)
        resp.__exit__ = Mock(return_value=False)
        return resp

    def test_state_uses_json_si_with_timeout(self):
        payload = {"state": {"seg": [{"bri": 128, "on": True, "col": [[255, 0, 0]]}]}, "info": {}}
        with patch.object(wled.urllib.request, "urlopen", return_value=self.response(payload)) as urlopen:
            self.device().getLightState()
        self.assertEqual(urlopen.call_args.args[0], "http://192.0.2.5/json/si")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], wled.WledDevice.HTTP_TIMEOUT)

    def test_segments_share_one_request_and_a_command_refreshes_it(self):
        segment = {"bri": 128, "on": True, "col": [[255, 0, 0]]}
        payload = {"state": {"seg": [segment, segment, segment]}, "info": {}}
        device = self.device()
        with patch.object(wled.urllib.request, "urlopen", return_value=self.response(payload)) as urlopen:
            for seg in range(3):
                device.getSegState(seg)
            self.assertEqual(urlopen.call_count, 1)
            device.setOnSeg(False, 0)
            self.assertEqual(urlopen.call_args.kwargs["timeout"], wled.WledDevice.HTTP_TIMEOUT)
            device.getSegState(0)
        self.assertEqual(urlopen.call_count, 3)

    def test_no_polling_while_streaming(self):
        light = SimpleNamespace(state={"mode": "streaming"}, protocol_cfg={"ip": "192.0.2.5"})
        with patch.object(wled, "WledDevice") as device, \
                patch.dict(wled.Connections, {}, clear=True):
            self.assertEqual(wled.get_light_state(light), {})
        device.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class NoCaArgsTests(unittest.TestCase):
    """s_server must not parse the system CA store for PSK sessions."""

    def setUp(self):
        entertainment._NO_CA_ARGS = None
        self.addCleanup(setattr, entertainment, "_NO_CA_ARGS", None)

    def version(self, text):
        return patch.object(entertainment, "_run_process",
                            return_value=SimpleNamespace(stdout=text))

    def test_openssl_3_skips_file_path_and_store(self):
        with self.version("OpenSSL 3.0.22 25 Aug 2026 (Library: OpenSSL 3.0.22)\n"):
            self.assertEqual(entertainment._no_ca_args(), ["-no-CAfile", "-no-CApath", "-no-CAstore"])

    def test_openssl_1_1_has_no_store_option(self):
        with self.version("OpenSSL 1.1.1w  11 Sep 2023\n"):
            self.assertEqual(entertainment._no_ca_args(), ["-no-CAfile", "-no-CApath"])

    def test_unknown_output_adds_nothing(self):
        with self.version("LibreSSL 3.3.6\n"):
            self.assertEqual(entertainment._no_ca_args(), [])

    def test_result_is_cached(self):
        with self.version("OpenSSL 3.5.0 8 Apr 2025\n") as run:
            entertainment._no_ca_args()
            entertainment._no_ca_args()
        self.assertEqual(run.call_count, 1)
