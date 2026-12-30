"""SkyHarbor's GPS reader: where the station is, the satellites overhead, and the time for chrony.

Optional (set up with --setup-gps). It runs as its own service, skyharbor-gps, and uses only Python's
standard library. The GPS is opened for reading only: nothing is ever sent to it.

  - Reads a USB GPS receiver's NMEA sentences, and finds it again after it has been unplugged or the
    watchdog has switched USB power.
  - Gives chrony, the Pi's time program, the GPS's time through a socket (SOCK). chrony decides what to
    trust: a USB GPS is good to some hundredths of a second, so good internet time wins when there is any.
  - Writes what it knows to /run/skyharbor-gps, where SkyHarbor's page reads it.

A receiver's sentences arrive a little after the second they describe. While chrony has good internet
time, that delay is measured and remembered, and then taken out.

To see what a receiver says:  python3 gps.py --watch /dev/ttyACM0
"""
import calendar
import csv
import glob
import json
import math
import os
import re
import select
import socket
import statistics
import struct
import subprocess
import sys
import termios
import threading
import time

RUN_DIR = os.environ.get("RUNTIME_DIRECTORY", "/run/skyharbor-gps").split(":")[0]
STATE_DIR = os.environ.get("STATE_DIRECTORY", "/var/lib/skyharbor-gps").split(":")[0]
CONF = "/etc/skyharbor/gps.conf"
SOCK = "/run/chrony/skyharbor.sock"
BY_ID = "/dev/serial/by-id/*"
BAUDS = [9600, 4800, 38400, 115200]
GPS_NAME = re.compile(r"u-?blox|gnss|gps|glonass", re.I)

LATE_DEFAULT = 0.1           # seconds the sentences are taken to be late until it has been measured
LATE_MAX = 0.95
LATE_SAMPLES = 120           # how many comparisons with internet time make a measurement
FIRST_YEAR = 2026            # some old receivers send a date about 20 years back
SHOTS_KEEP = 3 * 3600        # the sky's last 3 hours, one sample a minute
DIRS, HIGHS = 24, 9          # blocked sky: 15 degrees of direction by 10 degrees of height
SEEN_ENOUGH, WEAK_DB = 10, 20


# ---------------------------------------------------------------- the receiver's sentences
def checksum_ok(line):
    m = re.fullmatch(r"\$([^*$]+)\*([0-9A-Fa-f]{2})", line)
    if not m:
        return False
    x = 0
    for c in m.group(1).encode("ascii", "replace"):
        x ^= c
    return x == int(m.group(2), 16)


def _num(v, kind=float):
    try:
        n = kind(v)
        return n if math.isfinite(n) else None
    except (ValueError, OverflowError):
        return None


def _degrees(v, half):
    n = _num(v)
    if n is None or n < 0 or half not in ("N", "S", "E", "W") or not half:
        return None
    whole = math.floor(n / 100)
    d = whole + (n - whole * 100) / 60
    if d > (90 if half in "NS" else 180):
        return None
    return -d if half in "SW" else d


def system_of(talker, prn, sid=""):
    """G GPS, R GLONASS, E Galileo, C BeiDou, J QZSS, S SBAS."""
    by_id = {"2": "R", "3": "E", "4": "C", "5": "J"}.get(sid)
    if by_id:
        return by_id
    if sid != "1":
        by_talker = {"GL": "R", "GA": "E", "GB": "C", "BD": "C", "GQ": "J"}.get(talker)
        if by_talker:
            return by_talker
        if 65 <= prn <= 96:
            return "R"
        if 301 <= prn <= 336:
            return "E"
    return "S" if 33 <= prn <= 64 else "G"


class Nmea:
    """What the receiver has said lately. line() returns the GPS time (Unix seconds) if the line gave a good one."""

    def __init__(self):
        self.lat = self.lon = self.alt = self.hdop = self.utc = None
        self.fix, self.mode, self.in_use, self.spd, self.crs, self.good = False, 0, 0, 0.0, 0.0, 0
        self.used, self._gsa_at, self._sky, self._part = set(), -9.0, {}, {}
        self.rmc_at = -99.0

    def line(self, text, now=None):
        now = time.monotonic() if now is None else now
        if not checksum_ok(text):
            return None
        f = text[1:].split("*")[0].split(",")
        if len(f[0]) != 5:
            return None
        talker, kind = f[0][:2], f[0][2:]
        if kind == "RMC" and len(f) > 9:
            return self._rmc(f, now)
        if kind == "GGA" and len(f) > 9:
            self.in_use = (_num(f[7], int) or 0) if f[6] not in ("", "0") else 0
            self.hdop = _num(f[8])
            if f[6] not in ("", "0"):
                self.alt = _num(f[9])
        elif kind == "GSA" and len(f) > 17:
            self.mode = _num(f[2], int) or 0
            if now - self._gsa_at > 0.5:           # the first one of a new second
                self.used = set()
            self._gsa_at = now
            sid = f[18] if len(f) > 18 else ""
            for v in f[3:15]:
                prn = _num(v, int)
                if prn:
                    self.used.add((system_of(talker, prn, sid), prn))
        elif kind == "GSV" and len(f) > 3:
            self._gsv(talker, f, now)
        return None

    def _rmc(self, f, now):
        self.rmc_at = now
        lat, lon = _degrees(f[3], f[4]), _degrees(f[5], f[6])
        # The mode, in newer receivers: N is no fix, E is a guess from the last speed, S is a simulator
        self.fix = f[2] == "A" and lat is not None and lon is not None and not (len(f) > 12 and f[12] in ("N", "E", "S"))
        when = None
        if re.fullmatch(r"\d{6}(\.\d*)?", f[1]) and re.fullmatch(r"\d{6}", f[9]):
            day, month, year = int(f[9][:2]), int(f[9][2:4]), 2000 + int(f[9][4:])
            h, m, sec = int(f[1][:2]), int(f[1][2:4]), int(f[1][4:6])
            if 1 <= month <= 12 and 1 <= day <= calendar.monthrange(year, month)[1] and h < 24 and m < 60 and sec < 60:
                when = calendar.timegm((year, month, day, h, m, sec)) + float("0" + f[1][6:] if f[1][6:] not in ("", ".") else 0)
        self.utc = when
        if not self.fix:
            self.good = 0
            return None
        self.lat, self.lon, self.good = lat, lon, self.good + 1
        self.spd, self.crs = _num(f[7]) or 0.0, _num(f[8]) or 0.0
        # The first few seconds after a fix can still carry the receiver's own guess at the time.
        return when if when and self.good > 10 and time.gmtime(when).tm_year >= FIRST_YEAR else None

    def _gsv(self, talker, f, now):
        total, n = _num(f[1], int) or 0, _num(f[2], int) or 0
        band = f[-1] if (len(f) - 4) % 4 == 1 else ""        # newer receivers end with the signal's number
        key = talker + band
        if n == 1 or key not in self._part:
            self._part[key] = []
        got = self._part[key]
        for i in range(4, len(f) - 3, 4):
            prn = _num(f[i], int)
            if prn and len(got) < 64:
                el, az, db = (_num(v, int) for v in f[i + 1:i + 4])
                got.append({"s": system_of(talker, prn), "n": prn, "el": -1 if el is None else el,
                            "az": -1 if az is None else az % 360, "db": db or 0})
        if n >= total:
            self._sky[key] = (now, self._part.pop(key))

    def sats(self, now=None):
        """Each satellite once, with its best signal if it's heard on two bands."""
        now, best = time.monotonic() if now is None else now, {}
        for at, group in self._sky.values():
            for x in group if now - at < 10 else ():
                k = (x["s"], x["n"])
                if k not in best or x["db"] > best[k]["db"]:
                    best[k] = dict(x, use=k in self.used and self.fix)
        return [best[k] for k in sorted(best)]


# ---------------------------------------------------------------- the sky over time
class Sky:
    """The last 3 hours of satellites, and the parts of the sky where they're hardly heard."""

    def __init__(self, path):
        self.path, self.shots = path, []
        self.place, self.mins, self.unsaved = None, 0, 0
        self.seen, self.weak = [0] * (DIRS * HIGHS), [0] * (DIRS * HIGHS)
        try:
            with open(path) as f:
                d = json.load(f)
            if len(d["seen"]) == len(d["weak"]) == DIRS * HIGHS:
                self.place, self.mins = (float(d["lat"]), float(d["lon"])), int(d["mins"])
                self.seen, self.weak = [int(x) for x in d["seen"]], [int(x) for x in d["weak"]]
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def add(self, sats, mode, lat, lon, now):
        self.shots = [x for x in self.shots if 0 <= now - x["t"] / 1000 <= SHOTS_KEEP]
        self.shots.append({"t": int(now * 1000), "m": mode,
                           "s": [[x["s"] + str(x["n"]), x["el"], x["az"], x["db"], int(x["use"])] for x in sats]})
        if not mode or lat is None:
            return
        if self.place is None or metres(self.place, (lat, lon)) > 100:      # moved: start over
            self.place, self.mins = (lat, lon), 0
            self.seen, self.weak = [0] * (DIRS * HIGHS), [0] * (DIRS * HIGHS)
        self.mins += 1
        heard = {x["s"] for x in sats if x["db"] > 0}         # only systems this receiver listens to
        for x in sats:
            if x["el"] < 5 or x["az"] < 0 or x["s"] in "SJ" or x["s"] not in heard:
                continue
            c = x["az"] // 15 + min(HIGHS - 1, x["el"] // 10) * DIRS
            self.seen[c] += 1
            self.weak[c] += x["db"] < WEAK_DB
        self.unsaved += 1
        if self.unsaved >= 10:
            self.save()

    def save(self):
        if self.place:
            self.unsaved = 0
            write_json(self.path, {"lat": self.place[0], "lon": self.place[1], "mins": self.mins, "seen": self.seen, "weak": self.weak})

    def report(self, now):
        known = [i for i, n in enumerate(self.seen) if n >= SEEN_ENOUGH]
        return {"now": int(now * 1000), "mins": self.mins, "known": len(known), "shots": self.shots,
                "blocked": [[i % DIRS * 15, i // DIRS * 10] for i in known if self.weak[i] >= 0.6 * self.seen[i]]}


def metres(a, b):
    x = math.radians(b[1] - a[1]) * math.cos(math.radians((a[0] + b[0]) / 2))
    return 6371000 * math.hypot(x, math.radians(b[0] - a[0]))


def write_json(path, data):
    try:
        with open(path + ".new", "w") as f:
            json.dump(data, f)
        os.chmod(path + ".new", 0o644)
        os.replace(path + ".new", path)
    except OSError as e:
        print("couldn't write %s: %s" % (path, e), flush=True)


# ---------------------------------------------------------------- chrony
def sock_sample(at, offset):
    """chrony's struct sock_sample: when, how far the clock is behind, no PPS pulse, no leap second, and its magic number."""
    sec = math.floor(at)
    return struct.pack("@lldiiii", sec, int((at - sec) * 1e6), offset, 0, 0, 0, 0x534F434B)


def chronyc(*command):
    try:
        r = subprocess.run(["chronyc", "-n", "-c", *command], capture_output=True, text=True, timeout=8)
        return list(csv.reader(r.stdout.splitlines())) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def read_tracking(rows):
    """What the Pi's clock goes by, from chronyc tracking."""
    if not rows or len(rows[0]) < 14:
        return {"running": False}
    r = rows[0]
    synced = r[13] != "Not synchronised" and r[0] not in ("00000000", "")
    source = "none" if not synced else "gps" if r[1] == "GPS" else "local" if r[0] == "7F7F0101" else "net"
    stratum, off, delay, disp = _num(r[2], int), _num(r[4]), _num(r[10]), _num(r[11])
    return {"running": True, "source": source, "server": r[1] if source == "net" else "", "stratum": stratum if synced else None,
            "off": off, "err": None if delay is None or disp is None or not synced else delay / 2 + disp}


def read_clients(rows):
    """Devices that have asked this Pi for the time in the last day."""
    out = []
    for r in rows or []:
        n, last = (_num(r[1], int), _num(r[5], int)) if len(r) > 5 else (None, None)
        if n and last is not None and last < 86400 and r[0] not in ("127.0.0.1", "::1"):
            out.append({"ip": r[0], "asked": n, "last": last})
    return sorted(out, key=lambda c: c["last"])[:50]


class Lateness:
    """How long after its second the receiver's first sentence arrives, measured against internet time."""

    def __init__(self, path):
        self.path, self.port, self.late, self.jitter, self.new = path, None, None, None, []

    def use(self, port):
        self.port, self.new, self.late, self.jitter = port, [], None, None
        try:
            with open(self.path) as f:
                d = json.load(f)
            if d["port"] == port and 0 <= d["late"] <= LATE_MAX:
                self.late, self.jitter = float(d["late"]), float(d["jitter"])
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def compare(self, late):
        if not -0.05 <= late <= LATE_MAX:          # a clock that far off can't be what's being measured
            self.new = []
            return
        self.new.append(late)
        if len(self.new) >= LATE_SAMPLES:
            self.late = max(0.0, statistics.median(self.new))
            self.jitter = statistics.median(abs(x - self.late) for x in self.new) * 1.4826
            self.new = []
            write_json(self.path, {"port": self.port, "late": round(self.late, 4), "jitter": round(self.jitter, 4)})


# ---------------------------------------------------------------- finding and reading the receiver
def conf_port():
    try:
        with open(CONF) as f:
            for x in f:
                k, _, v = x.strip().partition("=")
                if k == "PORT":
                    return v.strip()
    except OSError:
        pass
    return "auto"


def find_ports(by_id=None):
    """(ports that say they're a GPS, other serial ports). Others are never opened unless you pick one:
    opening a port can reset a mesh radio or key a transmitter."""
    ports = sorted(p for p in glob.glob(by_id or BY_ID) if "Espressif" not in p)
    return [p for p in ports if GPS_NAME.search(os.path.basename(p))], [p for p in ports if not GPS_NAME.search(os.path.basename(p))]


def short_name(port):
    name = re.sub(r"^usb-|-if\d+.*$", "", os.path.basename(port))
    return re.sub(r"[_\s]+", " ", name).strip()[:60]


def open_port(port, baud):
    fd = os.open(port, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        speed = getattr(termios, "B%d" % baud)
        a = termios.tcgetattr(fd)
        a[0], a[1], a[3], a[4], a[5] = 0, 0, 0, speed, speed
        a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
        termios.tcsetattr(fd, termios.TCSANOW, a)
        termios.tcflush(fd, termios.TCIFLUSH)
    except BaseException:
        os.close(fd)
        raise
    return fd


class Reader:
    def __init__(self, sky_file=None, late_file=None, sock=SOCK, want=None):
        self.want = want                      # a fixed port, for tests and --watch
        self.stop = threading.Event()
        self.nmea, self.sky = Nmea(), Sky(sky_file or os.path.join(STATE_DIR, "sky.json"))
        self.late, self.sock = Lateness(late_file or os.path.join(STATE_DIR, "late.json")), sock
        self.state, self.detail, self.port, self.baud = "starting", "", "", 0
        self.track, self.clients, self.sample_at, self.last_shot = {"running": False}, [], None, -99.0

    def set(self, state, detail=""):
        if (state, detail) != (self.state, self.detail):
            print("GPS: %s%s" % (state, ", " + detail if detail else ""), flush=True)
        if state != "ok":
            self.nmea = Nmea()
        self.state, self.detail = state, detail

    def choose(self):
        want = self.want or conf_port()
        if want != "auto":
            return want if os.path.exists(want) else None
        found, _ = find_ports()
        return found[0] if found else None

    def give_time(self, gps, arrived):
        """arrived: this Pi's clock when the first sentence for that second came in."""
        t = self.track
        # t["off"] is what to add to the Pi's clock to get the time chrony knows (+ means the clock is behind)
        if t.get("source") == "net" and t.get("err") is not None and t["err"] < 0.1:
            self.late.compare(arrived + (t.get("off") or 0) - gps)
        late = LATE_DEFAULT if self.late.late is None else self.late.late
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
                s.setblocking(False)
                s.connect(self.sock)
                s.send(sock_sample(arrived, gps + late - arrived))
            self.sample_at = time.monotonic()
        except OSError:                        # chrony isn't running, or is just restarting
            pass

    def read(self, fd, baud, probing):
        """Reads until the receiver goes away or falls silent. False if nothing here was a GPS sentence."""
        buf, any_yet, opened = b"", False, time.monotonic()
        last, heard, burst, spent = -9.0, opened, 0.0, True
        while True:
            ready = select.select([fd], [], [], 0.5)[0]
            now, wall = time.monotonic(), time.time()
            if ready:
                data = os.read(fd, 4096)
                if not data:
                    raise OSError("gone")
                if now - last > 0.15:                       # a pause: these are a new second's first bytes
                    burst, spent = wall, False
                last = now
                buf = (buf + data)[-8192:]
                *lines, buf = buf.split(b"\n")
                for raw in lines:
                    text = raw.decode("ascii", "replace").strip()
                    if not checksum_ok(text):
                        continue
                    if not any_yet:
                        any_yet, self.baud = True, baud
                    heard = now
                    self.set("ok")
                    gps = self.nmea.line(text, now)
                    if gps is not None and not spent:       # one sample from each burst
                        spent = True
                        self.give_time(gps, burst)
            if not any_yet and now - opened > probing:
                return False
            if any_yet and now - heard > 8:
                self.set("quiet", "nothing from the receiver")
                return True
            if self.stop.is_set() or self.choose() != self.port:
                return True
            self.tick(now, wall)

    def tick(self, now, wall):
        if now - getattr(self, "_wrote", -9.0) < 1:
            return
        self._wrote = now
        if self.state == "ok" and now - self.nmea.rmc_at > 5:
            self.nmea.fix, self.nmea.good = False, 0
        sats = self.nmea.sats(now)
        if sats and now - self.last_shot >= 60:
            self.last_shot = now
            self.sky.add(sats, (self.nmea.mode if self.nmea.mode > 1 else 2) if self.nmea.fix else 0, self.nmea.lat, self.nmea.lon, wall)
            write_json(os.path.join(RUN_DIR, "sky.json"), self.sky.report(wall))
        write_json(os.path.join(RUN_DIR, "gps.json"), self.report(now, wall, sats))

    def report(self, now, wall, sats):
        n, ok = self.nmea, self.state == "ok"
        fix = ok and n.fix
        return {"at": wall, "state": self.state, "detail": self.detail, "port": self.port, "name": short_name(self.port) if self.port else "",
                "baud": self.baud, "fix": fix, "mode": (n.mode if n.mode > 1 else 2) if fix else 0, "inUse": n.in_use if fix else 0,
                "lat": n.lat, "lon": n.lon, "alt": n.alt, "hdop": n.hdop, "spd": round(n.spd, 1) if fix and n.spd >= 2 else 0, "crs": n.crs,
                "utc": n.utc, "sats": sats if ok else [], "clock": self.track, "clients": self.clients, "pps": False,
                "late": self.late.late, "jitter": self.late.jitter, "learning": len(self.late.new),
                "feeding": self.sample_at is not None and now - self.sample_at < 10}

    def chrony_loop(self):
        n = 0
        while not self.stop.is_set():
            self.track = read_tracking(chronyc("tracking"))
            if n % 3 == 0:
                self.clients = read_clients(chronyc("clients"))
            n += 1
            self.stop.wait(10)

    def wait(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.tick(time.monotonic(), time.time())
            time.sleep(0.25)

    def run(self):
        threading.Thread(target=self.chrony_loop, daemon=True).start()
        tried, all_tried = 0, False
        while not self.stop.is_set():
            port = self.choose()
            if not port:
                self.set("lost", "no GPS found on USB" if (self.want or conf_port()) == "auto" else "the GPS isn't plugged in")
                tried, all_tried = 0, False
                self.wait(3)
                continue
            if port != self.port:
                self.port, tried, all_tried = port, 0, False
                self.late.use(port)
            baud = BAUDS[tried % len(BAUDS)] if not self.baud or tried else self.baud
            try:
                fd = open_port(port, baud)
                try:
                    if self.read(fd, baud, 3):
                        tried = 0
                    else:
                        tried += 1
                        self.baud = 0
                        all_tried = all_tried or tried >= len(BAUDS)
                        if all_tried:
                            self.set("quiet", "no GPS data from this device")
                finally:
                    os.close(fd)
            except (OSError, termios.error) as e:
                if os.path.exists(port):
                    self.set("error", getattr(e, "strerror", None) or "couldn't read the port")
                self.wait(2)


def main():
    if "--watch" in sys.argv:
        port = sys.argv[sys.argv.index("--watch") + 1]
        r = Reader("/nonexistent", "/nonexistent", "/nonexistent", port)
        r.tick = lambda now, wall: None
        r.nmea.line = lambda text, now=None, was=r.nmea.line: print(text) or was(text, now)
        for baud in BAUDS:
            r.port = port
            fd = open_port(port, baud)
            try:
                if r.read(fd, baud, 3):
                    return
            finally:
                os.close(fd)
        raise SystemExit("No GPS sentences from " + port)
    os.makedirs(RUN_DIR, exist_ok=True)
    os.makedirs(STATE_DIR, exist_ok=True)
    r = Reader()
    try:
        r.run()
    finally:
        r.sky.save()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
