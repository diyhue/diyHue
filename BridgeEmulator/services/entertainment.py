from time import sleep
import logManager
import configManager
import requests
import socket, json, uuid
from subprocess import Popen, PIPE
from functions.colors import convert_rgb_xy, convert_xy
import paho.mqtt.publish as publish
import time
logging = logManager.logger.get_logger(__name__)
bridgeConfig = configManager.bridgeConfig.yaml_config

cieTolerance = 0.03 # new frames will be ignored if the color  change is smaller than this values
briTolerange = 16 # new frames will be ignored if the brightness change is smaller than this values
lastAppliedFrame = {}
YeelightConnections = {}

def skipSimilarFrames(light, color, brightness):
    if light not in lastAppliedFrame: # check if light exist in dictionary
        lastAppliedFrame[light] = {"xy": [0,0], "bri": 0}

    if lastAppliedFrame[light]["xy"][0] + cieTolerance < color[0] or color[0] < lastAppliedFrame[light]["xy"][0] - cieTolerance:
        lastAppliedFrame[light]["xy"] = color
        return 2
    if lastAppliedFrame[light]["xy"][1] + cieTolerance < color[1] or color[1] < lastAppliedFrame[light]["xy"][1] - cieTolerance:
        lastAppliedFrame[light]["xy"] = color
        return 2
    if lastAppliedFrame[light]["bri"] + briTolerange < brightness or brightness < lastAppliedFrame[light]["bri"] - briTolerange:
        lastAppliedFrame[light]["bri"] = brightness
        return 1
    return 0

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

GRADIENT_MODELS = ["LCX001", "LCX002", "LCX003", "915005987201", "LCX004"]
NATIVE_PROTOCOLS = ["native", "native_multi", "native_single"]
STREAM_MAGIC = b'\x48\x75\x65\x53\x74\x72\x65\x61\x6d'  # "HueStream"
END_OF_FRAME = object()


def _read16(data, pos):
    return data[pos] * 256 + data[pos + 1]


def _frameLayout(data, group):
    """Return (apiVersion, first channel offset, end offset, channel size) of a HueStream frame."""
    if data[9] == 1:
        return 1, 16, len(data), 9
    if data[9] == 2:
        return 2, 52, len(group.getV2Api()["channels"]) * 7 + 52, 7
    return 0, 0, 0, 0


def _decodeColor(data, pos):
    """Return (r, g, b, bri, xy). For the RGB color space, bri is 0 and xy is None."""
    if data[14] == 0:  # rgb colorspace
        r = int(_read16(data, pos) / 256)
        g = int(_read16(data, pos + 2) / 256)
        b = int(_read16(data, pos + 4) / 256)
        return r, g, b, 0, None
    if data[14] == 1:  # cie colorspace
        x = _read16(data, pos) / 65535
        y = _read16(data, pos + 2) / 65535
        bri = int(_read16(data, pos + 4) / 256)
        r, g, b = convert_xy(x, y, bri)
        return r, g, b, bri, [x, y]
    return 0, 0, 0, 0, None


def _applyStreamState(light, r, g, b, bri, xy):
    if r == 0 and g == 0 and b == 0:
        light.state["on"] = False
    elif bri == 0:
        light.state.update({"on": True, "bri": int((r + g + b) / 3), "xy": convert_rgb_xy(r, g, b), "colormode": "xy"})
    else:
        light.state.update({"on": True, "bri": bri, "xy": xy, "colormode": "xy"})


def _streamActive(group):
    return bridgeConfig["groups"][group.id_v1].stream["active"]


def _sendUdp(ip, port, payload):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM) # UDP
    sock.sendto(payload, (ip.split(":")[0], port))


def _collectMqtt(frame, light):
    operation = skipSimilarFrames(light.id_v1, light.state["xy"], light.state["bri"])
    topic = light.protocol_cfg["command_topic"]
    if operation == 1:
        frame.mqtt.append({"topic": topic, "payload": json.dumps({"brightness": light.state["bri"], "transition": 0.2})})
    elif operation == 2:
        frame.mqtt.append({"topic": topic, "payload": json.dumps({"color": {"x": light.state["xy"][0], "y": light.state["xy"][1]}, "transition": 0.15})})


def _collectWled(frame, light, r, g, b):
    cfg = light.protocol_cfg
    segments = frame.wled.setdefault(cfg["ip"], {})
    if cfg["segmentId"] not in segments:
        segments[cfg["segmentId"]] = {"ledCount": cfg["ledCount"], "start": cfg["segment_start"], "udp_port": cfg["udp_port"]}
    segments[cfg["segmentId"]]["color"] = [r, g, b]


def _sendNative(nativeLights):
    for ip, segments in nativeLights.items():
        udpmsg = bytearray()
        for index, (r, g, b) in segments.items():
            udpmsg += bytes([index, r, g, b])
        _sendUdp(ip, 2100, udpmsg)


def _sendEsphome(esphomeLights):
    for ip, light in esphomeLights.items():
        _sendUdp(ip, 2100, bytearray([0] + light["color"]))


def _sendMqtt(mqttLights):
    if not mqttLights:
        return
    mqttConfig = bridgeConfig["config"]["mqtt"]
    auth = None
    if mqttConfig["mqttUser"] != "" and mqttConfig["mqttPassword"] != "":
        auth = {'username': mqttConfig["mqttUser"], 'password': mqttConfig["mqttPassword"]}
    publish.multiple(mqttLights, hostname=mqttConfig["mqttServer"], port=mqttConfig["mqttPort"], auth=auth)


def _sendWled(wledLights):
    wled_udpmode = 4 #DNRGB mode
    wled_secstowait = 2
    udphead = bytes([wled_udpmode, wled_secstowait])
    for ip, segments in wledLights.items():
        for segment in segments.values():
            start_seg = segment["start"].to_bytes(2, "big")
            color = bytes(segment["color"] * int(segment["ledCount"]))
            _sendUdp(ip, segment["udp_port"], udphead + start_seg + color)


class _Frame:
    """Light commands from one HueStream frame, grouped by transport."""

    def __init__(self):
        self.native = {}
        self.esphome = {}
        self.mqtt = []
        self.wled = {}
        self.non_udp = []


class _EntertainmentSession:
    def __init__(self, group):
        self.group = group
        self.lights_v1 = {}
        self.lights_v2 = []
        self.hueGroup = -1
        self.hueGroupLights = {}
        self.hue = None
        self.host_ip = None
        self.frameID = 1
        self.prev_frame_time = 0
        self.non_UDP_update_counter = 0

    def prepareLights(self):
        for ref in self.group.lights:
            light = ref()
            self.lights_v1[int(light.id_v1)] = light
            # If the lights' Hue bridge has an entertainment group with the same name as this current group, we use it to sync the lights.
            if light.protocol == "hue" and get_hue_entertainment_group(light, self.group.name) != -1:
                self.hueGroup = get_hue_entertainment_group(light, self.group.name)
                self.hueGroupLights[int(light.protocol_cfg["id"])] = []
            state = bridgeConfig["lights"][light.id_v1].state
            state["mode"] = "streaming"
            state["on"] = True
            state["colormode"] = "xy"

    def mapV2Channels(self):
        """Map each v2 channel to its light. lightNr counts the channels of the same light."""
        v2LightNr = {}
        for channel in self.group.getV2Api()["channels"]:
            lightObj = getObject(channel["members"][0]["service"]["rid"])
            v2LightNr[lightObj.id_v1] = v2LightNr.get(lightObj.id_v1, -1) + 1
            self.lights_v2.append({"light": lightObj, "lightNr": v2LightNr[lightObj.id_v1]})

    def connectHueBridge(self):
        """Connect to a Hue bridge that has a suitable entertainment group for at least one light."""
        if self.hueGroup == -1:
            return
        self.hue = HueConnection(bridgeConfig["config"]["hue"]["ip"])
        self.hue.connect(self.hueGroup, self.hueGroupLights)
        if self.hue._connected == False:
            self.hueGroupLights = {} # on a failed connection, empty the list

    def disconnectHueBridge(self):
        if self.hue is not None:
            self.hue.disconnect()

    def syncStream(self, stdout):
        """Find the frame size from the first two HueStream headers.

        Return the frame size, or None when the stream stops first.
        """
        initMatchBytes = 0
        while _streamActive(self.group):
            readByte = stdout.read(1)
            logging.debug(readByte)
            initMatchBytes = initMatchBytes + 1 if readByte in STREAM_MAGIC else 0
            if initMatchBytes == 9:
                frameBites = self.frameID - 8
                logging.debug("frameBites: " + str(frameBites))
                stdout.read(frameBites - 9) # sync streaming bytes
                self.frameID += 1
                return frameBites
            self.frameID += 1
        return None

    def streamFrames(self, p, frameBites):
        while _streamActive(self.group):
            new_frame_time = time.time()
            data = p.stdout.read(frameBites)
            if data[:9].decode('utf-8') != "HueStream":
                logging.info("HueStream was missing in the frame")
                p.kill()
                self.disconnectHueBridge()
                continue
            self.applyFrame(data)
            self.logFps(new_frame_time)

    def logFps(self, new_frame_time):
        if new_frame_time - self.prev_frame_time > 1:
            fps = 1.0 / (time.time() - new_frame_time)
            self.prev_frame_time = new_frame_time
            logging.info("Entertainment FPS: " + str(fps))

    def channelLight(self, data, i, apiVersion):
        """Return the light of the channel at offset i, END_OF_FRAME, or None when the light is unknown."""
        if apiVersion == 2:
            return self.lights_v2[data[i]]["light"]
        if data[i] == 0:  # Type of device 0x00 = Light
            light_id = _read16(data, i + 1)
            return END_OF_FRAME if light_id == 0 else self.lights_v1[light_id]
        if data[i] == 1:  # Type of device Gradient Strip
            return findGradientStrip(self.group)
        return None

    def nativeIndexes(self, light, data, i, apiVersion):
        if light.modelid not in GRADIENT_MODELS:
            return [light.protocol_cfg["light_nr"] - 1]
        if apiVersion == 2:
            return [self.lights_v2[data[i]]["lightNr"]]
        if data[i] == 1: # individual strip address
            return [_read16(data, i + 1)]
        return range(7)  # whole strip

    def sendYeelight(self, light, r, g, b):
        enableMusic(light.protocol_cfg["ip"], self.host_ip)
        c = YeelightConnections[light.protocol_cfg["ip"]]
        operation = skipSimilarFrames(light.id_v1, light.state["xy"], light.state["bri"])
        if operation == 1:
            c.command("set_bright", [int(light.state["bri"] / 2.55), "smooth", 200])
        elif operation == 2:
            c.command("set_rgb", [(r * 65536) + (g * 256) + b, "smooth", 200])

    def collect(self, frame, light, r, g, b, data, i, apiVersion):
        """Add the channel color to the transport of the light."""
        proto = light.protocol
        if proto in NATIVE_PROTOCOLS:
            segments = frame.native.setdefault(light.protocol_cfg["ip"], {})
            for index in self.nativeIndexes(light, data, i, apiVersion):
                segments[index] = [r, g, b]
        elif proto == "esphome":
            frame.esphome.setdefault(light.protocol_cfg["ip"], {})["color"] = [r, g, b, int(max(r, g, b))]
        elif proto == "mqtt":
            _collectMqtt(frame, light)
        elif proto == "yeelight":
            self.sendYeelight(light, r, g, b)
        elif proto == "wled":
            _collectWled(frame, light, r, g, b)
        elif proto == "hue" and int(light.protocol_cfg["id"]) in self.hueGroupLights:
            self.hueGroupLights[int(light.protocol_cfg["id"])] = [r, g, b]
        elif light not in frame.non_udp:
            frame.non_udp.append(light)

    def updateNextNonUdpLight(self, lights):
        """Send to one non-UDP light per frame, round robin."""
        if not lights:
            return
        light = lights[self.non_UDP_update_counter]
        operation = skipSimilarFrames(light.id_v1, light.state["xy"], light.state["bri"])
        if operation == 1:
            light.setV1State({"bri": light.state["bri"], "transitiontime": 3})
        elif operation == 2:
            light.setV1State({"xy": light.state["xy"], "transitiontime": 3})
        self.non_UDP_update_counter = self.non_UDP_update_counter + 1 if self.non_UDP_update_counter < len(lights) - 1 else 0

    def send(self, frame):
        _sendNative(frame.native)
        _sendEsphome(frame.esphome)
        _sendMqtt(frame.mqtt)
        _sendWled(frame.wled)
        if self.hueGroupLights:
            self.hue.send(self.hueGroupLights, self.hueGroup)
        self.updateNextNonUdpLight(frame.non_udp)

    def applyFrame(self, data):
        frame = _Frame()
        apiVersion, i, end, channelSize = _frameLayout(data, self.group)
        colorOffset = 3 if apiVersion == 1 else 1
        while i < end:
            light = self.channelLight(data, i, apiVersion)
            if light is END_OF_FRAME:
                break
            if light == None:
                logging.info("error in light identification")
                break
            r, g, b, bri, xy = _decodeColor(data, i + colorOffset)
            logging.debug("Frame: " + str(self.frameID) + " Light:" + str(light.name) + " RED: " + str(r) + ", GREEN: " + str(g) + ", BLUE: " + str(b) )
            _applyStreamState(light, r, g, b, bri, xy)
            self.collect(frame, light, r, g, b, data, i, apiVersion)
            self.frameID = 1 if self.frameID == 24 else self.frameID + 1
            i += channelSize
        self.send(frame)


def entertainmentService(group, user):
    logging.debug("User: " + user.username)
    logging.debug("Key: " + user.client_key)
    groupConfig = bridgeConfig["groups"][group.id_v1]
    groupConfig.stream["owner"] = user.username
    groupConfig.state = {"all_on": True, "any_on": True}
    session = _EntertainmentSession(group)
    session.prepareLights()
    session.mapV2Channels()
    logging.debug(session.lights_v1)
    logging.debug(session.lights_v2)
    opensslCmd = ['openssl', 's_server', '-dtls', '-psk', user.client_key, '-psk_identity', user.username, '-nocert', '-accept', '2100', '-quiet']
    p = Popen(opensslCmd, stdin=PIPE, stdout=PIPE, stderr=PIPE)
    session.connectHueBridge()
    session.host_ip = bridgeConfig["config"]["ipaddress"]
    p.stdout.read(1) # read one byte so the init function will correctly detect the frameBites
    try:
        frameBites = session.syncStream(p.stdout)
        if frameBites is not None:
            session.streamFrames(p, frameBites)
    except Exception as e: #Assuming the only exception is a network timeout, please don't scream at me
        logging.info("Entertainment Service was syncing and has timed out, stopping server and clearing state" + str(e))

    p.kill()
    groupConfig.stream["owner"] = None
    session.disconnectHueBridge()
    groupConfig.stream["active"] = False
    for light in group.lights:
         bridgeConfig["lights"][light().id_v1].state["mode"] = "homeautomation"
    logging.info("Entertainment service stopped")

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
            _opensslCmd = ['openssl', 's_client', '-quiet', '-cipher', 'PSK-AES128-GCM-SHA256', '-dtls', '-psk', bridgeConfig["config"]["hue"]["hueKey"], '-psk_identity', bridgeConfig["config"]["hue"]["hueUser"], '-connect', self._ip + ':2100']
            self._connection = Popen(_opensslCmd, stdin=PIPE, stdout=None, stderr=None) # Open a dtls connection to the Hue bridge
            self._connected = True
            sleep(1) # Wait a bit to catch errors
            err = self._connection.poll()
            if err != None:
                raise ConnectionError(err)
        except Exception as e:
            logging.info("Error connecting to Hue bridge for entertainment. Is a proper hueKey set? openssl connection returned: %s", e)
            self.disconnect()

    def disconnect(self):
        try:
            url = "HTTP://" + str(self._ip) + "/api/" + bridgeConfig["config"]["hue"]["hueUser"] + "/groups/" + str(self._entGroup)
            if self._connected:
                self._connection.kill()
            requests.put(url, data={"stream":{"active":False}})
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
            self.disconnect()
            self.connect(hueGroup)
