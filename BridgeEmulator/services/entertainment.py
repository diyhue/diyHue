from time import sleep
import logManager
import configManager
import requests
import socket, json, uuid, select
import os
import io
import base64
import binascii
import ssl
import urllib.request
from subprocess import Popen, PIPE, run as _run_process
from datetime import datetime, timezone
from functions.colors import convert_rgb_xy, convert_xy
from functions.entertainment import apply_stop_preference, snapshot_lights
from HueObjects import StreamEvent
from services import entertainment_stream
import paho.mqtt.publish as publish
import time
logging = logManager.logger.get_logger(__name__)

# macOS ships LibreSSL which lacks PSK support. Use Homebrew's OpenSSL if available.
_OPENSSL_BIN = "openssl"
for _candidate in ["/opt/homebrew/opt/openssl/bin/openssl", "/usr/local/opt/openssl/bin/openssl"]:
    if os.path.isfile(_candidate):
        _OPENSSL_BIN = _candidate
        break
bridgeConfig = configManager.bridgeConfig.yaml_config

# Cipher list for the DTLS entertainment server. The HDMI Sync Box
# negotiates PSK-AES128-CBC-SHA (0x00A8) and never starts the handshake
# without CBC in the list, so it is offered first; the GCM/CCM entries stay
# for clients that prefer them. The list is configurable through
# config.entertainment.ciphers for installations with other clients.
DEFAULT_ENTERTAINMENT_CIPHERS = (
    "PSK-AES128-CBC-SHA:"
    "PSK-AES128-GCM-SHA256:"
    "PSK-AES128-CCM8:"
    "PSK-AES128-CCM:"
    "@SECLEVEL=0"
)


def entertainment_ciphers(config=None):
    """Return the cipher list for the DTLS entertainment server.

    The list comes from config.entertainment.ciphers so it can be adapted
    to the clients in an installation. An installation without that block
    keeps the default list.
    """
    if config is None:
        config = bridgeConfig.get("config") or {}
    block = config.get("entertainment") or {}
    ciphers = block.get("ciphers")
    if isinstance(ciphers, str) and ciphers.strip():
        return ciphers.strip()
    return DEFAULT_ENTERTAINMENT_CIPHERS

cieTolerance = 0.03 # new frames will be ignored if the color  change is smaller than this values
briTolerange = 16 # new frames will be ignored if the brightness change is smaller than this values
mqttMinInterval = 0.125 # default min. seconds between two MQTT commands per light (8/s); override via config.entertainment.mqttMinInterval
lastAppliedFrame = {}
YeelightConnections = {}
NO_DATA_TIMEOUT = 10.0     # s without a frame once streaming started: end the stream (like a real bridge)
HANDSHAKE_TIMEOUT = 20.0   # s without a first frame after the start
_OWN_PROCS = []            # openssl s_server processes started by this bridge (only these are killed)

_NO_CA_ARGS = None


def _no_ca_args():
    """Options that skip loading the system CA store in s_server.

    PSK sessions never verify certificates, but s_server still parses every
    system CA at startup, which takes ~370 ms on a Raspberry Pi 3 and delays
    the first frame of every stream. -no-CAfile/-no-CApath exist since
    OpenSSL 1.1.0, -no-CAstore since 3.0.
    """
    global _NO_CA_ARGS
    if _NO_CA_ARGS is None:
        args = []
        try:
            out = _run_process([_OPENSSL_BIN, "version"], capture_output=True, text=True, timeout=2).stdout
            if not out.startswith("OpenSSL "):   # e.g. LibreSSL has none of these options
                raise ValueError(out)
            major_minor = out.split()[1].split(".")[:2]
            version = tuple(int(x) for x in major_minor)
            if version >= (1, 1):
                args = ["-no-CAfile", "-no-CApath"]
            if version >= (3, 0):
                args.append("-no-CAstore")
        except Exception:
            args = []
        _NO_CA_ARGS = args
    return list(_NO_CA_ARGS)


def _accept_address(port=2100):
    """Return the s_server -accept value, limited to --bind-ip when one is set.

    OpenSSL accepts "host:port" here; a bare port listens on every interface.
    """
    runtime_config = getattr(configManager, "runtimeConfig", None)
    bind_ip = getattr(runtime_config, "arg", {}).get("BIND_IP", "")
    if bind_ip and bind_ip != "0.0.0.0":
        return f"{bind_ip}:{port}"
    return str(port)

def _psk_value(key):
    """Return the PSK in the hex form that OpenSSL expects.

    OpenSSL only accepts a PSK as hex digits. A client key is usually already
    hex, but a key that arrived base64url encoded (the HDMI Sync Box sends
    one) has to be decoded first.
    """
    if not key:
        return ""
    if all(c in "0123456789abcdefABCDEF" for c in key) and len(key) % 2 == 0:
        return key
    try:
        decoded = base64.urlsafe_b64decode(key + "=" * (-len(key) % 4))
        return binascii.hexlify(decoded).decode()
    except Exception:
        return binascii.hexlify(key.encode()).decode()


def _entertainment_credentials(config, user):
    """Return (psk, identity) for the DTLS entertainment server.

    Clients the Hue app pairs directly (the HDMI Sync Box) present the
    entertainment credentials, not the API user. ``config.entertainment``
    supplies them when the block is present; otherwise the API user is used,
    which keeps installations without that block unchanged.
    """
    ent = (config or {}).get("entertainment") or {}
    psk = _psk_value(ent.get("client_key") or user.client_key or user.username)
    identity = ent.get("identity") or user.username
    return psk, identity

_SYNCBOX_CONFIG = "/opt/hue-emulator/config/huesyncbox.json"
_syncbox_background = {"checked": 0.0, "enabled": False}


def syncbox_background_lighting():
    """Whether the Sync Box has background lighting on for the current mode.

    A black frame normally switches the lights off. With background lighting
    enabled the lamps stay on instead. Read from the Sync Box local API and
    cached briefly (the box accepts only a few connections).
    """
    now = time.monotonic()
    if now - _syncbox_background["checked"] < 2:
        return _syncbox_background["enabled"]
    _syncbox_background["checked"] = now
    try:
        with open(_SYNCBOX_CONFIG) as fh:
            box = json.load(fh)
        req = urllib.request.Request(
            "https://%s/api/v1/execution" % box["host"],
            headers={"Authorization": "Bearer " + box["token"]})
        with urllib.request.urlopen(
                req, timeout=2, context=ssl._create_unverified_context()) as resp:
            data = json.loads(resp.read().decode())
        mode = data.get("mode")
        block = data.get(mode) if mode in ("video", "game") else data.get("video")
        _syncbox_background["enabled"] = bool((block or {}).get("backgroundLighting"))
    except Exception:
        _syncbox_background["enabled"] = False
    return _syncbox_background["enabled"]


def skipSimilarFrames(light, color, brightness, factor=1):
    if light not in lastAppliedFrame: # check if light exist in dictionary
        lastAppliedFrame[light] = {"xy": [0,0], "bri": 0}

    if lastAppliedFrame[light]["xy"][0] + cieTolerance < color[0] or color[0] < lastAppliedFrame[light]["xy"][0] - cieTolerance:
        lastAppliedFrame[light]["xy"] = color
        return 2
    if lastAppliedFrame[light]["xy"][1] + cieTolerance < color[1] or color[1] < lastAppliedFrame[light]["xy"][1] - cieTolerance:
        lastAppliedFrame[light]["xy"] = color
        return 2
    # Keep the same sensitivity when the area uses only part of the brightness range.
    if abs(brightness - lastAppliedFrame[light]["bri"]) > briTolerange * factor:
        lastAppliedFrame[light]["bri"] = brightness
        return 1
    return 0

def updateNonUdpLight(light, factor=1):
    """Send the latest entertainment frame to a light that has no streaming protocol.

    A black frame only sets light.state["on"] to False and leaves xy/bri as they
    were, so comparing xy/bri alone never sent anything and the light stayed on.
    Track the on state that was last sent as well.
    """
    last = lastAppliedFrame.setdefault(light.id_v1, {"xy": [0, 0], "bri": 0})
    if not light.state["on"]:
        if last.get("on", True):
            light.setV1State({"on": False, "transitiontime": 3})
            last["on"] = False
        return
    if last.get("on") is False:
        light.setV1State({"on": True, "bri": light.state["bri"], "xy": light.state["xy"], "transitiontime": 3})
        last.update({"on": True, "bri": light.state["bri"], "xy": light.state["xy"]})
        return
    operation = skipSimilarFrames(light.id_v1, light.state["xy"], light.state["bri"], factor)
    if operation == 1:
        light.setV1State({"bri": light.state["bri"], "transitiontime": 3})
    elif operation == 2:
        # A colour change takes precedence over a brightness change. Include
        # the scaled brightness so a stream of changing colours cannot bypass it.
        state = {"xy": light.state["xy"], "transitiontime": 3}
        if factor != 1:
            state["bri"] = last["bri"] = light.state["bri"]
        light.setV1State(state)

def getObject(v2uuid):
    for key, obj in bridgeConfig["lights"].items():
        if str(uuid.uuid5(uuid.NAMESPACE_URL, obj.id_v2 + 'entertainment')) == v2uuid:
            return obj
    logging.info("element not found!")
    return False

def findGradientStrip(group):
    for light in group.lights:
        if light().modelid in ["LCX001", "LCX002", "LCX003", "915005987201", "LCX004"]:
            return light()
    return "not found"

def get_hue_entertainment_group(light, groupname):
    group = requests.get("http://" + light.protocol_cfg["ip"] + "/api/" + light.protocol_cfg["hueUser"] + "/groups/", timeout=3)
    #logging.debug("Returned Groups: " + group.text)
    groups = json.loads(group.text)
    out = -1
    for i, grp in groups.items():
        #logging.debug("Group "  + i + " has Name " + grp["name"] + " and type " + grp["type"])
        if (grp["name"] == groupname) and (grp["type"] == "Entertainment") and (light.protocol_cfg["id"] in grp["lights"]):
            out = i
            logging.debug("Found Corresponding entertainment group with id " + out + " for light " + light.name)
    return int(out)

YeelightConnections = {}

def finish_entertainment(group, proc, hue_connection, snapshots):
    """Release this worker's stream, then apply the area's saved preference."""
    if proc is not None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    # An old worker must not restore over a replacement stream.
    # Snapshots stay in the worker; they are not stored on group.stream.
    if (bridgeConfig["groups"].get(group.id_v1) is not group
            or group.stream.get("_proc") is not proc):
        return
    if hue_connection is not None:
        try:
            hue_connection.disconnect()
        except Exception:
            logging.exception("Could not disconnect the Hue entertainment relay")
    lights = []
    for light_ref in list(group.lights):
        light = light_ref()
        if light is not None:
            lights.append(light)
    # getV2Api assumes that the first light reference is still alive.
    group.lights = [ref for ref in group.lights if ref() is not None]
    for ip in {light.protocol_cfg["ip"] for light in lights
               if light.protocol == "yeelight"}:
        try:
            disableMusic(ip)
        except Exception:
            logging.exception("Could not release Yeelight music mode for %s", ip)
    for light in lights:
        light.state["mode"] = "homeautomation"
        lastAppliedFrame.pop(light.id_v1, None)
    try:
        apply_stop_preference(group, bridgeConfig, snapshots)
    except Exception:
        logging.exception("Could not apply after-streaming preference for %s", group.name)
    finally:
        group.stream.pop("_hue", None)
        group.stream.pop("_proc", None)
        group.state = group.update_state()
        group.action["on"] = group.state["any_on"]
        group.update_attr({"stream": {"active": False, "owner": None}})
        for light in lights:
            try:
                light.genStreamEvent(light.getV2Api())
            except Exception:
                logging.exception("Could not advertise restored light %s", light.id_v1)
        StreamEvent({
            "creationtime": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "data": [group.getV2GroupedLight()],
            "id": str(uuid.uuid4()),
            "type": "update",
        })

def entertainmentService(group, user):
    snapshots = snapshot_lights(group)
    session = {"proc": None, "hue": None}
    try:
        _entertainmentService(group, user, session)
    except Exception as e:
        logging.error("Entertainment Service error, stopping server and clearing state: %s", e, exc_info=True)
    finally:
        _signal_ready(group)
        finish_entertainment(group, session["proc"], session["hue"], snapshots)
    logging.info("Entertainment service stopped")

def _entertainmentService(group, user, session):
    logging.debug("User: " + user.username)
    bridgeConfig["groups"][group.id_v1].stream["owner"] = user.username
    bridgeConfig["groups"][group.id_v1].state = {"all_on": True, "any_on": True}

    # Bind UDP 2100 immediately. The TV sends DTLS ClientHello right after
    # stream active=True; delaying listen drops the handshake.
    # Only servers started by this bridge are stopped: a pattern match on the
    # command line also hit servers of other programs or of a second bridge
    # bound to another --bind-ip. No -naccept: when the client reconnects
    # during the same stream, s_server accepts the new session; a dead stream
    # ends through NO_DATA_TIMEOUT.
    for old in list(_OWN_PROCS):
        if old.poll() is None:
            try:
                old.kill()
                old.wait(timeout=2)
            except Exception:
                pass
        _OWN_PROCS.remove(old)

    # Match 2.0.31 as closely as OpenSSL 3 allows: DTLS 1.2, IPv4, no -quiet
    # so handshake errors reach the log. Broad PSK list — TVs may not offer GCM-only.
    # A user without a client key cannot serve as DTLS identity. Fall back to
    # the username so the entertainment server still starts instead of
    # crashing on a None key.
    psk, psk_identity = _entertainment_credentials(bridgeConfig["config"], user)
    opensslCmd = [
        _OPENSSL_BIN, "s_server",
        "-4", "-dtls1_2", "-listen",
        "-cipher", entertainment_ciphers(bridgeConfig["config"]),
        "-psk", psk, "-psk_identity", psk_identity,
        "-nocert", "-accept", _accept_address(),
        *_no_ca_args(),
    ]
    _logged_cmd = []
    _hide = False
    for _a in opensslCmd:
        if _hide:
            _logged_cmd.append("<redacted>")
            _hide = False
            continue
        if _a in ("-psk", "-psk_identity"):  # the identity is the client's API key
            _logged_cmd.append(_a)
            _hide = True
            continue
        _logged_cmd.append(_a)
    logging.info("entertainment: starting %s", " ".join(_logged_cmd))
    p = Popen(opensslCmd, stdin=PIPE, stdout=PIPE, stderr=PIPE)
    _OWN_PROCS.append(p)
    logging.info("entertainment: openssl s_server pid=%s", p.pid)
    bridgeConfig["groups"][group.id_v1].stream["_proc"] = p
    session["proc"] = p
    # Let the API answer the start request as soon as the server listens: the
    # client sends its ClientHello right after that answer.
    _wait_udp_bound(2100, 0.5)
    _signal_ready(group)
    def _log_stderr(proc, name):
        try:
            for line in proc.stderr:
                if not line:
                    continue
                msg = line.decode("utf-8", errors="replace").strip()
                low = msg.lower()
                if any(k in low for k in ("error", "fail", "alert", "no shared", "psk identity")):
                    logging.info("openssl s_server [%s] stderr: %s", name, msg)
                else:
                    logging.debug("openssl s_server [%s] stderr: %s", name, msg)
        except Exception:
            pass
    import threading as _thr
    _thr.Thread(target=_log_stderr, args=[p, group.name], daemon=True).start()

    lights_v2 = []
    lights_v1 = {}
    hueGroup  = -1
    hueGroupLights = {}
    for light in group.lights:
        lights_v1[int(light().id_v1)] = light()
        if light().protocol == "hue":
            matched_group = get_hue_entertainment_group(light(), group.name)
            if matched_group != -1:
                hueGroup = matched_group
                hueGroupLights[int(light().protocol_cfg["id"])] = [] # Add light id to list
        bridgeConfig["lights"][light().id_v1].state["mode"] = "streaming"
        bridgeConfig["lights"][light().id_v1].state["on"] = True
        bridgeConfig["lights"][light().id_v1].state["colormode"] = "xy"
    v2LightNr = {}
    v2_channels = {}  # channel_id of a v2 frame -> light
    for channel in group.getV2Api()["channels"]:
        lightObj =  getObject(channel["members"][0]["service"]["rid"])
        if lightObj.id_v1 not in v2LightNr:
            v2LightNr[lightObj.id_v1] = 0
        else:
            v2LightNr[lightObj.id_v1] += 1
        lights_v2.append({"light": lightObj, "lightNr": v2LightNr[lightObj.id_v1]})
        v2_channels[channel["channel_id"]] = lights_v2[-1]
    logging.debug(lights_v1)
    logging.debug(lights_v2)
    if hueGroup != -1:  # If we have found a hue Brige containing a suitable entertainment group for at least one Lamp, we connect to it
        h = HueConnection(bridgeConfig["config"]["hue"]["ip"])
        h.connect(hueGroup, hueGroupLights)
        bridgeConfig["groups"][group.id_v1].stream["_hue"] = h  # store for shutdown cleanup
        session["hue"] = h
        if h._connected == False:
            hueGroupLights = {} # on a failed connection, empty the list

    # Frame boundaries come from every message itself (HueStream magic and
    # length), not from a channel count fixed at the start: a client that
    # changes its channel count or a truncated frame no longer desynchronises
    # the stream. Each WLED device gets one packet per frame with all its LEDs.
    wled_senders, wled_zones = entertainment_stream.build_wled_layout(lights_v1.values())
    reader = entertainment_stream.FrameReader()
    stats = entertainment_stream.StreamStats(interval=60.0)
    read_chunk = _chunk_reader(p.stdout)
    host_ip = bridgeConfig["config"]["ipaddress"]
    first_frame = False
    last_frame_at = time.monotonic()
    state_updated_at = {}
    mqtt_updated_at = {}
    _ent_cfg = bridgeConfig["config"].get("entertainment") or {}
    mqtt_min_interval = _ent_cfg.get("mqttMinInterval", mqttMinInterval)
    non_UDP_update_counter = 0
    try:
        while bridgeConfig["groups"][group.id_v1].stream["active"]:
            ready, _, _ = select.select([p.stdout], [], [], 1.0)
            now = time.monotonic()
            if not ready:
                if p.poll() is not None:
                    logging.info("entertainment: openssl s_server exited rc=%s", p.returncode)
                    break
                limit = NO_DATA_TIMEOUT if first_frame else HANDSHAKE_TIMEOUT
                if now - last_frame_at > limit:
                    logging.info("entertainment: no frame for %.0f s, ending stream", now - last_frame_at)
                    break
                continue
            data = read_chunk()
            t_read = time.monotonic()
            if not data:
                logging.info("Entertainment DTLS client disconnected (EOF)")
                break
            frames = reader.feed(data)
            for junk in reader.take_junk():
                text = junk.decode("utf-8", errors="replace").strip()
                if text:
                    (logging.info if first_frame else logging.debug)("openssl s_server stdout: %s", text[:200])
            if not frames:
                continue
            last_frame_at = t_read
            for frame in frames:
                api = frame[9]
                if api == 2:
                    colorspace, _seq, _area, entries = entertainment_stream.parse_v2(frame)
                else:
                    colorspace, entries = entertainment_stream.parse_v1(frame)
                if not first_frame:
                    first_frame = True
                    stats.reset(t_read)
                    logging.info("entertainment: first frame api=%d colorspace=%s channels=%d (expected %d)",
                                 api, "rgb" if colorspace == entertainment_stream.COLORSPACE_RGB else "xy",
                                 len(entries), len(lights_v2) if api == 2 else len(lights_v1))
                nativeLights = {}
                esphomeLights = {}
                mqttLights = []
                non_UDP_lights = []
                for entry in entries:
                    x = y = None
                    bri = 0
                    if api == 2:
                        cid, c1, c2, c3 = entry
                        ref = v2_channels.get(cid)
                        if ref is None:
                            stats.bad += 1
                            continue
                        light = ref["light"]
                        light_nr = ref["lightNr"]
                        dev_type = 0
                        dev_id = cid
                    else:
                        dev_type, dev_id, c1, c2, c3 = entry
                        light_nr = 0
                        if dev_type == 0:
                            if dev_id == 0:
                                break
                            light = lights_v1.get(dev_id)
                        elif dev_type == 1:
                            light = findGradientStrip(group)
                            if light == "not found":
                                light = None
                        else:
                            light = None
                        if light is None:
                            stats.bad += 1
                            continue
                    if colorspace == entertainment_stream.COLORSPACE_RGB:
                        r, g, b = c1 >> 8, c2 >> 8, c3 >> 8
                    else:
                        x = c1 / 65535
                        y = c2 / 65535
                        bri = c3 >> 8
                        r, g, b = convert_xy(x, y, bri)
                    # Scale each output once, after conversion. This keeps xy
                    # intact and avoids truncating dim xy colours to black.
                    factor = group.equalization_factors.get(light, 1)
                    if factor != 1:
                        r, g, b = round(r * factor), round(g * factor), round(b * factor)
                        bri = round(bri * factor)
                    proto = light.protocol
                    if proto == "wled" and light.id_v1 in wled_zones:
                        sender, start, count = wled_zones[light.id_v1]
                        sender.fill(start, count, (r, g, b))
                        # The light state only serves apps; at most twice a second.
                        if t_read - state_updated_at.get(light.id_v1, 0.0) >= 0.5:
                            state_updated_at[light.id_v1] = t_read
                            _update_light_state(light, r, g, b, bri, x, y)
                        continue
                    _update_light_state(light, r, g, b, bri, x, y)
                    if proto in ["native", "native_multi", "native_single"]:
                        if light.protocol_cfg["ip"] not in nativeLights:
                            nativeLights[light.protocol_cfg["ip"]] = {}
                        if light.modelid in ["LCX001", "LCX002", "LCX003", "915005987201", "LCX004"]:
                            if api == 1:
                                if dev_type == 1:  # individual strip address
                                    nativeLights[light.protocol_cfg["ip"]][dev_id] = [r, g, b]
                                else:
                                    for segment in range(7):
                                        nativeLights[light.protocol_cfg["ip"]][segment] = [r, g, b]
                            else:
                                nativeLights[light.protocol_cfg["ip"]][light_nr] = [r, g, b]
                        else:
                            nativeLights[light.protocol_cfg["ip"]][light.protocol_cfg["light_nr"] - 1] = [r, g, b]
                    elif proto == "esphome":
                        if light.protocol_cfg["ip"] not in esphomeLights:
                            esphomeLights[light.protocol_cfg["ip"]] = {}
                        esphomeLights[light.protocol_cfg["ip"]]["color"] = [r, g, b, int(max(r, g, b))]
                    elif proto == "mqtt":
                        now_mqtt = time.monotonic()
                        if now_mqtt - mqtt_updated_at.get(light.id_v1, 0.0) >= mqtt_min_interval:
                            last = lastAppliedFrame.setdefault(light.id_v1, {"xy": [0, 0], "bri": 0})
                            if not light.state["on"]:
                                # A black frame means "off". _update_light_state() only
                                # clears the on state and leaves xy/bri untouched, so
                                # without an explicit off command the lamp would keep
                                # its last colour until the next colour command.
                                # With the Sync Box background lighting enabled, the lamp
                                # keeps its state instead.
                                if last.get("on", True) and not syncbox_background_lighting():
                                    mqtt_updated_at[light.id_v1] = now_mqtt
                                    mqttLights.append({"topic": light.protocol_cfg["command_topic"], "payload": json.dumps({"state": "OFF"})})
                                    last["on"] = False
                            elif last.get("on") is False:
                                # The lamp was switched off by a black frame and is on
                                # again: resend the state, it would stay dark otherwise.
                                mqtt_updated_at[light.id_v1] = now_mqtt
                                mqttLights.append({"topic": light.protocol_cfg["command_topic"], "payload": json.dumps({"state": "ON", "brightness": light.state["bri"], "color": {"x": light.state["xy"][0], "y": light.state["xy"][1]}, "transition": 0.15})})
                                last.update({"on": True, "xy": light.state["xy"], "bri": light.state["bri"]})
                            else:
                                operation = skipSimilarFrames(light.id_v1, light.state["xy"], light.state["bri"], factor)
                                if operation == 1:
                                    mqtt_updated_at[light.id_v1] = now_mqtt
                                    mqttLights.append({"topic": light.protocol_cfg["command_topic"], "payload": json.dumps({"brightness": light.state["bri"], "transition": 0.2})})
                                elif operation == 2:
                                    mqtt_updated_at[light.id_v1] = now_mqtt
                                    payload = {"color": {"x": light.state["xy"][0], "y": light.state["xy"][1]}, "transition": 0.15}
                                    if factor != 1:
                                        payload["brightness"] = last["bri"] = light.state["bri"]
                                    mqttLights.append({"topic": light.protocol_cfg["command_topic"], "payload": json.dumps(payload)})
                    elif proto == "yeelight":
                        enableMusic(light.protocol_cfg["ip"], host_ip)
                        c = YeelightConnections[light.protocol_cfg["ip"]]
                        operation = skipSimilarFrames(light.id_v1, light.state["xy"], light.state["bri"], factor)
                        if operation == 1:
                            c.command("set_bright", [int(light.state["bri"] / 2.55), "smooth", 200])
                        elif operation == 2:
                            c.command("set_rgb", [(r * 65536) + (g * 256) + b, "smooth", 200])
                    elif proto == "hue" and int(light.protocol_cfg["id"]) in hueGroupLights:
                        hueGroupLights[int(light.protocol_cfg["id"])] = [r, g, b]
                    elif light not in non_UDP_lights:
                        non_UDP_lights.append(light)

                if nativeLights:
                    for ip in nativeLights.keys():
                        udpmsg = bytearray()
                        for light_index in nativeLights[ip].keys():
                            udpmsg += bytes([light_index]) + bytes(nativeLights[ip][light_index][:3])
                        _udp_socket().sendto(udpmsg, (ip.split(":")[0], 2100))
                if esphomeLights:
                    for ip in esphomeLights.keys():
                        _udp_socket().sendto(bytes([0]) + bytes(esphomeLights[ip]["color"]), (ip.split(":")[0], 2100))
                if mqttLights:
                    auth = None
                    if bridgeConfig["config"]["mqtt"]["mqttUser"] != "" and bridgeConfig["config"]["mqtt"]["mqttPassword"] != "":
                        auth = {'username': bridgeConfig["config"]["mqtt"]["mqttUser"], 'password': bridgeConfig["config"]["mqtt"]["mqttPassword"]}
                    publish.multiple(mqttLights, hostname=bridgeConfig["config"]["mqtt"]["mqttServer"], port=bridgeConfig["config"]["mqtt"]["mqttPort"], auth=auth)
                if hueGroupLights:
                    h.send(hueGroupLights, hueGroup)
                if non_UDP_lights:
                    non_UDP_update_counter %= len(non_UDP_lights)
                    light = non_UDP_lights[non_UDP_update_counter]
                    updateNonUdpLight(light, group.equalization_factors.get(light, 1))
                    non_UDP_update_counter += 1

            # One packet per WLED device for the newest frame of this read
            # (a backlog of several frames is not replayed).
            for sender in wled_senders.values():
                if sender.send(now=t_read):
                    stats.sent += 1
                else:
                    stats.skipped += 1
            stats.bad += reader.bad_frames
            reader.bad_frames = 0
            stats.frame(t_read, time.monotonic(), len(frames))
            report = stats.maybe_report(t_read)
            if report:
                logging.info("%s, %d send errors in total", report,
                             sum(sender.errors for sender in wled_senders.values()))
    except Exception as e:
        logging.error("Entertainment Service error, stopping server and clearing state: %s", e, exc_info=True)
    finally:
        for sender in wled_senders.values():
            sender.close()
        final = stats.snapshot()
        if final["frames"]:
            logging.info("entertainment: stream ended, last %ss: %s fps, %s dropped, largest gap %s ms",
                         final["seconds"], final["fps"], final["bad_frames"], final["max_gap_ms"])


def _wait_udp_bound(port, timeout):
    """Wait until a process has bound UDP ``port`` (Linux: /proc/net/udp).

    Returns True once it is bound. Without /proc (macOS) it waits a short,
    fixed time instead.
    """
    suffix = ":%04X" % port
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with open("/proc/net/udp") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) > 1 and parts[1].endswith(suffix):
                        return True
        except OSError:
            time.sleep(0.05)
            return False
        time.sleep(0.01)
    return False


def _signal_ready(group):
    """Release a start request that waits for the DTLS server (see v2restapi)."""
    ready = group.stream.pop("_ready", None)
    if ready is not None:
        ready.set()


def _chunk_reader(stream):
    """Return a function that reads whatever is in the pipe (one os.read), without waiting for a fixed length."""
    try:
        fd = stream.fileno()
        return lambda: os.read(fd, 65536)
    except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
        reader = getattr(stream, "read1", None) or stream.read
        return lambda: reader(65536)


def _update_light_state(light, r, g, b, bri, x, y):
    """Keep the light state for apps up to date (black means off)."""
    if r == 0 and g == 0 and b == 0:
        light.state["on"] = False
    elif x is None:
        light.state.update({"on": True, "bri": int((r + g + b) / 3), "xy": convert_rgb_xy(r, g, b), "colormode": "xy"})
    else:
        light.state.update({"on": True, "bri": bri, "xy": [x, y], "colormode": "xy"})


_UDP_SOCKET = None


def _udp_socket():
    """One shared UDP socket for native and ESPHome lights instead of a new one per packet."""
    global _UDP_SOCKET
    if _UDP_SOCKET is None:
        _UDP_SOCKET = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    return _UDP_SOCKET


def enableMusic(ip, host_ip):
    if ip in YeelightConnections:
        c = YeelightConnections[ip]
        if not c._music:
            c.enableMusic(host_ip)
    else:
        c = YeelightConnection(ip)
        YeelightConnections[ip] = c
        c.enableMusic(host_ip)

def disableMusic(ip):
    if ip in YeelightConnections: # Else? LOL
        YeelightConnections[ip].disableMusic()

class YeelightConnection(object):
    _music = False
    _connected = False
    _socket = None
    _host_ip = ""

    def __init__(self, ip):
        self._ip = ip

    def connect(self, simple = False): #Use simple when you don't need to reconnect music mode
        self.disconnect() #To clean old socket
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.settimeout(5)
        self._socket.connect((self._ip, int(55443)))
        if not simple and self._music:
            self.enableMusic(self._host_ip)
        else:
            self._connected = True

    def disconnect(self):
        self._connected = False
        if self._socket:
            self._socket.close()
        self._socket = None

    def enableMusic(self, host_ip):
        if self._connected and self._music:
            raise AssertionError("Already in music mode!")

        self._host_ip = host_ip

        tempSock = socket.socket(socket.AF_INET, socket.SOCK_STREAM) #Setup listener
        tempSock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        tempSock.settimeout(5)

        tempSock.bind(("", 0))
        port = tempSock.getsockname()[1] #Get listener port

        tempSock.listen(3)

        if not self._connected:
            self.connect(True) #Basic connect for set_music

        self.command("set_music", [1, host_ip, port]) #MAGIC
        self.disconnect() #Disconnect from basic mode

        while 1:
            try:
                conn, addr = tempSock.accept()
                if addr[0] == self._ip: #Ignore wrong connections
                    tempSock.close() #Close listener
                    self._socket = conn #Replace socket with music one
                    self._connected = True
                    self._music = True
                    break
                else:
                    try:
                        logging.info("Rejecting connection to the music mode listener from %s", self._ip)
                        conn.close()
                    except:
                        pass
            except Exception as e:
                tempSock.close()
                raise ConnectionError("Yeelight with IP {} doesn't want to connect in music mode: {}".format(self._ip, e))

        logging.info("Yeelight device with IP %s is now in music mode", self._ip)

    def disableMusic(self):
        if not self._music:
            return

        if self._socket:
            self._socket.close()
            self._socket = None
        self._music = False
        logging.info("Yeelight device with IP %s is no longer using music mode", self._ip)

    def send(self, data: bytes, flags: int = 0):
        try:
            if not self._connected:
                self.connect()
            self._socket.send(data, flags)
        except Exception as e:
            self._connected = False
            raise e

    def recv(self, bufsize: int, flags: int = 0) -> bytes:
        try:
            if not self._connected:
                self.connect()
            return self._socket.recv(bufsize, flags)
        except Exception as e:
            self._connected = False
            raise e

    def command(self, api_method, param):
        try:
            msg = json.dumps({"id": 1, "method": api_method, "params": param}) + "\r\n"
            self.send(msg.encode())
        except Exception as e:
            logging.warning("Yeelight command error: %s", e)


class HueConnection(object):
    _connected = False
    _ip = ""
    _entGroup = -1
    _connection = ""
    _hueLights = []

    def __init__(self, ip):
        self._ip = ip

    def connect(self, hueGroup, *lights):
        self._entGroup = hueGroup
        self._hueLights = lights
        self.disconnect()

        url = "HTTP://" + str(self._ip) + "/api/" + bridgeConfig["config"]["hue"]["hueUser"] + "/groups/" + str(self._entGroup)
        r = requests.put(url, json={"stream":{"active":True}})
        logging.debug("Outgoing connection to hue Bridge returned: " + r.text)
        try:
            _opensslCmd = [_OPENSSL_BIN, 's_client', '-quiet', '-cipher', 'PSK-AES128-GCM-SHA256:@SECLEVEL=0', '-dtls1_2', '-psk', bridgeConfig["config"]["hue"]["hueKey"], '-psk_identity', bridgeConfig["config"]["hue"]["hueUser"], '-connect', self._ip + ':2100']
            self._connection = Popen(_opensslCmd, stdin=PIPE, stdout=None, stderr=PIPE)
            # Drain stderr in a daemon thread to prevent pipe buffer from filling
            # and deadlocking the openssl process (stderr pipe is OS-buffered and
            # will block the child if never consumed).
            def _drain_stderr(proc):
                try:
                    for _line in proc.stderr:
                        pass
                except Exception:
                    pass
            import threading as _thr
            _thr.Thread(target=_drain_stderr, args=[self._connection], daemon=True).start()
            sleep(1) # Wait for DTLS handshake
            err = self._connection.poll()
            if err is not None:
                self._connected = False
                self.disconnect()
                return
            self._connected = True
        except Exception as e:
            logging.info("Error connecting to Hue bridge for entertainment. Is a proper hueKey set? openssl connection returned: %s", e)
            self.disconnect()

    def disconnect(self):
        try:
            url = "HTTP://" + str(self._ip) + "/api/" + bridgeConfig["config"]["hue"]["hueUser"] + "/groups/" + str(self._entGroup)
            if self._connected:
                self._connection.kill()
            requests.put(url, json={"stream": {"active": False}}, timeout=3)
            self._connected = False
        except:
            pass

    def send(self, lights, hueGroup):
        arr = bytearray("HueStream", 'ascii')
        msg = [
                1, 0,     #Api version
                0,        #Sequence number, not needed
                0, 0,     #Zeroes
                0,        #0: RGB Color space, 1: XY Brightness
                0,        #Zero
              ]
        for id in lights:
            r, g, b = lights[id]
            msg.extend([    0,      #Type: Light
                            0, id,  #Light id (v1-type), 16 Bit
                            r, r,   #Red (or X) as 16 (2 * 8) bit value
                            g, g,   #Green (or Y)
                            b, b,   #Blue (or Brightness)
                            ])
        arr.extend(msg)
        logging.debug("Outgoing data to other Hue Bridge: " + arr.hex(','))
        try:
            self._connection.stdin.write(arr)
            self._connection.stdin.flush()
        except:
            logging.debug("Reconnecting to Hue bridge to sync. This is normal.") #Reconnect if the connection timed out
            self.connect(hueGroup)
            # Retry sending the frame once after reconnect
            try:
                self._connection.stdin.write(arr)
                self._connection.stdin.flush()
            except Exception as e:
                logging.debug("Hue bridge send failed after reconnect: %s", e)
