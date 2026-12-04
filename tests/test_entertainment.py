"""Characterization tests for services.entertainment.entertainmentService.

A fake openssl process feeds HueStream frames. The stream stays active until
all bytes are read.
"""
import io
import sys
import types
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, "BridgeEmulator")


class _FakeStdout(io.BytesIO):
    def exhausted(self):
        return self.tell() >= len(self.getbuffer())


class _Stream(dict):
    def __init__(self, stdout):
        super().__init__(owner=None)
        self._stdout = stdout

    def __getitem__(self, key):
        if key == "active" and "active" not in self.keys():
            return not self._stdout.exhausted()
        return super().__getitem__(key)


def _v2_frame(channels, colorspace=0):
    head = b"HueStream" + bytes([2, 0, 0, 0, 0, colorspace, 0]) + bytes(36)
    body = b""
    for channel_id, (r, g, b) in channels:
        body += bytes([channel_id, r, r, g, g, b, b])
    return head + body


def _v1_frame(entries, colorspace=0):
    head = b"HueStream" + bytes([1, 0, 0, 0, 0, colorspace, 0])
    body = b""
    for dev_type, light_id, (c1, c2, c3) in entries:
        body += bytes([dev_type, light_id >> 8, light_id & 0xFF]) + b"".join(v.to_bytes(2, "big") for v in (c1, c2, c3))
    return head + body


def _stream_bytes(frames):
    # Two frames are used for the sync handshake. One leading byte is skipped.
    first = frames[0]
    return b"\x00" + first[1:] + first + b"".join(frames)


def _light(id_v1, protocol, protocol_cfg, modelid="LCT015"):
    return SimpleNamespace(
        id_v1=id_v1, id_v2=str(uuid.uuid4()), name="light" + id_v1, protocol=protocol,
        protocol_cfg=protocol_cfg, modelid=modelid,
        state={"on": False, "bri": 0, "xy": [0, 0]}, calls=[])


def _channel_for(light):
    rid = str(uuid.uuid5(uuid.NAMESPACE_URL, light.id_v2 + "entertainment"))
    return {"members": [{"service": {"rid": rid}}]}


@pytest.fixture()
def env(monkeypatch):
    log_mod = types.ModuleType("logManager")
    log_mod.logger = MagicMock()
    monkeypatch.setitem(sys.modules, "logManager", log_mod)
    cfg_mod = types.ModuleType("configManager")
    cfg_mod.bridgeConfig = MagicMock(yaml_config={})
    monkeypatch.setitem(sys.modules, "configManager", cfg_mod)
    sys.modules.pop("services.entertainment", None)
    import services.entertainment as ent

    rec = SimpleNamespace(ent=ent, sent=[], published=[], killed=0)

    class FakeSocket:
        def __init__(self, *a):
            pass

        def sendto(self, data, addr):
            rec.sent.append((addr, bytes(data)))

    monkeypatch.setattr(ent.socket, "socket", FakeSocket)
    monkeypatch.setattr(ent.publish, "multiple", lambda msgs, **kw: rec.published.append((msgs, kw)))
    monkeypatch.setattr(ent, "get_hue_entertainment_group", lambda light, name: -1)
    monkeypatch.setattr(ent, "lastAppliedFrame", {})

    def build(lights, frames, channels=None):
        stdout = _FakeStdout(_stream_bytes(frames))

        def popen(cmd, **kw):
            def kill():
                rec.killed += 1
            return SimpleNamespace(stdout=stdout, kill=kill)
        monkeypatch.setattr(ent, "Popen", popen)

        for light in lights:
            light.setV1State = lambda st, _l=light: _l.calls.append(st)
        group = SimpleNamespace(
            id_v1="1", name="ent", state={}, stream=_Stream(stdout),
            lights=[(lambda _l=l: _l) for l in lights],
            getV2Api=lambda: {"channels": channels if channels is not None else [_channel_for(l) for l in lights]})
        cfg = {"groups": {"1": group}, "lights": {l.id_v1: l for l in lights},
               "config": {"ipaddress": "192.168.0.2",
                          "mqtt": {"mqttUser": "u", "mqttPassword": "p", "mqttServer": "broker", "mqttPort": 1883}}}
        monkeypatch.setattr(ent, "bridgeConfig", cfg)
        user = SimpleNamespace(username="user", client_key="key")
        return group, user

    rec.build = build
    return rec


class TestApiV2:
    def test_rgb_frame_dispatches_per_protocol(self, env):
        native = _light("1", "native", {"ip": "10.0.0.1:80", "light_nr": 2})
        esphome = _light("2", "esphome", {"ip": "10.0.0.2"})
        mqtt = _light("3", "mqtt", {"command_topic": "z2m/lamp/set"})
        wled = _light("4", "wled", {"ip": "10.0.0.4", "segmentId": 0, "ledCount": 2,
                                    "segment_start": 5, "udp_port": 21324})
        other = _light("5", "tradfri", {})
        off = _light("6", "tradfri", {})
        lights = [native, esphome, mqtt, wled, other, off]
        frame = _v2_frame([(0, (200, 100, 50)), (1, (10, 20, 30)), (2, (100, 100, 100)),
                           (3, (1, 2, 3)), (4, (90, 90, 90)), (5, (0, 0, 0))])
        group, user = env.build(lights, [frame])

        env.ent.entertainmentService(group, user)

        assert native.state["on"] is True
        assert native.state["bri"] == (200 + 100 + 50) // 3
        assert native.state["colormode"] == "xy"
        assert off.state["on"] is False
        assert env.sent == [
            (("10.0.0.1", 2100), bytes([1, 200, 100, 50])),
            (("10.0.0.2", 2100), bytes([0, 10, 20, 30, 30])),
            (("10.0.0.4", 21324), bytes([4, 2, 0, 5, 1, 2, 3, 1, 2, 3])),
        ]
        assert len(env.published) == 1
        msgs, kw = env.published[0]
        assert msgs == [{"topic": "z2m/lamp/set",
                         "payload": '{"color": {"x": %s, "y": %s}, "transition": 0.15}' % tuple(mqtt.state["xy"])}]
        assert kw == {"hostname": "broker", "port": 1883, "auth": {"username": "u", "password": "p"}}
        assert other.calls == [{"xy": other.state["xy"], "transitiontime": 3}]
        assert off.calls == []

    def test_non_udp_lights_round_robin_across_frames(self, env):
        a = _light("1", "tradfri", {})
        b = _light("2", "tradfri", {})
        frame1 = _v2_frame([(0, (200, 0, 0)), (1, (0, 200, 0))])
        frame2 = _v2_frame([(0, (0, 0, 200)), (1, (200, 200, 0))])
        group, user = env.build([a, b], [frame1, frame2])

        env.ent.entertainmentService(group, user)

        assert len(a.calls) == 1
        assert len(b.calls) == 1

    def test_cleanup_after_stream_ends(self, env):
        a = _light("1", "tradfri", {})
        group, user = env.build([a], [_v2_frame([(0, (5, 5, 5))])])

        env.ent.entertainmentService(group, user)

        assert a.state["mode"] == "homeautomation"
        assert group.stream["owner"] is None
        assert group.stream["active"] is False
        assert group.state == {"all_on": True, "any_on": True}
        assert env.killed == 1

    def test_second_channel_of_gradient_uses_light_nr(self, env):
        strip = _light("1", "native", {"ip": "10.0.0.9", "light_nr": 1}, modelid="LCX001")
        channels = [_channel_for(strip), _channel_for(strip)]
        frame = _v2_frame([(0, (10, 10, 10)), (1, (20, 20, 20))])
        group, user = env.build([strip], [frame], channels=channels)

        env.ent.entertainmentService(group, user)

        assert env.sent == [(("10.0.0.9", 2100), bytes([0, 10, 10, 10, 1, 20, 20, 20]))]


class TestApiV1:
    def test_cie_frame_sets_xy_and_bri(self, env):
        lamp = _light("7", "esphome", {"ip": "10.0.0.7"})
        frame = _v1_frame([(0, 7, (0x8000, 0x4000, 0x6400))], colorspace=1)
        group, user = env.build([lamp], [frame])

        env.ent.entertainmentService(group, user)

        assert lamp.state["bri"] == 0x64
        assert lamp.state["xy"] == [0x8000 / 65535, 0x4000 / 65535]
        assert len(env.sent) == 1

    def test_gradient_strip_whole_light_fills_seven_segments(self, env):
        strip = _light("3", "native", {"ip": "10.0.0.3", "light_nr": 1}, modelid="LCX002")
        frame = _v1_frame([(0, 3, (0x0A00, 0x1400, 0x1E00))])
        group, user = env.build([strip], [frame])

        env.ent.entertainmentService(group, user)

        expected = b"".join(bytes([n, 10, 20, 30]) for n in range(7))
        assert env.sent == [(("10.0.0.3", 2100), expected)]

    def test_light_id_zero_ends_frame(self, env):
        lamp = _light("7", "esphome", {"ip": "10.0.0.7"})
        frame = _v1_frame([(0, 0, (1, 1, 1)), (0, 7, (0x0A00, 0x0A00, 0x0A00))])
        group, user = env.build([lamp], [frame])

        env.ent.entertainmentService(group, user)

        assert env.sent == []


class TestBadFrame:
    def test_missing_header_kills_openssl(self, env):
        a = _light("1", "tradfri", {})
        good = _v2_frame([(0, (5, 5, 5))])
        bad = b"X" + good[1:]
        group, user = env.build([a], [good, bad])

        env.ent.entertainmentService(group, user)

        assert env.killed == 2
        assert len(a.calls) == 1
