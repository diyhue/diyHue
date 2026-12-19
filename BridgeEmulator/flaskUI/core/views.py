from flask import render_template, request, Blueprint, redirect, url_for, make_response, send_file
from werkzeug.security import check_password_hash
from functools import wraps
from flaskUI.core.forms import LoginForm
import flask_login
import uuid
import json
from copy import deepcopy
import configManager
from HueObjects import ApiUser
from flaskUI.core import User, isLocalRequest
from lights.light_types import lightTypes
from sensors.sensor_types import sensorTypes
from subprocess import check_output
from pprint import pprint
import os
import sys
import ssl
import time
import ipaddress
import urllib.request
import urllib.error
import logManager
import subprocess
logging = logManager.logger.get_logger(__name__)
bridgeConfig = configManager.bridgeConfig.yaml_config
core = Blueprint('core',__name__)

HUESYNCBOX_CONFIG = "/opt/hue-emulator/config/huesyncbox.json"

def _sync_key_present():
    """True when a Sync Box pairing (client key) is stored on this bridge."""
    ent = bridgeConfig["config"].get("entertainment") or {}
    if ent.get("client_key"):
        return True
    for user in bridgeConfig["apiUsers"].values():
        if user.client_key and "syncbox" in (user.name or "").lower():
            return True
    return False

def _discover_syncboxes(timeout=2.5):
    """Find Hue Sync Boxes on the LAN via mDNS (_huesync._tcp)."""
    try:
        from zeroconf import Zeroconf, ServiceBrowser, ServiceListener
    except ImportError:
        return []
    found = []

    class _Listener(ServiceListener):
        def add_service(self, zc, type_, name):
            info = zc.get_service_info(type_, name, 3000)
            if not info:
                return
            props = {k.decode(): v.decode(errors='replace') for k, v in info.properties.items()}
            for address in info.parsed_addresses():
                if ':' in address:
                    continue
                found.append({"host": address, "name": props.get("name", name),
                              "uniqueid": props.get("uniqueid"),
                              "devicetype": props.get("devicetype")})

        def update_service(self, *args):
            pass

        def remove_service(self, *args):
            pass

    zc = Zeroconf()
    try:
        ServiceBrowser(zc, "_huesync._tcp.local.", _Listener())
        time.sleep(timeout)
    finally:
        zc.close()
    seen = set()
    unique = []
    for box in found:
        if box["host"] not in seen:
            seen.add(box["host"])
            unique.append(box)
    return unique

def _syncbox_register(host, timeout=60):
    """Wait for the Sync Box button press and register the WebUI user."""
    url = "https://%s/api/v1/registrations" % host
    data = json.dumps({"appName": "DiyHue WebUI", "instanceName": "hue-webui"}).encode()
    ctx = ssl._create_unverified_context()
    deadline = time.monotonic() + timeout
    last_error = "button not pressed"
    while time.monotonic() < deadline:
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5, context=ctx) as resp:
                info = json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            try:
                info = json.loads(exc.read().decode())
            except Exception:
                info = {}
        except Exception as exc:
            last_error = str(exc)
            time.sleep(1.5)
            continue
        if info.get("accessToken"):
            cfg = {"host": host, "token": info["accessToken"],
                   "registration_id": info.get("registrationId")}
            with open(HUESYNCBOX_CONFIG, "w") as fh:
                json.dump(cfg, fh)
            os.chmod(HUESYNCBOX_CONFIG, 0o600)
            return info
        last_error = info.get("message", "unexpected response")
        time.sleep(1.5)
    raise TimeoutError(last_error)

_BOXSTATE_CACHE = {"ts": 0, "data": None}

def _huesyncbox_state():
    """Current Sync Box execution state.

    The box accepts only a few connections, so the state is cached for a
    couple of seconds instead of being read on every request.
    """
    now = time.monotonic()
    if _BOXSTATE_CACHE["data"] is not None and now - _BOXSTATE_CACHE["ts"] < 5:
        return _BOXSTATE_CACHE["data"]
    status, data = _huesyncbox_call("GET", "/execution")
    try:
        _, behavior = _huesyncbox_call("GET", "/behavior")
    except Exception:
        behavior = {}
    mode = data.get("mode")
    video = data.get("video") or {}
    game = data.get("game") or {}
    music = data.get("music") or {}
    current = {"video": video, "game": game, "music": music}.get(mode, video)
    state = {
        "sync_active": bool(data.get("syncActive")),
        "mode": mode,
        "hdmi_active": bool(data.get("hdmiActive")),
        "hdmi_source": data.get("hdmiSource"),
        "brightness": data.get("brightness"),
        "intensity": current.get("intensity"),
        "background_lighting": bool(video.get("backgroundLighting", False)),
        "game_background_lighting": bool(game.get("backgroundLighting", False)),
        "arc_bypass_mode": bool(behavior.get("arcBypassMode")),
        "force_dovi_native": bool(behavior.get("forceDoviNative")),
    }
    _BOXSTATE_CACHE["data"] = state
    _BOXSTATE_CACHE["ts"] = now
    return state

def _huesyncbox_call(method, path, payload=None):
    """Call the Sync Box local API (https, token from huesyncbox.json)."""
    with open(HUESYNCBOX_CONFIG) as fh:
        box = json.load(fh)
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        "https://%s/api/v1%s" % (box["host"], path), data=data, method=method,
        headers={"Authorization": "Bearer " + box["token"],
                 "Content-Type": "application/json"})
    ctx = ssl._create_unverified_context()
    with urllib.request.urlopen(req, timeout=6, context=ctx) as resp:
        body = resp.read().decode()
        return resp.status, (json.loads(body) if body else None)

def login_or_local(view):
    """login_required, except for requests from the bridge host itself."""
    protected = flask_login.login_required(view)
    @wraps(view)
    def wrapper(*args, **kwargs):
        if isLocalRequest():
            return view(*args, **kwargs)
        return protected(*args, **kwargs)
    return wrapper

@core.route('/')
@flask_login.login_required
def index():
    return render_template('index.html', groups=bridgeConfig["groups"], lights=bridgeConfig["lights"])

@core.route('/get-key')
@login_or_local
def get_key():
    # The web interface uses its own user: only that user may change every
    # config key (see restful.fullConfigAccess), apps get the Hue allowlist.
    for username, user in bridgeConfig["apiUsers"].items():
        if user.name == 'WebUi':
            return username
    # generate a new user for the web interface
    username = str(uuid.uuid1()).replace('-', '')
    bridgeConfig["apiUsers"][username] = ApiUser.ApiUser(username, 'WebUi', None)
    configManager.bridgeConfig.mark_dirty("config")
    return username

@core.route('/huesyncbox/execution', methods=['GET', 'PUT'])
@login_or_local
def huesyncbox_execution():
    """Sync Box device state and controls for the Devices page."""
    try:
        with open(HUESYNCBOX_CONFIG) as fh:
            pass
    except FileNotFoundError:
        return {"configured": False}
    if request.method == 'GET':
        try:
            return {"configured": True, "state": _huesyncbox_state()}
        except Exception as exc:
            logging.error("huesyncbox execution state failed: %s", exc)
            return {"configured": True, "error": str(exc)}, 502
    payload = request.get_json(silent=True) or {}
    update = {}
    if "backgroundLighting" in payload:
        update["backgroundLighting"] = bool(payload["backgroundLighting"])
    if "hdmiSource" in payload:
        source = str(payload["hdmiSource"])
        if source not in ("input1", "input2", "input3", "input4"):
            return {"error": "invalid HDMI input"}, 400
        update["hdmiSource"] = source
    if "brightness" in payload:
        try:
            level = int(payload["brightness"])
        except (TypeError, ValueError):
            return {"error": "invalid brightness"}, 400
        if not 0 <= level <= 200:
            return {"error": "brightness must be 0-200"}, 400
        update["brightness"] = level
    if "intensity" in payload:
        intensity = str(payload["intensity"])
        if intensity not in ("subtle", "moderate", "high", "intense"):
            return {"error": "invalid intensity"}, 400
        update["intensity"] = intensity
    behavior_update = {}
    if "arcBypassMode" in payload:
        behavior_update["arcBypassMode"] = 1 if payload["arcBypassMode"] else 0
    if "forceDoviNative" in payload:
        behavior_update["forceDoviNative"] = 1 if payload["forceDoviNative"] else 0
    if not update and not behavior_update:
        return {"error": "nothing to change"}, 400
    try:
        if update:
            _huesyncbox_call("PUT", "/execution", update)
        if behavior_update:
            _huesyncbox_call("PUT", "/behavior", behavior_update)
        _BOXSTATE_CACHE["ts"] = 0
        return {"success": True, "configured": True, "state": _huesyncbox_state()}
    except Exception as exc:
        logging.error("huesyncbox execution update failed: %s", exc)
        return {"error": str(exc)}, 502

@core.route('/huesyncbox', methods=['GET', 'POST'])
@login_or_local
def huesyncbox_setup():
    if request.method == 'GET':
        try:
            with open(HUESYNCBOX_CONFIG) as fh:
                box = json.load(fh)
            return {"configured": True, "host": box.get("host"),
                    "registration_id": box.get("registration_id"),
                    "sync_key": _sync_key_present()}
        except FileNotFoundError:
            return {"configured": False, "sync_key": _sync_key_present(),
                    "discovered": _discover_syncboxes()}
    host = str((request.get_json(silent=True) or {}).get("host") or "").strip()
    if not host:
        boxes = _discover_syncboxes()
        host = boxes[0]["host"] if boxes else ""
    if not host:
        return {"error": "no Sync Box found — enter its IP"}, 400
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return {"error": "invalid host"}, 400
    try:
        info = _syncbox_register(host, 60)
    except TimeoutError as exc:
        return {"error": "Sync Box not in pairing mode (%s)" % exc}, 408
    except Exception as exc:
        return {"error": str(exc)}, 502
    return {"success": True, "registration_id": info.get("registrationId")}

@core.route('/entertainment/<group_id>/sync', methods=['PUT'])
@login_or_local
def entertainment_sync(group_id):
    """Start or stop the HDMI Sync Box for an entertainment area."""
    group = bridgeConfig["groups"].get(group_id)
    if group is None or getattr(group, "type", None) != "Entertainment":
        return {"error": "unknown entertainment group"}, 404
    active = bool((request.get_json(silent=True) or {}).get("active"))
    try:
        if active:
            # A stale box state sometimes ignores a direct true; off/on is reliable.
            _huesyncbox_call("PUT", "/execution", {"syncActive": False})
            time.sleep(0.5)
            _huesyncbox_call("PUT", "/execution", {"syncActive": True})
        else:
            _huesyncbox_call("PUT", "/execution", {"syncActive": False})
    except FileNotFoundError:
        return {"error": "huesyncbox token missing"}, 503
    except Exception as exc:
        logging.error("huesyncbox control failed: %s", exc)
        return {"error": str(exc)}, 502
    return {"success": True, "active": active}

@core.route('/lights')
@login_or_local
def get_lights():
    result = {}
    for light, object in bridgeConfig["lights"].items():
        result[light] = object.save()
    return result

@core.route('/sensors')
@login_or_local
def get_sensors():
    result = {}
    for sensor, object in bridgeConfig["sensors"].items():
        result[sensor] = object.save()
    return result

@core.route('/light-types', methods=['GET', 'POST'])
@login_or_local
def get_light_types():
    if request.method == 'GET':
        result = []
        for modelid in lightTypes.keys():
            result.append(modelid)
        return {"result": result}
    elif request.method == 'POST':
        data = request.get_json(force=True)
        lightId = list(data)[0]
        modelId = data[lightId]
        bridgeConfig["lights"][lightId].modelid = modelId
        bridgeConfig["lights"][lightId].state = deepcopy(lightTypes[modelId]["state"])
        bridgeConfig["lights"][lightId].config = deepcopy(lightTypes[modelId]["config"])
        if modelId in ["LCX002", "915005987201", "LCX004", "LCX006"]:
            bridgeConfig["lights"][lightId].protocol_cfg["points_capable"] = 5
        return "success"

@core.route('/sensor-types')
@login_or_local
def get_sensor_types():
    result = []
    for modelid in sensorTypes.keys():
        result.append(modelid)
    return result

@core.route('/tradfri', methods=['POST'])
@login_or_local
def pairTradfri():
    try:
        data = request.get_json(force=True)
        pprint(data)
        cmd = ["coap-client-gnutls", "-m", "post", "-u", "Client_identity", "-k", data["tradfriCode"], "-e", "{\"9090\":\"" + data["identity"] + "\"}", "coaps://" + data["tradfriGwIp"] + ":5684/15011/9063"]
        registration = json.loads(check_output(cmd).decode('utf-8').rstrip('\n').split("\n")[-1])
        if "9091" in registration:
            bridgeConfig["config"]["tradfri"] = {"psk": registration["9091"], "tradfriGwIp": data["tradfriGwIp"], "identity": data["identity"]}
            return {"result": "success", "psk": registration["9091"]}
        return {"result": registration}
    except Exception as e:
        return {"result": str(e)}

@core.route('/save')
@login_or_local
def save_config():
    if request.args.get('backup', type = str) == "True":
        configManager.bridgeConfig.save_config(backup=True)
        return "backup config\n"
    else:
        configManager.bridgeConfig.save_config()
        return "config saved\n"

@core.route('/reset_config')
@flask_login.login_required
def reset_config():
    configManager.bridgeConfig.reset_config()
    return "config reset\n"

@core.route('/remove_cert')
@flask_login.login_required
def remove_cert():
    configManager.bridgeConfig.remove_cert()
    logging.info("restart " + str(sys.executable) + " with args : " + str(sys.argv))
    os.closerange(3, os.sysconf("SC_OPEN_MAX"))
    os.execl(sys.executable, sys.executable, *sys.argv)
    return "Certificate removed, restart python with args"

@core.route('/restore_config')
@flask_login.login_required
def restore_config():
    configManager.bridgeConfig.restore_backup()
    return "restore config\n"

@core.route('/download_config')
@flask_login.login_required
def download_config():
    path = configManager.bridgeConfig.download_config()
    return send_file(path, as_attachment=True)

@core.route('/download_log')
@login_or_local
def download_log():
    path = configManager.bridgeConfig.download_log()
    return send_file(path, as_attachment=True)

@core.route('/download_debug')
@login_or_local
def download_debug():
    path = configManager.bridgeConfig.download_debug()
    return send_file(path, as_attachment=True)

@core.route('/restart')
@login_or_local
def restart():
    logging.info("restart " + str(sys.executable) + " with args : " + str(sys.argv))
    os.closerange(3, os.sysconf("SC_OPEN_MAX"))
    os.execl(sys.executable, sys.executable, *sys.argv)
    return "restart python with args"

def _hardware_model():
    """Device model from SMBIOS, e.g. ``HPE ProLiant MicroServer Gen10 Plus``."""
    parts = []
    for name in ("sys_vendor", "product_name"):
        try:
            with open("/sys/class/dmi/id/" + name) as fh:
                value = fh.read().strip()
            if value and value not in parts:
                parts.append(value)
        except OSError:
            pass
    return " ".join(parts)

@core.route('/info')
@login_or_local
def info():
    response = {}
    response["sysname"] = os.uname().sysname
    response["machine"] = os.uname().machine
    response["hardware"] = _hardware_model() or "unknown"
    response["os_version"] = os.uname().version
    response["os_release"] = os.uname().release
    response["diyhue"] = subprocess.run("stat -c %y HueEmulator3.py", shell=True, capture_output=True, text=True).stdout.replace("\n", "")
    response["webui"] = subprocess.run("stat -c %y flaskUI/templates/index.html", shell=True, capture_output=True, text=True).stdout.replace("\n", "")
    return response

@core.route('/login', methods=['GET', 'POST'])
def login():
    form = LoginForm()
    if request.method == 'GET':
        return render_template('login.html', form=form)
    email = form.email.data
    if email not in bridgeConfig["config"]["users"]:
        return 'User don\'t exist\n'
    if check_password_hash(bridgeConfig["config"]["users"][email]['password'],form.password.data):
        user = User()
        user.id = email
        flask_login.login_user(user)
        return redirect(url_for('core.index'))

    logging.info("Bad login for " + str(email))

    return 'Bad login\n'

@core.route('/description.xml')
def description_xml():
    HOST_HTTP_PORT = configManager.runtimeConfig.arg["HTTP_PORT"]
    mac = configManager.runtimeConfig.arg["MAC"]
    resp = make_response(render_template('description.xml', mimetype='text/xml', port=HOST_HTTP_PORT, name=bridgeConfig["config"]["name"], ipaddress=bridgeConfig["config"]["ipaddress"], serial=mac))
    resp.headers['Content-type'] = 'text/xml'
    return resp

@core.route('/logout')
@flask_login.login_required
def logout():
    flask_login.logout_user()
    return redirect(url_for('core.login'))
