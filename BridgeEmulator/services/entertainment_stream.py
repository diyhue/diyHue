"""Building blocks for the entertainment frame loop in ``services.entertainment``.

* ``FrameReader`` splits the plain-text byte stream of ``openssl s_server`` into
  single HueStream messages. Frame boundaries come from the ``HueStream`` magic
  and from the length of each message, not from a channel count fixed at stream
  start. A wrong or truncated frame is dropped and the stream goes on.
* ``parse_v2`` / ``parse_v1`` read the channels of a message without decoding
  any text.
* ``WledStripSender`` sends ONE UDP packet per frame with all LEDs of a WLED
  device (DRGB, DNRGB chunks above 490 LEDs) over one connected socket.
  Unchanged frames are not sent again, but at least every 0.5 s so that WLED
  does not leave its realtime mode.
* ``build_wled_layout`` maps the WLED lights of an area to their LED ranges.
* ``StreamStats`` collects frame rate, gaps, processing time and packet counts
  and returns one summary line per interval instead of an FPS line per second.
"""
import socket
import time

HUE_MAGIC = b"HueStream"
V1_HEADER = 16
V1_CHANNEL = 9
V2_HEADER = 52
V2_CHANNEL = 7
MAX_FRAME = V2_HEADER + 255 * V2_CHANNEL

COLORSPACE_RGB = 0
COLORSPACE_XYB = 1


def frame_length_ok(frame):
    """True if ``frame`` can be exactly one complete HueStream message."""
    n = len(frame)
    if n < V1_HEADER or not frame.startswith(HUE_MAGIC):
        return False
    api = frame[9]
    if api == 2:
        return n >= V2_HEADER and (n - V2_HEADER) % V2_CHANNEL == 0
    if api == 1:
        return (n - V1_HEADER) % V1_CHANNEL == 0
    return False


class FrameReader:
    """Split a byte stream into HueStream messages.

    ``openssl s_server`` writes every decrypted DTLS record with a single
    ``write()`` to its stdout pipe (atomic at ~100 bytes), so one ``os.read``
    normally returns whole messages. A message is complete when the next magic
    follows or when it has a valid length at the end of the buffer, so the
    reader never waits for the next frame to release the current one.
    """

    def __init__(self, max_buffer=8192):
        self.buf = bytearray()
        self.max_buffer = max_buffer
        self.dropped_bytes = 0
        self.bad_frames = 0
        self.junk = []                         # latest dropped non-HueStream bytes (diagnostics)

    def _drop(self, chunk):
        self.dropped_bytes += len(chunk)
        if chunk:
            self.junk.append(bytes(chunk[:200]))
            del self.junk[:-5]

    def take_junk(self):
        """Return and clear the collected dropped chunks."""
        out, self.junk = self.junk, []
        return out

    def feed(self, data):
        if data:
            self.buf += data
        frames = []
        buf = self.buf
        start = buf.find(HUE_MAGIC)
        if start < 0:
            keep = len(HUE_MAGIC) - 1          # the magic can be split over two reads
            if len(buf) > keep:
                self._drop(buf[:-keep])
                del buf[:-keep]
            return frames
        if start > 0:
            self._drop(buf[:start])
            del buf[:start]
        while buf:
            nxt = buf.find(HUE_MAGIC, len(HUE_MAGIC))
            if nxt >= 0:
                chunk = bytes(buf[:nxt])
                del buf[:nxt]
                if frame_length_ok(chunk):
                    frames.append(chunk)
                else:
                    self.bad_frames += 1
                continue
            if frame_length_ok(buf):
                frames.append(bytes(buf))
                buf.clear()
            elif len(buf) > min(self.max_buffer, MAX_FRAME):
                self.bad_frames += 1
                self._drop(buf)
                buf.clear()
            break
        return frames


def parse_v2(frame):
    """Return (colorspace, sequence, area_id, [(channel_id, a, b, c), ...]) with 16 bit values."""
    colorspace = frame[14]
    seq = frame[11]
    area = frame[16:52]
    channels = []
    for i in range(V2_HEADER, len(frame) - V2_CHANNEL + 1, V2_CHANNEL):
        channels.append((frame[i],
                         (frame[i + 1] << 8) | frame[i + 2],
                         (frame[i + 3] << 8) | frame[i + 4],
                         (frame[i + 5] << 8) | frame[i + 6]))
    return colorspace, seq, area, channels


def parse_v1(frame):
    """Return (colorspace, [(device_type, device_id, a, b, c), ...]) with 16 bit values."""
    colorspace = frame[14]
    entries = []
    for i in range(V1_HEADER, len(frame) - V1_CHANNEL + 1, V1_CHANNEL):
        entries.append((frame[i], (frame[i + 1] << 8) | frame[i + 2],
                        (frame[i + 3] << 8) | frame[i + 4],
                        (frame[i + 5] << 8) | frame[i + 6],
                        (frame[i + 7] << 8) | frame[i + 8]))
    return colorspace, entries


class WledStripSender:
    """One UDP packet per frame for all LEDs of a WLED device.

    ``pixels`` is a ``bytearray`` with 3 bytes (R, G, B) per LED that the caller
    fills zone by zone. ``send`` transmits it as DRGB (protocol 2), or as DNRGB
    chunks (protocol 4) for more than 490 LEDs.
    """

    KEEPALIVE = 0.5        # s; WLED leaves realtime mode after the timeout in the packet
    DRGB_MAX = 490
    DNRGB_CHUNK = 489

    def __init__(self, ip, led_count, port=21324, timeout_s=2):
        self.ip = ip
        self.port = int(port)
        self.led_count = int(led_count)
        self.timeout_s = max(1, min(255, int(timeout_s)))
        self.pixels = bytearray(self.led_count * 3)
        self._last = None
        self._last_ts = 0.0
        self.sent = 0
        self.skipped = 0
        self.errors = 0
        self._sock = None

    def _socket(self):
        if self._sock is None:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setblocking(False)
            s.connect((self.ip, self.port))
            self._sock = s
        return self._sock

    def packets(self, pixels=None):
        px = bytes(self.pixels if pixels is None else pixels)
        if self.led_count <= self.DRGB_MAX:
            return [bytes([2, self.timeout_s]) + px]
        out = []
        for start in range(0, self.led_count, self.DNRGB_CHUNK):
            chunk = px[start * 3:(start + self.DNRGB_CHUNK) * 3]
            out.append(bytes([4, self.timeout_s, start >> 8, start & 0xFF]) + chunk)
        return out

    def send(self, now=None, force=False):
        """Send ``self.pixels``; True if a packet went out."""
        now = time.monotonic() if now is None else now
        snapshot = bytes(self.pixels)
        if not force and snapshot == self._last and now - self._last_ts < self.KEEPALIVE:
            self.skipped += 1
            return False
        try:
            sock = self._socket()
            for pkt in self.packets(snapshot):
                sock.send(pkt)
        except OSError:
            # Unreachable or buffer full: drop this frame, the next one retries.
            self.errors += 1
            self.close()
            return False
        self._last = snapshot
        self._last_ts = now
        self.sent += 1
        return True

    def fill(self, start, count, rgb):
        """Set LEDs ``start`` .. ``start+count-1`` to ``rgb`` (three ints 0..255)."""
        start = max(0, int(start))
        end = min(self.led_count, start + int(count))
        if end <= start:
            return
        self.pixels[start * 3:end * 3] = bytes(rgb) * (end - start)

    def close(self):
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None


def build_wled_layout(lights):
    """Map WLED lights to their LED ranges.

    ``lights``: iterable of light objects (``protocol``, ``protocol_cfg``, ``id_v1``).
    Returns ``(senders, zones)`` with ``senders`` = {ip: WledStripSender} and
    ``zones`` = {light.id_v1: (sender, start, count)}.
    """
    by_ip = {}
    for light in lights:
        if light is None or getattr(light, "protocol", None) != "wled":
            continue
        cfg = light.protocol_cfg
        ip = str(cfg["ip"]).split(":")[0]
        start = int(cfg.get("segment_start", 0))
        count = int(cfg.get("ledCount", 0))
        port = int(cfg.get("udp_port", 21324))
        entry = by_ip.setdefault(ip, {"port": port, "end": 0, "lights": []})
        entry["end"] = max(entry["end"], start + count)
        entry["lights"].append((light.id_v1, start, count))
    senders, zones = {}, {}
    for ip, entry in by_ip.items():
        sender = WledStripSender(ip, entry["end"], port=entry["port"])
        senders[ip] = sender
        for id_v1, start, count in entry["lights"]:
            zones[id_v1] = (sender, start, count)
    return senders, zones


class StreamStats:
    """Stream metrics; ``maybe_report`` returns a summary at most every ``interval`` seconds."""

    def __init__(self, interval=60.0):
        self.interval = interval
        self.reset(time.monotonic())

    def reset(self, now):
        self.t0 = now
        self.frames = 0
        self.bad = 0
        self.max_gap = 0.0
        self.proc_sum = 0.0
        self.proc_max = 0.0
        self.reads = 0
        self.sent = 0
        self.skipped = 0
        self._last_frame = None

    def frame(self, t_read, t_done, count=1):
        """Record one read that carried ``count`` frames and was handled by ``t_done``."""
        if self._last_frame is not None:
            gap = t_read - self._last_frame
            if gap > self.max_gap:
                self.max_gap = gap
        self._last_frame = t_read
        dt = t_done - t_read
        self.frames += count
        self.reads += 1
        self.proc_sum += dt
        if dt > self.proc_max:
            self.proc_max = dt

    def snapshot(self, now=None):
        now = time.monotonic() if now is None else now
        span = max(1e-6, now - self.t0)
        return {
            "seconds": round(span, 1),
            "fps": round(self.frames / span, 1),
            "frames": self.frames,
            "bad_frames": self.bad,
            "max_gap_ms": round(self.max_gap * 1000, 1),
            "proc_avg_ms": round(self.proc_sum / self.reads * 1000, 3) if self.reads else 0.0,
            "proc_max_ms": round(self.proc_max * 1000, 2),
            "udp_sent": self.sent,
            "udp_skipped": self.skipped,
        }

    def maybe_report(self, now):
        if now - self.t0 < self.interval:
            return None
        s = self.snapshot(now)
        self.reset(now)
        return ("Entertainment stream, last %(seconds)ss: %(fps)s fps, %(frames)s frames, "
                "%(bad_frames)s dropped (bad frames or unknown channels), largest gap %(max_gap_ms)s ms, processing "
                "%(proc_avg_ms)s/%(proc_max_ms)s ms (avg/max), WLED packets %(udp_sent)s sent / "
                "%(udp_skipped)s unchanged") % s
