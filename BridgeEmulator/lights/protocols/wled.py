import socket
import urllib.request
import json
import math
import logManager
import requests
from functions.colors import convert_rgb_xy, convert_xy
from time import sleep, monotonic
from zeroconf import IPVersion, ServiceBrowser, ServiceStateChange, Zeroconf

logging = logManager.logger.get_logger(__name__)

discovered_lights = []
Connections = {}

# Hue effect name -> WLED segment parameters (seg.fx/sx/ix/pal). fx/pal IDs
# are WLED's real FX_MODE_*/palette constants (verified against WLED's
# upstream FX.h) and aligned with the equivalent mapping in the netmindz
# PhilipsHueV2 WLED usermod so all integration paths produce consistent
# WLED effects. sx/ix are defaults used only when the request doesn't
# supply dynamics.speed (for sx) -- see send_light_data().
HUE_EFFECT_TO_WLED_FX = {
    "no_effect":  {"fx": 0},                                     # Solid (FX_MODE_STATIC)
    "none":       {"fx": 0},                                     # classic v1 API "off" value
    "candle":     {"fx": 102, "sx": 128, "ix": 128, "pal": 2},    # Candle Multi (FX_MODE_CANDLE_MULTI) + Color 1 -- NOT plain Candle (88), which has a WLED bug: dereferences uninitialised data on first call after a mode change
    "fire":       {"fx": 66,  "sx": 128, "ix": 128, "pal": 2},    # Fire 2012 (FX_MODE_FIRE_2012) + Color 1
    "colorloop":  {"fx": 8,   "sx": 128, "ix": 128},              # Rainbow (FX_MODE_RAINBOW) -- classic v1 API "colorloop"; WLED has no effect literally named "Colorloop"
    "sparkle":    {"fx": 20,  "sx": 128, "ix": 128, "pal": 2},    # Sparkle (FX_MODE_SPARKLE) + Color 1
    "prism":      {"fx": 9,   "sx": 128, "ix": 128},              # Rainbow Cycle (FX_MODE_RAINBOW_CYCLE) -- uses its own colours
    "opal":       {"fx": 2,   "sx": 60,  "ix": 100, "pal": 2},    # Breath (FX_MODE_BREATH) + Color 1, slow and gentle
    "glisten":    {"fx": 80,  "sx": 180, "ix": 200, "pal": 2},    # Twinkle Fox (FX_MODE_TWINKLEFOX) + Color 1, faster/more intense per Hue's own description
    "sunrise":    {"fx": 104, "sx": 128, "ix": 128},              # Sunrise (FX_MODE_SUNRISE) -- uses its own colours; this is the field name observed on the wire by sibling usermods
    "sunbeam":    {"fx": 104, "sx": 128, "ix": 128},              # alias for "sunrise" in case the Bridge sends this name instead -- not advertised (see Light.py)
    "cosmos":     {"fx": 2,   "sx": 40,  "ix": 128, "pal": 2},    # Breath (FX_MODE_BREATH) + Color 1, pulses base colour off<->full per Hue's description
    "enchant":    {"fx": 51,  "sx": 100, "ix": 128, "pal": 2},    # Fairytwinkle (FX_MODE_FAIRYTWINKLE) + Color 1, whimsical multicolor twinkle
    "underwater": {"fx": 101, "sx": 80,  "ix": 128},              # Pacifica (FX_MODE_PACIFICA) -- uses its own ocean-themed colours
}


def on_mdns_discover(zeroconf, service_type, name, state_change):
    global discovered_lights
    if "wled" in name and state_change is ServiceStateChange.Added:
        info = zeroconf.get_service_info(service_type, name)
        if info:
            addresses = ["%s" % (socket.inet_ntoa(addr))
                         for addr in info.addresses]
            discovered_lights.append([addresses[0], name])


def discover(detectedLights, device_ips):
    logging.info('<WLED> discovery started')
    ip_version = IPVersion.V4Only
    zeroconf = Zeroconf(ip_version=ip_version)
    services = "_http._tcp.local."
    browser = ServiceBrowser(zeroconf, services, handlers=[on_mdns_discover])
    sleep(2)
    if len(discovered_lights) == 0:
        # Didn't find anything using mdns, trying device_ips
        logging.info(
            "<WLED> Nothing found using mDNS, trying device_ips method...")
        for ip in device_ips:
            try:
                response = requests.get(
                    "http://" + ip + "/json/info", timeout=3)
                if response.status_code == 200:
                    json_resp = json.loads(response.content)
                    if json_resp['brand'] == "WLED":
                        discovered_lights.append([ip, json_resp['name']])
            except Exception as e:
                logging.debug("<WLED> ip %s is unknown device", ip)

    lights = []
    for device in discovered_lights:
        try:
            x = WledDevice(device[0], device[1])
            logging.info("<WLED> Found device: %s with %d segments" %
                         (device[1], x.segmentCount))
            modelid = "LST002"  # Gradient Strip
            segmentid = 0
            for _ in range(1, x.segmentCount+1):
                lights.append({"protocol": "wled",
                               "name": x.name + "_seg" + str(segmentid),
                               "modelid": modelid,
                               "protocol_cfg": {
                                   "ip": x.ip,
                                   "ledCount": x.segments[segmentid]["len"],
                                   "mdns_name": device[1],
                                   "mac": x.mac,
                                   "segmentId": segmentid,
                                   "segment_start": x.segments[segmentid]["start"],
                                   "udp_port": x.udpPort
                               }
                               })
                segmentid = segmentid + 1
            for light in lights:
                detectedLights.append(light)
        except:
            break


def set_light(light, data):
    ip = light.protocol_cfg['ip']
    if ip in Connections:
        c = Connections[ip]
    else:
        c = WledDevice(ip, light.protocol_cfg['mdns_name'])
        Connections[ip] = c

    if "lights" in data:
        # We ignore the segment count of hue provides atm
        destructured_data = data["lights"][list(data["lights"].keys())[0]]
        send_light_data(c, light, destructured_data)
    else:
        send_light_data(c, light, data)



# Keep WLED HTTP JSON payloads comfortably under ESP8266/ESP32 buffer limits:
# compact "RRGGBB" (~9 B/LED) fits <=150 LEDs (~1.35 KB) in one POST; indexed
# chunking [idx, "RRGGBB", ...] (~13 B/LED) keeps each POST ~1.1 KB.
GRADIENT_SINGLE_REQUEST_MAX = 150
GRADIENT_CHUNK_SIZE = 80


def _extract_gradient_rgb(gradient):
    points = gradient.get("points", []) if isinstance(gradient, dict) else []
    rgbs = []
    for pt in points:
        if isinstance(pt, dict):
            xy = pt.get("color", {}).get("xy") or pt.get("xy")
            if isinstance(xy, dict) and "x" in xy and "y" in xy:
                rgbs.append(list(convert_xy(xy["x"], xy["y"], 255)))
            elif isinstance(xy, (list, tuple)) and len(xy) >= 2:
                rgbs.append(list(convert_xy(xy[0], xy[1], 255)))
        elif isinstance(pt, (list, tuple)) and len(pt) >= 2:
            rgbs.append(list(convert_xy(pt[0], pt[1], 255)))
    mode = gradient.get("mode", "interpolated_palette") if isinstance(gradient, dict) else "interpolated_palette"
    if mode == "interpolated_palette_mirrored" and len(rgbs) > 1:
        rgbs = rgbs + list(reversed(rgbs[:-1]))
    return rgbs, mode


def _build_gradient_pixels(rgbs, count, mode="interpolated_palette"):
    if not rgbs or count <= 0:
        return []
    if len(rgbs) == 1:
        return [list(rgbs[0])] * count
    if mode == "random_pixelated":
        return [list(rgbs[min(int(i * len(rgbs) / count), len(rgbs) - 1)]) for i in range(count)]
    pixels = []
    segs = len(rgbs) - 1
    denom = count - 1 if count > 1 else 1
    for i in range(count):
        pos = (i / denom) * segs
        idx = min(int(pos), segs - 1)
        frac = pos - idx
        c0, c1 = rgbs[idx], rgbs[idx + 1]
        pixels.append([round(c0[ch] + (c1[ch] - c0[ch]) * frac) for ch in range(3)])
    return pixels


def _send_gradient(c, light, seg, gradient):
    rgbs, mode = _extract_gradient_rgb(gradient)
    if not rgbs:
        return False
    count = int(light.protocol_cfg.get("ledCount") or c.ledCount or 0)
    if count <= 0:
        seg["col"] = [rgbs[0]]
        return False
    pixels = _build_gradient_pixels(rgbs, count, mode)
    seg["fx"] = 0
    # Freeze the segment so WLED keeps seg.i per-pixel overrides instead of overwriting them.
    seg["frz"] = True
    # Keep col[0] representative for WLED state and diyHue readback.
    seg["col"] = [rgbs[0]]
    hex_pixels = [f"{r:02X}{g:02X}{b:02X}" for r, g, b in pixels]
    if count <= GRADIENT_SINGLE_REQUEST_MAX:
        chunk_seg = dict(seg)
        chunk_seg["i"] = hex_pixels
        c.sendJson({"seg": [chunk_seg]})
    else:
        for offset in range(0, count, GRADIENT_CHUNK_SIZE):
            chunk = hex_pixels[offset:offset + GRADIENT_CHUNK_SIZE]
            chunk_seg = dict(seg) if offset == 0 else {"id": seg["id"]}
            # WLED per-pixel indexed syntax: [idx, color, idx+1, color, ...]
            pairs = []
            for j, hx in enumerate(chunk):
                pairs.append(offset + j)
                pairs.append(hx)
            chunk_seg["i"] = pairs
            c.sendJson({"seg": [chunk_seg]})
    return True


def send_light_data(c, light, data):
    state = {}
    # Always turn on the segment and handle the on/off at light level
    seg = {
        "id": light.protocol_cfg['segmentId'],
        "on": True
    }
    for k, v in data.items():
        if k == "on":
            # Handle on/off at light level
            if v:
                seg["on"] = True
            else:
                seg["on"] = False
        elif k == "bri":
            seg["bri"] = v+1
        elif k == "ct":
            kelvin = round(translateRange(v, 153, 500, 6500, 2000))
            color = kelvinToRgb(kelvin)
            seg["col"] = [[color[0], color[1], color[2]]]
            seg["fx"] = 0
            seg["frz"] = False
        elif k == "xy":
            color = convert_xy(v[0], v[1], 255)
            seg["col"] = [[color[0], color[1], color[2]]]
            seg["fx"] = 0
            seg["frz"] = False
        elif k == "effect":
            effect_cfg = HUE_EFFECT_TO_WLED_FX.get(v)
            if effect_cfg is not None:
                seg["fx"] = effect_cfg["fx"]
                if "pal" in effect_cfg:
                    seg["pal"] = effect_cfg["pal"]
                speed = light.dynamics.get("speed")
                if speed:
                    seg["sx"] = round(clamp(speed, 0, 1) * 255)
                elif "sx" in effect_cfg:
                    seg["sx"] = effect_cfg["sx"]
                if "ix" in effect_cfg:
                    seg["ix"] = effect_cfg["ix"]
            else:
                logging.warning("<WLED> Unknown Hue effect '%s', ignoring", v)
        elif k == "alert" and v != "none":
            state = c.getSegState(light.protocol_cfg['segmentId'])
            c.setBriSeg(0, light.protocol_cfg['segmentId'])
            sleep(0.6)
            c.setBriSeg(state["bri"], light.protocol_cfg['segmentId'])
            return
    if "gradient" in data:
        if _send_gradient(c, light, seg, data["gradient"]):
            return
    state["seg"] = [seg]
    c.sendJson(state)

def get_light_state(light):
    # No HTTP polling while the light streams: the frames arrive over UDP and
    # the requests only load the controller and the WiFi.
    if light.state.get("mode") == "streaming":
        return {}
    ip = light.protocol_cfg['ip']
    if ip in Connections:
        c = Connections[ip]
    else:
        c = WledDevice(ip, light.protocol_cfg['mdns_name'])
        Connections[ip] = c
    return c.getSegState(light.protocol_cfg['segmentId'])


def translateRange(value, leftMin, leftMax, rightMin, rightMax):
    leftSpan = leftMax - leftMin
    rightSpan = rightMax - rightMin
    valueScaled = float(value - leftMin) / float(leftSpan)
    return rightMin + (valueScaled * rightSpan)


def clamp(num, min_val, max_val):
    return max(min(num, max_val), min_val)


def kelvinToRgb(temp):
    tmpKelvin = clamp(temp, 1000, 40000) / 100
    r = 255 if tmpKelvin <= 66 else clamp(
        329.698727446 * pow(tmpKelvin - 60, -0.1332047592), 0, 255)
    g = clamp(99.4708025861 * math.log(tmpKelvin) - 161.1195681661, 0,
              255) if tmpKelvin <= 66 else clamp(288.1221695283 * (pow(tmpKelvin - 60, -0.0755148492)), 0, 255)
    if tmpKelvin >= 66:
        b = 255
    elif tmpKelvin <= 19:
        b = 0
    else:
        b = clamp(138.5177312231 * math.log(tmpKelvin - 10) -
                  305.0447927307, 0, 255)
    return [r, g, b]


class WledDevice:

    def __init__(self, ip, mdns_name):
        self.ip = ip
        self.name = mdns_name.split(".")[0]
        self.url = 'http://' + self.ip
        self.ledCount = 0
        self.mac = None
        self.segmentCount = 1  # Default number of segments in WLED
        self.segments = []
        self.getInitialState()

    def getInitialState(self):
        self.state = self.getLightState()
        self.getInfo()
    
    def getInfo(self):
        self.ledCount = self.state['info']['leds']['count']
        self.mac = ':'.join(self.state[
                            'info']['mac'][i:i+2] for i in range(0, 12, 2))
        self.segments = self.state['state']['seg']
        self.segmentCount = len(self.segments)
        self.udpPort = self.state['info']['udpport']

    HTTP_TIMEOUT = 2      # s; without a timeout a hanging request blocked the state sync
    STATE_CACHE = 2.0     # s; all segments of a device share one request per sync round

    def getLightState(self):
        # /json/si is state + info, without the effect and palette names of /json
        with urllib.request.urlopen(self.url + '/json/si', timeout=self.HTTP_TIMEOUT) as resp:
            data = json.loads(resp.read())
            return data

    def _cachedLightState(self):
        now = monotonic()
        cached = getattr(self, "_state_cache", None)
        if cached is not None and now - cached[0] < self.STATE_CACHE:
            return cached[1]
        data = self.getLightState()
        self._state_cache = (now, data)
        return data

    def getSegState(self, seg):
        state = {}
        data = self._cachedLightState()['state']
        seg = data['seg'][seg]
        # send_light_data sends Hue's 1-254 as bri + 1, so undo that and keep the
        # value in Hue's range (WLED's 255 would otherwise come back as 255).
        state['bri'] = clamp(seg['bri'] - 1, 1, 254)
        state['on'] = seg['on']
        # Weird division by zero when a color is 0
        r = int(seg['col'][0][0])+1
        g = int(seg['col'][0][1])+1
        b = int(seg['col'][0][2])+1
        state['xy'] = convert_rgb_xy(r, g, b)
        state["colormode"] = "xy"
        return state

    def setRGBSeg(self, r, g, b, seg):
        state = {"seg": [{"id": seg, "col": [[r, g, b]]}]}
        self.sendJson(state)

    def setOnSeg(self, on, seg):
        state = {"seg": [{"id": seg, "on": on}]}
        self.sendJson(state)

    def setBriSeg(self, bri, seg):
        state = {"seg": [{"id": seg, "bri": bri}]}
        self.sendJson(state)

    def sendJson(self, data):
        req = urllib.request.Request(self.url + "/json")
        req.add_header('Content-Type', 'application/json; charset=utf-8')
        jsondata = json.dumps(data)
        jsondataasbytes = jsondata.encode('utf-8')
        req.add_header('Content-Length', len(jsondataasbytes))
        self._state_cache = None
        response = urllib.request.urlopen(req, jsondataasbytes, timeout=self.HTTP_TIMEOUT)
