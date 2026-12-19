"""Web interface login, CORS, Flask secret and the v1 config allowlist.

Run with: PYTHONPATH=BridgeEmulator:tests python -m unittest test_web_security
"""
import atexit
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

if not isinstance(sys.modules.get("configManager"), SimpleNamespace):
    sys.modules["configManager"] = SimpleNamespace(bridgeConfig=SimpleNamespace(
        yaml_config={}, mark_dirty=Mock(), save_config=Mock()))
configManager = sys.modules["configManager"]
if not hasattr(configManager.bridgeConfig, "configDir"):  # HueEmulator3 keeps its Flask secret there
    configManager.bridgeConfig.configDir = tempfile.mkdtemp(prefix="diyhue-test-")
    atexit.register(shutil.rmtree, configManager.bridgeConfig.configDir, True)

import logManager  # noqa: E402
logManager.logger.configure_logger("CRITICAL")
from werkzeug.security import generate_password_hash  # noqa: E402
from HueObjects import ApiUser  # noqa: E402
from functions.core import hideClientKeys, isLoopback  # noqa: E402
from flaskUI import restful  # noqa: E402
from flaskUI.core import views  # noqa: E402
from services import updateManager  # noqa: E402
import HueEmulator3  # noqa: E402

LAN = {"REMOTE_ADDR": "192.0.2.50"}
LOOPBACK = {"REMOTE_ADDR": "127.0.0.1"}
EMAIL = "admin@diyhue.org"


class AppTestCase(unittest.TestCase):
    def setUp(self):
        self.app_user = ApiUser.ApiUser("appkey", "Hue app#phone", "CLIENTKEY")
        self.web_user = ApiUser.ApiUser("webkey", "WebUi", None)
        self.config = {
            "apiUsers": {"appkey": self.app_user, "webkey": self.web_user},
            "lights": {}, "sensors": {}, "groups": {},
            "config": {"name": "Bridge", "users": {EMAIL: {"password": generate_password_hash("secret")}},
                       "apiversion": "1.67.0", "swversion": "1967054020", "bridgeid": "001788FFFE000001",
                       "mac": "00:17:88:00:00:01",
                       "linkbutton": {"lastlinkbuttonpushed": 1}, "mqtt": {"enabled": False},
                       "swupdate2": {"checkforupdate": False, "install": False,
                                     "autoinstall": {"on": False, "updatetime": "T14:00:00"}},
                       "timezone": "Europe/London"},
        }
        self.save_config = Mock()
        HueEmulator3.app.config["TESTING"] = True
        for p in (patch.object(HueEmulator3, "bridgeConfig", self.config),
                  patch.object(views, "bridgeConfig", self.config),
                  patch.object(restful, "bridgeConfig", self.config),
                  patch.object(configManager.bridgeConfig, "save_config", self.save_config),
                  patch.object(configManager.bridgeConfig, "mark_dirty", Mock()),
                  patch.object(configManager, "runtimeConfig",
                               SimpleNamespace(arg={"BIND_IP": "0.0.0.0", "HTTP_PORT": 80}), create=True)):
            p.start()
            self.addCleanup(p.stop)
        self.client = HueEmulator3.app.test_client()

    def login(self):
        with self.client.session_transaction(environ_base=LAN) as session:
            session["_user_id"] = EMAIL


class LoginTests(AppTestCase):
    PROTECTED = ["/get-key", "/lights", "/sensors", "/light-types", "/download_log",
                 "/download_debug", "/restart", "/info", "/save"]

    def test_web_endpoints_need_a_login_from_the_network(self):
        for path in self.PROTECTED:
            with self.subTest(path=path):
                response = self.client.get(path, environ_base=LAN)
                self.assertEqual(response.status_code, 302)
                self.assertIn("/login", response.headers["Location"])
        response = self.client.post("/tradfri", json={}, environ_base=LAN)
        self.assertEqual(response.status_code, 302)
        self.save_config.assert_not_called()

    def test_save_from_the_bridge_host_needs_no_login(self):
        response = self.client.get("/save", environ_base=LOOPBACK)
        self.assertEqual(response.status_code, 200)
        self.save_config.assert_called_once_with()
        for address in ("127.0.0.1", "127.0.0.2", "::1", "::ffff:127.0.0.1"):
            self.assertTrue(isLoopback(address), address)
        for address in ("192.0.2.20", "::ffff:192.0.2.20", "", None, "nonsense"):
            self.assertFalse(isLoopback(address), address)

    def test_bind_address_counts_as_the_bridge_host(self):
        configManager.runtimeConfig.arg["BIND_IP"] = "192.0.2.10"
        self.assertEqual(self.client.get("/save", environ_base={"REMOTE_ADDR": "192.0.2.10"}).status_code, 200)
        self.assertEqual(self.client.get("/save", environ_base=LAN).status_code, 302)

    def test_other_admin_pages_keep_their_login_even_locally(self):
        response = self.client.get("/reset_config", environ_base=LOOPBACK)
        self.assertEqual(response.status_code, 302)

    def test_logged_in_browser_gets_the_pages(self):
        self.login()
        self.assertEqual(self.client.get("/lights", environ_base=LAN).json, {})
        self.assertEqual(self.client.get("/save", environ_base=LAN).status_code, 200)

    def test_get_key_returns_the_web_interface_user(self):
        self.login()
        self.assertEqual(self.client.get("/get-key", environ_base=LAN).text, "webkey")
        del self.config["apiUsers"]["webkey"]
        key = self.client.get("/get-key", environ_base=LAN).text
        self.assertNotEqual(key, "appkey")
        self.assertEqual(self.config["apiUsers"][key].name, "WebUi")

    def test_password_is_checked_against_the_hash(self):
        def form(password):
            return SimpleNamespace(form={"email": EMAIL, "password": password})
        self.assertIsNotNone(HueEmulator3.request_loader(form("secret")))
        stored_hash = self.config["config"]["users"][EMAIL]["password"]
        self.assertIsNone(HueEmulator3.request_loader(form(stored_hash)))
        self.assertIsNone(HueEmulator3.request_loader(form("wrong")))
        self.assertIsNone(HueEmulator3.request_loader(SimpleNamespace(form={"email": EMAIL})))

    def test_credentials_in_the_request_authenticate_a_script(self):
        response = self.client.get("/save", data={"email": EMAIL, "password": "secret"}, environ_base=LAN)
        self.assertEqual(response.status_code, 200)
        response = self.client.get("/save", data={"email": EMAIL, "password": "wrong"}, environ_base=LAN)
        self.assertEqual(response.status_code, 302)

    def test_bad_login_logs_no_password_hash(self):
        with patch.object(views.logging, "info") as info:
            response = self.client.post("/login", data={"email": EMAIL, "password": "wrong"}, environ_base=LAN)
        self.assertEqual(response.text, "Bad login\n")
        logged = " ".join(str(arg) for call in info.call_args_list for arg in call.args)
        self.assertNotIn("pbkdf2", logged)
        self.assertNotIn("scrypt", logged)


class CorsTests(AppTestCase):
    def allowed_origin(self, path):
        response = self.client.get(path, headers={"Origin": "http://evil.example"}, environ_base=LAN)
        return response.headers.get("Access-Control-Allow-Origin")

    def test_cors_only_for_the_hue_apis(self):
        # flask-cors answers origins "*" with the requesting origin
        self.assertEqual(self.allowed_origin("/api/config"), "http://evil.example")
        self.assertEqual(self.allowed_origin("/clip/v2/resource"), "http://evil.example")
        for path in ("/get-key", "/login", "/lights", "/download_log"):
            with self.subTest(path=path):
                self.assertIsNone(self.allowed_origin(path))


class SecretKeyTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="diyhue-secret-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "flask_secret")

    def test_created_once_with_0600_and_reused(self):
        key = HueEmulator3.loadSecretKey(self.dir)
        self.assertRegex(key, r"^[0-9a-f]{64}$")
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(HueEmulator3.loadSecretKey(self.dir), key)
        self.assertNotEqual(HueEmulator3.app.config["SECRET_KEY"], "change_this_to_be_secure")

    def test_existing_file_is_kept(self):
        with open(self.path, "w") as fp:
            fp.write("existing-secret\n")
        self.assertEqual(HueEmulator3.loadSecretKey(self.dir), "existing-secret")

    def test_empty_file_gets_a_new_key(self):
        open(self.path, "w").close()
        key = HueEmulator3.loadSecretKey(self.dir)
        self.assertEqual(len(key), 64)
        with open(self.path) as fp:
            self.assertEqual(fp.read(), key)


class DebugDownloadTests(unittest.TestCase):
    def test_all_client_keys_are_hidden(self):
        debug = {"entertainment": {"client_key": "PSK", "identity": "tv"},
                 "other": [{"client_key": "K2"}], "name": "Bridge"}
        hideClientKeys(debug)
        self.assertEqual(debug, {"entertainment": {"client_key": "privately", "identity": "tv"},
                                 "other": [{"client_key": "privately"}], "name": "Bridge"})


class GithubInstallTests(unittest.TestCase):
    def test_install_script_reaches_the_bridge_locally(self):
        config = {"config": {"ipaddress": "192.0.2.10", "swupdate2": {"state": "allreadytoinstall"}}}
        for bind_ip, expected in (("0.0.0.0", "http://127.0.0.1:8080"), ("192.0.2.10", "http://192.0.2.10:8080")):
            with self.subTest(bind_ip=bind_ip), \
                    patch.object(updateManager, "bridgeConfig", config), \
                    patch.object(configManager, "runtimeConfig",
                                 SimpleNamespace(arg={"BIND_IP": bind_ip, "HTTP_PORT": 8080}), create=True), \
                    patch.object(updateManager.subprocess, "Popen") as popen:
                config["config"]["swupdate2"]["state"] = "allreadytoinstall"
                updateManager.githubInstall()
                self.assertEqual(popen.call_args.args[0], "sh githubInstall.sh " + expected + " allreadytoinstall")


class ConfigAllowlistTests(AppTestCase):
    def put(self, key, body, environ=LAN):
        # raw JSON keeps the key order (the test client's json= sorts the keys)
        return self.client.put("/api/" + key + "/config", data=json.dumps(body), environ_base=environ).json

    def test_app_changes_only_what_a_real_bridge_allows(self):
        result = self.put("appkey", {"name": "Living room", "mqtt": {"enabled": True}, "loglevel": "DEBUG",
                                     "users": {"x@example.com": {"password": "x"}}})
        self.assertEqual(result, [
            {"success": {"/config/name": "Living room"}},
            {"error": {"type": 8, "address": "/config/mqtt", "description": "parameter, mqtt, is not modifiable"}},
            {"error": {"type": 8, "address": "/config/loglevel", "description": "parameter, loglevel, is not modifiable"}},
            {"error": {"type": 8, "address": "/config/users", "description": "parameter, users, is not modifiable"}},
        ])
        self.assertEqual(self.config["config"]["name"], "Living room")
        self.assertFalse(self.config["config"]["mqtt"]["enabled"])
        self.assertNotIn("loglevel", self.config["config"])
        self.assertEqual(list(self.config["config"]["users"]), [EMAIL])

    def test_app_cannot_trigger_an_install(self):
        with patch.object(restful, "githubInstall") as install, patch.object(restful, "versionCheck"), \
                patch.object(restful, "githubCheck"):
            result = self.put("appkey", {"swupdate2": {"autoinstall": {"on": True}, "install": True}})
        install.assert_not_called()
        self.assertFalse(self.config["config"]["swupdate2"]["install"])
        self.assertTrue(self.config["config"]["swupdate2"]["autoinstall"]["on"])
        self.assertIn({"error": {"type": 8, "address": "/config/swupdate2/install",
                                 "description": "parameter, install, is not modifiable"}}, result)

    def test_linkbutton_false_does_not_press_it(self):
        for key in ("appkey", "webkey"):
            with self.subTest(user=key):
                result = self.put(key, {"linkbutton": False})
                self.assertEqual(result, [{"success": {"/config/linkbutton": False}}])
                self.assertEqual(self.config["config"]["linkbutton"], {"lastlinkbuttonpushed": 1})
        self.put("appkey", {"linkbutton": True})
        self.assertGreater(self.config["config"]["linkbutton"]["lastlinkbuttonpushed"], 1)

    def test_app_cannot_set_the_link_button_timestamp(self):
        result = self.put("appkey", {"linkbutton": {"lastlinkbuttonpushed": 4102444800}})
        self.assertEqual(result[0]["error"]["type"], 7)
        self.assertEqual(self.config["config"]["linkbutton"], {"lastlinkbuttonpushed": 1})

    def test_web_interface_and_bridge_host_keep_full_access(self):
        self.assertEqual(self.put("webkey", {"mqtt": {"enabled": True}}),
                         [{"success": {"/config/mqtt": {"enabled": True}}}])
        self.assertTrue(self.config["config"]["mqtt"]["enabled"])
        self.put("unknown", {"Remote API enabled": True}, environ=LOOPBACK)
        self.assertTrue(self.config["config"]["Remote API enabled"])

    def test_unknown_user_from_the_network_is_refused(self):
        result = self.put("unknown", {"name": "x"})
        self.assertEqual(result[0]["error"]["type"], 1)
        self.assertEqual(self.config["config"]["name"], "Bridge")


if __name__ == "__main__":
    unittest.main()
