import logManager
from flask import Response, Blueprint, request
import json
import queue
from time import time
import HueObjects
from flaskUI import v2restapi

logging = logManager.logger.get_logger(__name__)
stream = Blueprint('stream', __name__)

# Without events a comment line keeps the connection open and lets a dead
# client be noticed (the write fails and the generator is closed).
KEEPALIVE_INTERVAL = 15

def keepaliveInterval():
    """Seconds without an event before a keepalive comment is sent.

    config.eventstream_keepalive (1 to 60 seconds) replaces the default for
    clients that give up on a stream that stays quiet for that long.
    """
    try:
        seconds = float(v2restapi.bridgeConfig["config"]["eventstream_keepalive"])
    except (KeyError, TypeError, ValueError):
        return KEEPALIVE_INTERVAL
    return min(60.0, max(1.0, seconds))

@stream.route('/eventstream/clip/v2', strict_slashes=False)
def streamV2Events():
    # Like a real bridge: only with a valid application key.
    if "user" not in v2restapi.authorizeV2(request.headers):
        return "", 403

    def generate():
        # One queue per client (HueObjects.StreamEvent fans out), so no event
        # is lost or sent twice and the stream does not end on its own.
        events = HueObjects.subscribeEvents()
        try:
            yield ": hi\n\n"
            second, index = 0, 0
            while True:
                try:
                    message = events.get(timeout=keepaliveInterval())
                except queue.Empty:
                    yield ": keepalive\n\n"
                    continue
                now = int(time())
                if now != second:
                    second, index = now, 0
                yield f"id: {now}:{index}\ndata: {json.dumps([message], separators=(',', ':'))}\n\n"
                index += 1
        finally:  # client gone (GeneratorExit) or write error
            HueObjects.unsubscribeEvents(events)

    # The generator needs no request context. Flask adds "; charset=utf-8"
    # itself; passing it here sent it twice.
    return Response(generate(), mimetype='text/event-stream')
