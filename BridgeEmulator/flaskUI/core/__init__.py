import flask_login
from flask import request
import configManager
from functions.core import isLoopback

class User(flask_login.UserMixin):
    pass

def isLocalRequest():
    """True for a request from the bridge host itself, which needs no web login
    (systemd ExecStop and githubInstall.sh call /save and /restart with curl).

    That is a request from a loopback address or, when the server listens on
    one address only (--bind-ip), from that address: the host can reach such a
    server only there.
    """
    address = request.remote_addr
    if isLoopback(address):
        return True
    runtime_config = getattr(configManager, "runtimeConfig", None)
    bindIp = getattr(runtime_config, "arg", {}).get("BIND_IP", "")
    return bool(bindIp) and bindIp not in ("0.0.0.0", "::") and address == bindIp
