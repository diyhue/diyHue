from datetime import datetime, timezone

class ApiUser():
    def __init__(self, username, name, client_key, create_date=None, last_use_date=None):
        # Defaults are evaluated per call: a default in the signature would be
        # the time the module was imported, shared by every new user.
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        self.username = username
        self.name = name
        self.client_key = client_key
        self.create_date = create_date if create_date is not None else now
        self.last_use_date = last_use_date if last_use_date is not None else now

    def getV1Api(self):
        return {"name": self.name, "create date": self.create_date, "last use date": self.last_use_date}

    def save(self):
        return {"name": self.name, "client_key": self.client_key, "create_date": self.create_date, "last_use_date": self.last_use_date}

    def matches_key(self, key):
        """Return True if the given key identifies this user.

        A Hue application authenticates with its API username, but devices
        that pair through the v2 flow (for example the HDMI Sync Box) send
        the client key instead. Both must be accepted.
        """
        if key == self.username:
            return True
        return bool(self.client_key) and key == self.client_key
