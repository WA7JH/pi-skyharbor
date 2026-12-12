#!/usr/bin/env python3
"""SkyHarbor status page - shows which RTL-SDR dongles are plugged in and receiving.

Part of Pi SkyHarbor Feeder: https://github.com/WA7JH/pi-skyharbor-feeder

Open http://<pi-address>:8095 on a phone. Refreshes every 2 seconds.
The combined aircraft and ship map is at http://<pi-address>:8095/map,
and the home page listing every local page is at http://<pi-address>:8095/home.
Uses only the Python standard library.
"""
import collections
import glob
import json
import os
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8095
VERSION = "1.6.0"

# One entry per dongle, matched by the serial number written to its EEPROM.
# The installer writes /opt/sdr-status/dongles.json; these are the defaults.
DONGLES = [
    {"serial": "00001090", "name": "ADS-B", "band": "1090 MHz",
     "service": "dump1090-fa", "feed_port": 30003, "quiet_after": 30,
     "aircraft_json": "/run/dump1090-fa/aircraft.json"},
    {"serial": "00000162", "name": "AIS", "band": "162 MHz marine VHF",
     "service": "ais-catcher", "feed_port": 10110, "quiet_after": 180,
     "aircraft_json": None},
]
try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "dongles.json")) as _f:
        DONGLES = json.load(_f)
except (OSError, ValueError):
    pass
RTL_IDS = {("0bda", "2838"), ("0bda", "2832")}

lock = threading.Lock()
stamps = {d["serial"]: collections.deque() for d in DONGLES}
# UAT only: ground-station uplinks ("+" lines) and aircraft downlinks ("-" lines).
up_stamps = {d["serial"]: collections.deque() for d in DONGLES}
down_stamps = {d["serial"]: collections.deque() for d in DONGLES}
last_msg = {d["serial"]: 0.0 for d in DONGLES}


def is_uat(d):
    return d.get("service") == "dump978-fa"


def listen(d):
    """Stay connected to the decoder's output port and count message lines."""
    s = d["serial"]
    uat = is_uat(d)
    while True:
        try:
            with socket.create_connection(("127.0.0.1", d["feed_port"]), timeout=10) as c:
                c.settimeout(600)
                buf = b""
                while True:
                    data = c.recv(65536)
                    if not data:
                        break
                    buf += data
                    lines = buf.split(b"\n")
                    buf = lines.pop()
                    n = up = down = 0
                    for line in lines:
                        line = line.strip()
                        # Skip blanks, and for UAT the "!" status line dump978-fa sends on
                        # connect. (AIS NMEA sentences also start with "!", so only for UAT.)
                        if not line or (uat and line.startswith(b"!")):
                            continue
                        n += 1
                        if uat:
                            if line.startswith(b"+"):
                                up += 1
                            elif line.startswith(b"-"):
                                down += 1
                    if n:
                        now = time.time()
                        with lock:
                            stamps[s].extend([now] * n)
                            up_stamps[s].extend([now] * up)
                            down_stamps[s].extend([now] * down)
                            last_msg[s] = now
        except OSError:
            pass
        time.sleep(3)


def read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def usb_dongles():
    found = {}
    for dev in glob.glob("/sys/bus/usb/devices/*"):
        if (read(dev + "/idVendor"), read(dev + "/idProduct")) in RTL_IDS:
            found[read(dev + "/serial")] = {
                "usb_port": os.path.basename(dev),
                "product": read(dev + "/product"),
            }
    return found


def service_state(name):
    want = {"dump1090-fa": "dump1090-fa", "ais-catcher": "AIS-catcher"}.get(name, name)
    for c in glob.glob("/proc/[0-9]*/comm"):
        if read(c) == want:
            return "active"
    return "not running"


def aircraft_counts(path):
    try:
        with open(path) as f:
            ac = json.load(f).get("aircraft", [])
        return len(ac), sum(1 for a in ac if "lat" in a)
    except Exception:
        return None


def status():
    now = time.time()
    usb = usb_dongles()
    cards = []
    for d in DONGLES:
        s = d["serial"]
        with lock:
            for dq in (stamps[s], up_stamps[s], down_stamps[s]):
                while dq and dq[0] < now - 60:
                    dq.popleft()
            q = stamps[s]
            per_min = len(q)
            up_min, down_min = len(up_stamps[s]), len(down_stamps[s])
            per_10s = sum(1 for t in q if t >= now - 10)
            last = last_msg[s]
        u = usb.get(s)
        svc = service_state(d["service"])
        age = round(now - last) if last else None
        if not u:
            state, label = "red", "UNPLUGGED"
        elif svc != "active":
            state, label = "amber", "PLUGGED IN - service " + svc
        elif age is not None and age <= d["quiet_after"]:
            state, label = "green", "RECEIVING"
        else:
            state, label = "amber", "PLUGGED IN - no signal"
        card = {"name": d["name"], "band": d["band"], "serial": s,
                "state": state, "label": label, "service": d["service"],
                "service_state": svc, "usb_port": u["usb_port"] if u else None,
                "per_min": per_min, "per_10s": per_10s, "last_age": age}
        if is_uat(d):
            card["uplinks_per_min"], card["downlinks_per_min"] = up_min, down_min
        if d["aircraft_json"] and u:
            c = aircraft_counts(d["aircraft_json"])
            if c:
                card["aircraft"], card["with_pos"] = c
        cards.append(card)
    known = {d["serial"] for d in DONGLES}
    others = [{"serial": k or "(none)", **v} for k, v in usb.items() if k not in known]
    return {"host": socket.gethostname(), "time": time.strftime("%H:%M:%S"), "version": VERSION,
            "dongles": cards, "others": others}


# ---------------------------------------------------------------- logo --------
# The SkyHarbor "SH" monogram: ICON for browser tabs and page headers, LOGO for
# anything bigger. Same files as assets/ in the repository.
ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 200" role="img" aria-label="SkyHarbor">
<rect x="4" y="4" width="192" height="192" rx="44" fill="#14181d"/>
<path d="M66.9 139.6Q57.9 139.6 50.9 136.3Q44 133.1 40.1 127Q36.1 121 36.1 112.5V109.3H50.7V112.5Q50.7 119.5 55.1 123Q59.4 126.6 66.9 126.6Q74.6 126.6 78.3 123.6Q82.1 120.5 82.1 115.8Q82.1 110.9 78 108.7Q73.9 106.5 66.3 104.8L63.7 104.3Q55.6 102.5 49.9 99.8Q44.1 97 41 92.5Q37.9 88 37.9 80.9Q37.9 70.1 45.5 64.1Q53 58 65.6 58Q74 58 80.5 60.9Q87.1 63.7 90.8 69.4Q94.6 75.1 94.6 83.6V86.9H80V83.6Q80 76.8 76.2 73.9Q72.3 71 65.6 71Q58.9 71 55.7 73.5Q52.5 76.1 52.5 80.4Q52.5 84.8 55.8 87.2Q59.2 89.5 66.3 91.1L68.8 91.6Q77.2 93.4 83.5 96.2Q89.7 99 93.1 103.6Q96.6 108.2 96.6 115.4Q96.6 122.5 93 128Q89.3 133.4 82.7 136.5Q76 139.6 66.9 139.6ZM101.6 138V59.6H116.4V92H145.5V59.6H160.3V138H145.5V105.4H116.4V138Z" fill="#e8ecf0"/>
<path d="M30 168 q17.5 -12 35 0 t35 0 t35 0 t35 0" fill="none" stroke="#2fc4a8" stroke-width="12" stroke-linecap="round"/>
</svg>"""
LOGO_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 200" role="img" aria-label="SkyHarbor">
<rect x="4" y="4" width="192" height="192" rx="44" fill="#14181d"/>
<rect x="4" y="4" width="192" height="192" rx="44" fill="none" stroke="#2c343d" stroke-width="3"/>
<path d="M30 72 Q70 22 150 46" fill="none" stroke="#4ea3ff" stroke-width="3" stroke-dasharray="2 9" stroke-linecap="round"/>
<g transform="translate(144 26) scale(1.6) rotate(72 12 12)"><path d="M12 2 L13.6 9 L21 13 L21 14.6 L13.6 12.6 L13.2 18.4 L15.6 20.2 L15.6 21.6 L12 20.6 L8.4 21.6 L8.4 20.2 L10.8 18.4 L10.4 12.6 L3 14.6 L3 13 L10.4 9 Z" fill="#4ea3ff"/></g>
<path d="M72.4 143.3Q64.9 143.3 59.2 140.6Q53.5 138 50.3 133Q47.1 128 47.1 121V118.4H59V121Q59 126.8 62.6 129.7Q66.2 132.6 72.4 132.6Q78.6 132.6 81.7 130.1Q84.8 127.6 84.8 123.8Q84.8 119.7 81.4 117.9Q78.1 116.1 71.8 114.8L69.7 114.3Q63.1 112.8 58.3 110.6Q53.6 108.3 51.1 104.6Q48.5 101 48.5 95.1Q48.5 86.2 54.8 81.3Q61 76.3 71.3 76.3Q78.2 76.3 83.6 78.7Q88.9 81 92 85.6Q95.1 90.3 95.1 97.3V100H83.1V97.3Q83.1 91.8 80 89.4Q76.8 87 71.3 87Q65.8 87 63.1 89.1Q60.5 91.1 60.5 94.7Q60.5 98.3 63.3 100.2Q66 102.2 71.8 103.5L73.9 103.9Q80.8 105.4 85.9 107.7Q91.1 110 93.9 113.8Q96.8 117.5 96.8 123.4Q96.8 129.3 93.8 133.8Q90.8 138.2 85.3 140.8Q79.8 143.3 72.4 143.3ZM101.8 142V77.6H113.9V104.2H137.8V77.6H150V142H137.8V115.2H113.9V142Z" fill="#e8ecf0"/>
<path d="M36 166 q16 -9 32 0 t32 0 t32 0 t32 0" fill="none" stroke="#2fc4a8" stroke-width="7" stroke-linecap="round"/>
</svg>"""


# ---------------------------------------------------------------- map ---------
# The map reads what the decoders already publish; it changes nothing in them.
AIS_WEB = "http://127.0.0.1:8100"   # AIS-catcher's built-in web server
_ships_cache = {"t": 0.0, "ok": 0.0, "data": []}


def _load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None


def map_aircraft():
    out = []
    for d in DONGLES:
        path = d.get("aircraft_json")
        if not path:
            continue
        j = _load_json(path) or {}
        src = "UAT" if is_uat(d) else "1090"
        for a in j.get("aircraft", []):
            if "lat" not in a or "lon" not in a or a.get("seen_pos", 0) > 60:
                continue
            alt = a.get("alt_baro", a.get("alt_geom"))
            out.append({"hex": a.get("hex", ""), "flight": (a.get("flight") or "").strip(),
                        "lat": a["lat"], "lon": a["lon"], "alt": alt,
                        "gs": a.get("gs"), "track": a.get("track"),
                        "squawk": a.get("squawk"), "seen": a.get("seen"), "src": src})
    return out


NAV_STATUS = ["Under way (engine)", "At anchor", "Not under command", "Restricted manoeuvrability",
              "Constrained by draught", "Moored", "Aground", "Fishing", "Under way (sailing)",
              "", "", "Towing astern", "Pushing ahead / towing", "", "AIS-SART", ""]


def ship_kind(mmsi, shiptype):
    m = str(mmsi).zfill(9)
    if m.startswith("00"):
        return "Base station"
    if m.startswith("99"):
        return "Aid to navigation"
    if m.startswith("111"):
        return "SAR aircraft"
    t = shiptype or 0
    if t == 30: return "Fishing"
    if t in (31, 32, 52): return "Tug / towing"
    if t == 35: return "Military"
    if t == 36: return "Sailing"
    if t == 37: return "Pleasure craft"
    if t == 50: return "Pilot"
    if t == 51: return "Search and rescue"
    if t == 55: return "Law enforcement"
    if 40 <= t <= 49: return "High-speed craft"
    if 60 <= t <= 69: return "Passenger"
    if 70 <= t <= 79: return "Cargo"
    if 80 <= t <= 89: return "Tanker"
    return "Vessel"


def map_ships():
    """Ships from AIS-catcher's /api/ships_array.json, cached for 5 seconds."""
    if not any(d.get("service") == "ais-catcher" for d in DONGLES):
        return []
    now = time.time()
    if now - _ships_cache["t"] < 5:
        return _ships_cache["data"]
    ships = []
    try:
        with urllib.request.urlopen(AIS_WEB + "/api/ships_array.json", timeout=3) as r:
            j = json.load(r)
        static = {row[0]: row for row in j.get("static", []) if row}
        # dynamic row: mmsi, lat, lon, distance, heading, cog, speed, turn, status, age ...
        for row in j.get("dynamic", []):
            if len(row) < 10 or row[1] is None or row[2] is None:
                continue
            st = static.get(row[0], [])
            g = lambda i: st[i] if len(st) > i else None
            status = row[8] if isinstance(row[8], int) else 15
            ships.append({"mmsi": row[0], "lat": row[1], "lon": row[2],
                          "heading": row[4], "cog": row[5], "sog": row[6],
                          "status": NAV_STATUS[status] if 0 <= status < 16 else "",
                          "age": row[9], "name": (g(1) or "").strip(),
                          "callsign": (g(2) or "").strip(), "dest": (g(3) or "").strip(),
                          "kind": ship_kind(row[0], g(4))})
        _ships_cache["ok"] = now
    except Exception:
        # keep showing the last good list for 2 minutes if AIS-catcher hiccups
        ships = _ships_cache["data"] if now - _ships_cache["ok"] < 120 else []
    _ships_cache.update(t=now, data=ships)
    return ships


def station():
    r = _load_json("/run/dump1090-fa/receiver.json") or {}
    if "lat" in r and "lon" in r:
        return {"lat": r["lat"], "lon": r["lon"]}
    try:
        with urllib.request.urlopen(AIS_WEB + "/api/ships_array.json", timeout=3) as resp:
            st = json.load(resp).get("station") or {}
        if "lat" in st:
            return {"lat": st["lat"], "lon": st["lon"]}
    except Exception:
        pass
    return None


_station = {"v": None, "t": 0.0}


def get_station():
    """The receiver's location, looked up at most once a minute until found."""
    now = time.time()
    if _station["v"] is None and now - _station["t"] > 60:
        _station.update(v=station(), t=now)
    return _station["v"]


def map_page():
    """The map opens on the station itself (or the whole world until it's known)."""
    st = get_station()
    if st:
        centre, centred = "[%f, %f], 9" % (st["lat"], st["lon"]), "true"
    else:
        centre, centred = "[20, 0], 2", "false"
    return (MAP_PAGE.replace("__VERSION__", VERSION)
            .replace("__CENTER__", centre).replace("__CENTRED__", centred))


def map_data():
    return {"time": time.strftime("%H:%M:%S"), "host": socket.gethostname(),
            "station": get_station(), "aircraft": map_aircraft(), "ships": map_ships(),
            "cache": cache_info()}



# ---------------------------------------------------------------- map cache ---
# The Pi keeps its own copy of the map software (Leaflet) and of every background
# map tile anyone views, so the map keeps working when the internet is down and
# phones only need to reach the Pi. Tiles come from OpenStreetMap, fetched one at a
# time as they're viewed (never bulk-downloaded), per OSM's tile usage policy.
# systemd's CacheDirectory= gives this service a writable /var/cache/sdr-status.
CACHE_DIR = os.environ.get("CACHE_DIRECTORY", "/var/cache/sdr-status").split(":")[0]
CACHE_MAX_MB = 500            # oldest tiles are removed beyond this
TILE_REFRESH_DAYS = 30        # re-download a tile this old when the internet is up
TILE_URL = "https://tile.openstreetmap.org/%d/%d/%d.png"
USER_AGENT = "SkyHarbor/%s (+https://github.com/WA7JH/pi-skyharbor-feeder)" % VERSION
LIBS = {  # local name -> (source, content type)
    "leaflet.js": ("https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js",
                   "application/javascript"),
    "leaflet.css": ("https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css", "text/css"),
}
_cache = {"lock": threading.Lock(), "bytes": 0, "tiles": 0, "writable": False, "writes": 0}


def _fetch(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _save(path, data):
    """Write atomically; returns False if the cache isn't writable."""
    if not _cache["writable"]:
        return False
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = "%s.%d.tmp" % (path, threading.get_ident())
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def _cache_scan():
    """Count what's cached and trim it to CACHE_MAX_MB, oldest first."""
    files = []
    for root, _, names in os.walk(os.path.join(CACHE_DIR, "tiles")):
        for n in names:
            fp = os.path.join(root, n)
            try:
                st = os.stat(fp)
                files.append((st.st_mtime, st.st_size, fp))
            except OSError:
                pass
    total = sum(f[1] for f in files)
    limit = CACHE_MAX_MB * 1024 * 1024
    if total > limit:
        files.sort()
        while files and total > limit * 0.9:
            _, size, fp = files.pop(0)
            try:
                os.remove(fp)
                total -= size
            except OSError:
                pass
    with _cache["lock"]:
        _cache["bytes"], _cache["tiles"] = total, len(files)


def cache_init():
    try:
        os.makedirs(os.path.join(CACHE_DIR, "tiles"), exist_ok=True)
        test = os.path.join(CACHE_DIR, ".write-test")
        with open(test, "w") as f:
            f.write("ok")
        os.remove(test)
        _cache["writable"] = True
    except OSError:
        _cache["writable"] = False
    if _cache["writable"]:
        threading.Thread(target=_cache_scan, daemon=True).start()


def get_tile(z, x, y):
    """Returns PNG bytes from the cache or OpenStreetMap, or None."""
    path = os.path.join(CACHE_DIR, "tiles", str(z), str(x), "%d.png" % y)
    try:
        age_days = (time.time() - os.path.getmtime(path)) / 86400
        with open(path, "rb") as f:
            cached = f.read()
    except OSError:
        cached, age_days = None, None
    if cached is not None and age_days < TILE_REFRESH_DAYS:
        return cached
    try:
        data = _fetch(TILE_URL % (z, x, y))
    except (urllib.error.URLError, OSError, ValueError):
        return cached   # offline: an old tile beats no tile
    if _save(path, data):
        with _cache["lock"]:
            if cached is None:
                _cache["tiles"] += 1
                _cache["bytes"] += len(data)
            _cache["writes"] += 1
            prune = _cache["writes"] % 500 == 0 or _cache["bytes"] > CACHE_MAX_MB * 1024 * 1024
        if prune:
            threading.Thread(target=_cache_scan, daemon=True).start()
    return data


def get_lib(name):
    src, ctype = LIBS[name]
    path = os.path.join(CACHE_DIR, "lib", "1.9.4-" + name)
    try:
        with open(path, "rb") as f:
            return f.read(), ctype
    except OSError:
        pass
    try:
        data = _fetch(src)
    except (urllib.error.URLError, OSError, ValueError):
        return None, ctype
    _save(path, data)
    return data, ctype


def cache_info():
    with _cache["lock"]:
        return {"saving": _cache["writable"], "tiles": _cache["tiles"],
                "mb": round(_cache["bytes"] / 1048576, 1), "max_mb": CACHE_MAX_MB}


# ---------------------------------------------------------------- home --------
# Every page and data port a SkyHarbor Pi can offer. Each is checked live. An item
# is listed when its software is installed (the "installed" file exists) or when it
# answers; listed items that don't answer get a red dot.
PAGES = [
    {"id": "status", "title": "SkyHarbor status", "desc": "Which radio is which, live message counts",
     "port": 8095, "path": "/", "self": True},
    {"id": "map", "title": "SkyHarbor map", "desc": "Aircraft (1090 and UAT) and ships on one map",
     "port": 8095, "path": "/map", "self": True},
    {"id": "skyaware", "title": "SkyAware 1090", "desc": "FlightAware's aircraft map for 1090 MHz",
     "port": 80, "path": "/skyaware/", "installed": "/etc/default/dump1090-fa"},
    {"id": "skyaware978", "title": "SkyAware 978 (UAT)", "desc": "FlightAware's aircraft map for 978 MHz",
     "port": 80, "path": "/skyaware978/", "installed": "/etc/default/dump978-fa"},
    {"id": "tar1090", "title": "ADS-B Exchange map", "desc": "tar1090 aircraft map",
     "port": 80, "path": "/adsbx/", "installed": None},
    {"id": "fr24", "title": "Flightradar24 feeder", "desc": "fr24feed status and settings",
     "port": 8754, "path": "/", "installed": "/etc/fr24feed.ini"},
    {"id": "ais", "title": "AIS-catcher ships", "desc": "Ship map, vessel list and statistics",
     "port": 8100, "path": "/", "installed": "/etc/AIS-catcher/config.json"},
]
FEEDS = [
    {"title": "Aircraft, BaseStation / SBS", "port": 30003, "use": "Studio, Virtual Radar Server, PlanePlotter",
     "installed": "/etc/default/dump1090-fa"},
    {"title": "Aircraft, Beast binary", "port": 30005, "use": "other ADS-B decoders and feeders",
     "installed": "/etc/default/dump1090-fa"},
    {"title": "UAT 978, raw", "port": 30978, "use": "FR24 UAT feeder, ADS-B Exchange",
     "installed": "/etc/default/dump978-fa"},
    {"title": "UAT 978, JSON", "port": 30979, "use": "apps that read dump978 JSON",
     "installed": "/etc/default/dump978-fa"},
    {"title": "Ships, NMEA", "port": 10110, "use": "Studio, OpenCPN, other chart plotters",
     "installed": "/etc/AIS-catcher/config.json"},
]
NETWORKS = [
    {"title": "FlightAware", "url": "https://www.flightaware.com/adsb/stats/", "proc": "piaware",
     "installed": "/usr/bin/piaware"},
    {"title": "ADS-B Exchange", "url": "https://www.adsbexchange.com/myip/", "proc": "feed-adsbx",
     "installed": "/etc/default/adsbexchange"},
    {"title": "Flightradar24", "url": "https://www.flightradar24.com/account/data-sharing", "proc": "fr24feed",
     "installed": "/etc/fr24feed.ini"},
    {"title": "aiscatcher.org", "url": "https://www.aiscatcher.org/", "proc": "AIS-catcher",
     "installed": "/etc/AIS-catcher/config.json"},
    # Ship networks set up as extra AIS-catcher outputs: listed when its settings mention them.
    {"title": "AIShub", "url": "https://www.aishub.net/", "proc": "AIS-catcher",
     "ais_output": "aishub.net"},
    {"title": "aprs.fi", "url": "https://aprs.fi/", "proc": "AIS-catcher",
     "ais_output": "aprs.fi"},
]
AIS_CONFIG = "/etc/AIS-catcher/config.json"
_home_cache = {"t": 0.0, "data": None}


def _tcp_up(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.5):
            return True
    except OSError:
        return False


def _http_up(port, path):
    try:
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), method="GET")
        with urllib.request.urlopen(req, timeout=2) as r:
            return r.status < 400
    except Exception:
        return False


def _procs():
    names = set()
    for c in glob.glob("/proc/[0-9]*/comm"):
        names.add(read(c))
    return names


def home_data():
    now = time.time()
    if _home_cache["data"] and now - _home_cache["t"] < 10:
        return _home_cache["data"]
    results = {}

    def check(key, fn, *args):
        results[key] = fn(*args)

    threads = []
    for p in PAGES:
        if not p.get("self"):
            threads.append(threading.Thread(target=check, args=("p" + p["id"], _http_up, p["port"], p["path"])))
    for f in FEEDS:
        threads.append(threading.Thread(target=check, args=("f%d" % f["port"], _tcp_up, f["port"])))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    procs = _procs()

    try:
        with open(AIS_CONFIG) as f:
            ais_cfg = json.load(f)
        ais_outputs = json.dumps([ais_cfg.get(k) for k in ("udp", "tcp", "http")])
    except (OSError, ValueError):
        ais_outputs = ""

    def listed(item, up):
        if item.get("ais_output"):   # only the host name is checked; nothing secret is shown
            return item["ais_output"] in ais_outputs
        return up or item.get("self") or bool(item.get("installed") and os.path.exists(item["installed"]))

    pages = []
    for p in PAGES:
        up = True if p.get("self") else results.get("p" + p["id"], False)
        if listed(p, up):
            pages.append({"title": p["title"], "desc": p["desc"], "port": p["port"], "path": p["path"], "up": up})
    feeds = []
    for f in FEEDS:
        up = results.get("f%d" % f["port"], False)
        if listed(f, up):
            feeds.append({"title": f["title"], "port": f["port"], "use": f["use"], "up": up})
    nets = []
    for n in NETWORKS:
        up = n["proc"][:15] in procs   # /proc comm names are cut to 15 characters
        if listed(n, up):
            nets.append({"title": n["title"], "url": n["url"], "up": up})
    data = {"host": socket.gethostname(), "time": time.strftime("%H:%M:%S"), "version": VERSION,
            "pages": pages, "feeds": feeds, "networks": nets}
    _home_cache.update(t=now, data=data)
    return data


HOME_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SkyHarbor</title>
<link rel="icon" type="image/svg+xml" href="favicon.svg">
<style>
:root{--bg:#14181d;--card:#1f252c;--txt:#e8ecf0;--dim:#93a0ad;
--green:#2fb35a;--red:#d9443a;--link:#7cc4ff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);
font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
header{padding:14px 16px 4px;display:flex;justify-content:space-between;align-items:baseline;gap:10px;flex-wrap:wrap}
h1{font-size:20px;margin:0}
.ver{font-size:13px;color:var(--dim);font-weight:400}
.logo{width:28px;height:28px;vertical-align:-7px;margin-right:9px}
#meta{color:var(--dim);font-size:13px}
h2{font-size:13px;text-transform:uppercase;letter-spacing:1px;color:var(--dim);margin:22px 16px 8px;font-weight:600}
.grid{padding:0 12px;display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(260px,1fr))}
a.card{display:block;background:var(--card);border-radius:12px;padding:14px 16px;color:var(--txt);
text-decoration:none;border:2px solid transparent}
a.card:hover{border-color:#3a4654}
a.card.down{opacity:.55}
.t{font-size:18px;font-weight:700;display:flex;align-items:center;gap:8px}
.d{color:var(--dim);font-size:14px;margin-top:4px}
.u{color:var(--link);font-size:13px;margin-top:8px;font-family:ui-monospace,Consolas,monospace;word-break:break-all}
.dot{width:10px;height:10px;border-radius:50%;background:var(--green);flex:none}
.down .dot,.dot.down{background:var(--red)}
.list{margin:0 12px;background:var(--card);border-radius:12px;overflow:hidden}
.item{display:flex;align-items:center;gap:10px;padding:11px 16px;border-top:1px solid #2c343d;font-size:15px}
.item:first-child{border-top:none}
.item .grow{flex:1}
.item .sub{color:var(--dim);font-size:13px}
.mono{font-family:ui-monospace,Consolas,monospace;color:var(--link)}
.item a{color:var(--link);text-decoration:none;font-weight:600}
footer{padding:22px 16px 20px;color:var(--dim);font-size:12px}
#err{display:none;margin:12px;padding:12px;border-radius:8px;background:var(--red);color:#fff;font-weight:700}
</style></head><body>
<header><h1><img class="logo" src="favicon.svg" alt="">SkyHarbor <span class="ver">__VERSION__</span></h1><span id="meta"></span></header>
<div id="err">Lost contact with the Pi - retrying...</div>
<h2>Pages</h2>
<div class="grid" id="pages"></div>
<h2 id="feedsh">Data feeds for other apps</h2>
<div class="list" id="feeds"></div>
<h2 id="netsh">Your networks</h2>
<div class="list" id="nets"></div>
<footer>Pi SkyHarbor Feeder · Imagined by WA7JH · Built by Claude</footer>
<script>
const host = location.hostname;
function esc(s){return String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function url(p){return 'http://' + host + (p.port === 80 ? '' : ':' + p.port) + p.path}
function render(j){
 document.getElementById('meta').textContent = j.host + ' · ' + j.time;
 document.getElementById('pages').innerHTML = j.pages.map(p => `<a class="card${p.up?'':' down'}" href="${esc(url(p))}">
   <div class="t"><span class="dot"></span>${esc(p.title)}</div>
   <div class="d">${esc(p.desc)}${p.up?'':' · not responding'}</div>
   <div class="u">${esc(url(p).replace('http://',''))}</div></a>`).join('');
 document.getElementById('feedsh').style.display = j.feeds.length ? '' : 'none';
 document.getElementById('feeds').style.display = j.feeds.length ? '' : 'none';
 document.getElementById('feeds').innerHTML = j.feeds.map(f => `<div class="item"><span class="dot${f.up?'':' down'}"></span>
   <div class="grow">${esc(f.title)}<div class="sub">${esc(f.use)}${f.up?'':' · not responding'}</div></div>
   <span class="mono">${esc(host)}:${f.port}</span></div>`).join('');
 document.getElementById('netsh').style.display = j.networks.length ? '' : 'none';
 document.getElementById('nets').style.display = j.networks.length ? '' : 'none';
 document.getElementById('nets').innerHTML = j.networks.map(n => `<div class="item"><span class="dot${n.up?'':' down'}"></span>
   <div class="grow">${esc(n.title)}<div class="sub">${n.up?'feeder running':'feeder not running'}</div></div>
   <a href="${esc(n.url)}" target="_blank" rel="noopener">Stats &rarr;</a></div>`).join('');
}
async function tick(){
 try{const r=await fetch('home.json',{cache:'no-store'});
  render(await r.json());document.getElementById('err').style.display='none'}
 catch(e){document.getElementById('err').style.display='block'}
}
tick();setInterval(tick,10000);
</script></body></html>"""


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SkyHarbor status</title>
<link rel="icon" type="image/svg+xml" href="favicon.svg">
<style>
:root{--bg:#14181d;--card:#1f252c;--txt:#e8ecf0;--dim:#93a0ad;
--green:#2fb35a;--amber:#e0a020;--red:#d9443a}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);
font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
header{padding:14px 16px 4px;display:flex;justify-content:space-between;align-items:baseline}
h1{font-size:20px;margin:0}
.ver{font-size:13px;color:var(--dim);font-weight:400}
.logo{width:28px;height:28px;vertical-align:-7px;margin-right:9px}
footer{padding:0 16px 20px;color:var(--dim);font-size:12px}
#meta{color:var(--dim);font-size:13px}
.nav{color:#7cc4ff;text-decoration:none;font-size:15px;font-weight:600;margin-right:10px}
main{padding:8px 12px 24px;display:grid;gap:12px;
grid-template-columns:repeat(auto-fit,minmax(300px,1fr))}
.card{background:var(--card);border-radius:12px;overflow:hidden;border:2px solid transparent}
.card.green{border-color:var(--green)}.card.amber{border-color:var(--amber)}.card.red{border-color:var(--red)}
.state{padding:14px 16px;font-size:24px;font-weight:700;letter-spacing:.5px}
.green .state{background:var(--green);color:#06210f}
.amber .state{background:var(--amber);color:#2a1d00}
.red .state{background:var(--red);color:#fff}
.body{padding:12px 16px 16px}
.title{font-size:22px;font-weight:700}
.band{color:var(--dim);font-size:14px;margin-bottom:10px}
.big{font-size:40px;font-weight:700;line-height:1.1;font-variant-numeric:tabular-nums}
.unit{font-size:15px;color:var(--dim);font-weight:400}
.row{display:flex;justify-content:space-between;padding:6px 0;
border-top:1px solid #2c343d;font-size:15px}
.row span:first-child{color:var(--dim)}
.mono{font-family:ui-monospace,Consolas,monospace}
.pulse{animation:p 1s ease-out}
@keyframes p{from{background:#3a4a3a}to{background:transparent}}
#others{padding:0 16px 16px;color:var(--amber)}
#err{display:none;margin:12px;padding:12px;border-radius:8px;background:var(--red);color:#fff;font-weight:700}
</style></head><body>
<header><h1><img class="logo" src="favicon.svg" alt="">SkyHarbor <span class="ver">__VERSION__</span></h1><span><a class="nav" href="home">Home</a><a class="nav" href="map">Map</a> <span id="meta"></span></span></header>
<div id="err">Lost contact with the Pi - retrying...</div>
<main id="cards"></main>
<div id="others"></div>
<footer>Pi SkyHarbor Feeder · Imagined by WA7JH · Built by Claude</footer>
<script>
const prev = {};
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function ago(a){if(a===null)return 'never';if(a<60)return a+' s ago';
 if(a<3600)return Math.floor(a/60)+' min ago';return Math.floor(a/3600)+' h ago'}
function render(j){
 document.getElementById('meta').textContent=j.host+' · '+j.time;
 const m=document.getElementById('cards');
 m.innerHTML=j.dongles.map(d=>{
  let extra='';
  if(d.uplinks_per_min!==undefined) extra+=`<div class="row"><span>Ground stations (last min)</span><span>${d.uplinks_per_min} msgs</span></div><div class="row"><span>Aircraft msgs (last min)</span><span>${d.downlinks_per_min} msgs</span></div>`;
  if(d.aircraft!==undefined) extra+=`<div class="row"><span>Aircraft (with position)</span><span>${d.aircraft} (${d.with_pos})</span></div>`;
  const flash = prev[d.serial]!==undefined && d.per_10s>0 && d.last_age!==null && d.last_age<=2 ? ' pulse':'';
  return `<div class="card ${d.state}">
   <div class="state">${esc(d.label)}</div>
   <div class="body${flash}">
    <div class="title">${esc(d.name)}</div><div class="band">${esc(d.band)}</div>
    <div class="big">${d.per_min} <span class="unit">msgs / min</span></div>
    <div class="row"><span>Last 10 seconds</span><span>${d.per_10s} msgs</span></div>
    <div class="row"><span>Last message</span><span>${ago(d.last_age)}</span></div>
    ${extra}
    <div class="row"><span>Serial</span><span class="mono">${esc(d.serial)}</span></div>
    <div class="row"><span>USB port</span><span class="mono">${d.usb_port?esc(d.usb_port):'-'}</span></div>
    <div class="row"><span>Service</span><span>${esc(d.service)}: ${esc(d.service_state)}</span></div>
   </div></div>`}).join('');
 j.dongles.forEach(d=>prev[d.serial]=d.per_min);
 const o=document.getElementById('others');
 o.innerHTML=j.others.length?'Other SDRs detected: '+j.others.map(x=>`<span class="mono">${esc(x.serial)}</span> on USB ${esc(x.usb_port)}`).join(', '):'';
}
async function tick(){
 try{const r=await fetch('status.json',{cache:'no-store'});
  render(await r.json());document.getElementById('err').style.display='none'}
 catch(e){document.getElementById('err').style.display='block'}
}
tick();setInterval(tick,2000);
</script></body></html>"""


MAP_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SkyHarbor map</title>
<link rel="icon" type="image/svg+xml" href="favicon.svg">
<link rel="stylesheet" href="lib/leaflet.css">
<script src="lib/leaflet.js"></script>
<style>
:root{--bg:#14181d;--card:#1f252c;--txt:#e8ecf0;--dim:#93a0ad;
--adsb:#4ea3ff;--uat:#e0a020;--ship:#2fc4a8;--fixed:#b48cff;--red:#d9443a}
*{box-sizing:border-box}
html,body{height:100%;margin:0;background:var(--bg);color:var(--txt);
font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
body{display:flex;flex-direction:column}
header{padding:10px 16px;display:flex;justify-content:space-between;align-items:baseline;gap:10px;flex-wrap:wrap}
h1{font-size:20px;margin:0}
.ver{font-size:13px;color:var(--dim);font-weight:400}
.logo{width:28px;height:28px;vertical-align:-7px;margin-right:9px}
.nav{color:#7cc4ff;text-decoration:none;font-size:15px;font-weight:600;margin-right:10px}
#meta{color:var(--dim);font-size:13px}
#map{flex:1;background:#0e1114}
.leaflet-tile-pane{filter:invert(1) hue-rotate(180deg) brightness(.85) contrast(.9) saturate(.5)}
#legend{position:absolute;z-index:1000;right:10px;bottom:24px;background:rgba(31,37,44,.94);
border-radius:12px;padding:10px 14px;font-size:14px;min-width:190px;box-shadow:0 2px 10px rgba(0,0,0,.5)}
#legend label{display:flex;align-items:center;gap:8px;padding:4px 0;cursor:pointer}
#legend .n{margin-left:auto;font-variant-numeric:tabular-nums;color:var(--dim)}
.sw{width:12px;height:12px;border-radius:3px;display:inline-block}
#err{display:none;position:absolute;z-index:1001;left:10px;top:60px;padding:10px;border-radius:8px;background:var(--red);color:#fff;font-weight:700}
.leaflet-popup-content-wrapper,.leaflet-popup-tip{background:var(--card);color:var(--txt)}
.leaflet-popup-content{margin:10px 14px;font-size:14px;line-height:1.45}
.pt{font-size:16px;font-weight:700}.pd{color:var(--dim)}
.tag{display:inline-block;font-size:11px;font-weight:700;border-radius:4px;padding:1px 5px;margin-left:6px;color:#111}
.ico{background:none;border:none}
.lbl{position:absolute;left:22px;top:3px;white-space:nowrap;font-size:11px;font-weight:600;
color:var(--txt);text-shadow:0 0 3px #000,0 0 3px #000}
.uatlbl{color:var(--uat)}
.cachel{color:var(--dim);font-size:12px;padding-top:6px;border-top:1px solid #2c343d;margin-top:4px}
.leaflet-container a{color:#7cc4ff}
</style></head><body>
<header><h1><img class="logo" src="favicon.svg" alt="">SkyHarbor <span class="ver">__VERSION__</span></h1>
<span><a class="nav" href="home">Home</a><a class="nav" href="./">Status</a> <span id="meta"></span></span></header>
<div id="map"></div>
<div id="err">Lost contact with the Pi - retrying...</div>
<div id="legend">
 <label><input type="checkbox" id="t1090" checked><span class="sw" style="background:var(--adsb)"></span>Aircraft 1090<span class="n" id="n1090">0</span></label>
 <label><input type="checkbox" id="tuat" checked><span class="sw" style="background:var(--uat)"></span>Aircraft UAT 978<span class="n" id="nuat">0</span></label>
 <label><input type="checkbox" id="tship" checked><span class="sw" style="background:var(--ship)"></span>Ships<span class="n" id="nship">0</span></label>
 <label><input type="checkbox" id="tfixed"><span class="sw" style="background:var(--fixed)"></span>Buoys &amp; base stations<span class="n" id="nfixed">0</span></label>
 <label><input type="checkbox" id="tlbl" checked>Labels</label>
 <div id="cache" class="cachel"></div>
</div>
<script>
const map = L.map('map', {zoomControl:true, worldCopyJump:true}).setView(__CENTER__);
// OpenStreetMap's standard map (no key needed) through the Pi's tile cache,
// darkened in CSS to match SkyHarbor
L.tileLayer('tiles/{z}/{x}/{y}.png', {
  maxZoom: 19,
  attribution:'&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'}).addTo(map);
const layers = {a1090:L.layerGroup().addTo(map), uat:L.layerGroup().addTo(map),
  ship:L.layerGroup().addTo(map), fixed:L.layerGroup()};
const toggles = {t1090:'a1090', tuat:'uat', tship:'ship', tfixed:'fixed'};
for (const [id, k] of Object.entries(toggles)) {
  const el = document.getElementById(id);
  try { const v = localStorage.getItem('sh_'+id); if (v !== null) el.checked = v === '1'; } catch(e) {}
  const apply = () => { el.checked ? layers[k].addTo(map) : map.removeLayer(layers[k]);
    try { localStorage.setItem('sh_'+id, el.checked ? '1' : '0'); } catch(e) {} };
  el.addEventListener('change', apply); apply();
}
const lblBox = document.getElementById('tlbl');
lblBox.addEventListener('change', () => document.getElementById('map').classList.toggle('nolbl', !lblBox.checked));
document.head.insertAdjacentHTML('beforeend','<style>.nolbl .lbl{display:none}</style>');

function esc(s){return String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
const PLANE = c => `<path d="M12 2 L13.6 9 L21 13 L21 14.6 L13.6 12.6 L13.2 18.4 L15.6 20.2 L15.6 21.6 L12 20.6 L8.4 21.6 L8.4 20.2 L10.8 18.4 L10.4 12.6 L3 14.6 L3 13 L10.4 9 Z" fill="${c}" stroke="#000" stroke-width=".8"/>`;
const BOAT = c => `<path d="M12 2 L17 17 L12 14.5 L7 17 Z" fill="${c}" stroke="#000" stroke-width=".8"/>`;
const STILL = c => `<circle cx="12" cy="12" r="5" fill="${c}" stroke="#000" stroke-width=".8"/>`;
const FIXED = c => `<path d="M12 6 L18 12 L12 18 L6 12 Z" fill="${c}" stroke="#000" stroke-width=".8"/>`;
function icon(shape, color, rot, label, lblClass) {
  const svg = `<svg width="24" height="24" viewBox="0 0 24 24" style="transform:rotate(${rot||0}deg)">${shape(color)}</svg>`;
  const lbl = label ? `<span class="lbl ${lblClass||''}">${esc(label)}</span>` : '';
  return L.divIcon({className:'ico', html:`<div style="position:relative">${svg}${lbl}</div>`, iconSize:[24,24], iconAnchor:[12,12], popupAnchor:[0,-10]});
}
const fmt = (v, u) => v === null || v === undefined ? '-' : (typeof v === 'number' ? Math.round(v).toLocaleString() : esc(v)) + (u||'');
function acPopup(a) {
  const tag = a.src === 'UAT' ? '<span class="tag" style="background:var(--uat)">UAT</span>' : '<span class="tag" style="background:var(--adsb)">1090</span>';
  return `<div class="pt">${esc(a.flight || a.hex.toUpperCase())}${tag}</div>
   <div class="pd">ICAO ${esc(a.hex.toUpperCase())}${a.squawk?' · squawk '+esc(a.squawk):''}</div>
   Altitude ${a.alt==='ground'?'on ground':fmt(a.alt,' ft')}<br>Speed ${fmt(a.gs,' kt')} · Track ${fmt(a.track,'°')}<br>
   <a href="https://globe.adsbexchange.com/?icao=${esc(a.hex.replace('~',''))}" target="_blank" rel="noopener">ADS-B Exchange</a> ·
   <a href="https://www.flightaware.com/live/modes/${esc(a.hex.replace('~',''))}/redirect" target="_blank" rel="noopener">FlightAware</a>`;
}
function shipPopup(s) {
  return `<div class="pt">${esc(s.name || 'MMSI '+s.mmsi)}<span class="tag" style="background:${s.fixed?'var(--fixed)':'var(--ship)'}">AIS</span></div>
   <div class="pd">${esc(s.kind)} · MMSI ${s.mmsi}${s.callsign?' · '+esc(s.callsign):''}</div>
   ${s.fixed ? '' : `Speed ${s.sog==null?'-':s.sog.toFixed(1)+' kt'} · Course ${fmt(s.cog,'°')}<br>`}
   ${s.status?esc(s.status)+'<br>':''}${s.dest?'Destination '+esc(s.dest)+'<br>':''}
   <span class="pd">Heard ${s.age<60?s.age+' s':Math.round(s.age/60)+' min'} ago</span><br>
   <a href="https://www.marinetraffic.com/en/ais/details/ships/mmsi:${s.mmsi}" target="_blank" rel="noopener">MarineTraffic</a>`;
}
// Keep one marker per object and move it, so open popups stay open.
const markers = {};
function upsert(key, layer, ll, ic, popup) {
  let m = markers[key];
  if (!m) { m = markers[key] = L.marker(ll, {icon: ic}).bindPopup(popup); m._layer = layer; layer.addLayer(m); }
  else {
    if (m._layer !== layer) { m._layer.removeLayer(m); layer.addLayer(m); m._layer = layer; }
    m.setLatLng(ll); m.setIcon(ic); m.setPopupContent(popup);
  }
  m._seen = true;
}
let centred = __CENTRED__, home = null;
function render(j) {
  document.getElementById('meta').textContent = j.host + ' · ' + j.time;
  if (j.station && !home) {
    home = L.circleMarker([j.station.lat, j.station.lon], {radius:6, color:'#fff', weight:2, fillColor:'#d9443a', fillOpacity:1})
      .bindPopup('<div class="pt">SkyHarbor station</div>').addTo(map);
    if (!centred) { map.setView([j.station.lat, j.station.lon], 9); centred = true; }
  }
  for (const k in markers) markers[k]._seen = false;
  let n1090 = 0, nuat = 0, nship = 0, nfixed = 0;
  for (const a of j.aircraft) {
    const uat = a.src === 'UAT';
    uat ? nuat++ : n1090++;
    const label = (a.flight || a.hex.toUpperCase()) + (uat ? ' UAT' : '');
    upsert('a' + a.src + a.hex, uat ? layers.uat : layers.a1090, [a.lat, a.lon],
      icon(PLANE, uat ? '#e0a020' : '#4ea3ff', a.track, label, uat ? 'uatlbl' : ''), acPopup(a));
  }
  for (const s of j.ships) {
    s.fixed = s.kind === 'Base station' || s.kind === 'Aid to navigation';
    s.fixed ? nfixed++ : nship++;
    const moving = s.sog !== null && s.sog >= 0.5;
    const shape = s.fixed ? FIXED : (moving ? BOAT : STILL);
    const rot = moving ? (s.cog ?? s.heading ?? 0) : 0;
    upsert('s' + s.mmsi, s.fixed ? layers.fixed : layers.ship, [s.lat, s.lon],
      icon(shape, s.fixed ? '#b48cff' : '#2fc4a8', rot, s.name || (s.fixed ? '' : String(s.mmsi))), shipPopup(s));
  }
  for (const k in markers) if (!markers[k]._seen) { markers[k]._layer.removeLayer(markers[k]); delete markers[k]; }
  document.getElementById('n1090').textContent = n1090;
  document.getElementById('nuat').textContent = nuat;
  document.getElementById('nship').textContent = nship;
  document.getElementById('nfixed').textContent = nfixed;
  const c = j.cache;
  document.getElementById('cache').textContent = !c ? '' : c.saving
    ? `Map saved on Pi: ${c.tiles.toLocaleString()} tiles, ${c.mb} MB`
    : 'Map not saved on Pi (cache folder not writable)';
}
async function tick() {
  try { const r = await fetch('map.json', {cache:'no-store'});
    render(await r.json()); document.getElementById('err').style.display = 'none'; }
  catch(e) { document.getElementById('err').style.display = 'block'; }
}
tick(); setInterval(tick, 2000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/status.json"):
            body = json.dumps(status()).encode()
            ctype = "application/json"
        elif self.path.startswith("/map.json"):
            body = json.dumps(map_data()).encode()
            ctype = "application/json"
        elif self.path.startswith("/home.json"):
            body = json.dumps(home_data()).encode()
            ctype = "application/json"
        elif self.path.split("?")[0] == "/home":
            body = HOME_PAGE.replace("__VERSION__", VERSION).encode()
            ctype = "text/html; charset=utf-8"
        elif self.path.split("?")[0] in ("/favicon.svg", "/logo.svg"):
            body = (ICON_SVG if self.path.startswith("/favicon") else LOGO_SVG).encode()
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Cache-Control", "max-age=86400")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        elif self.path.startswith("/tiles/"):
            self.send_tile()
            return
        elif self.path.split("?")[0] in ("/lib/leaflet.js", "/lib/leaflet.css"):
            body, ctype = get_lib(self.path.split("?")[0][5:])
            if body is None:
                self.send_error(503, "Map software not cached yet and the Pi can't reach the internet")
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "max-age=86400")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        elif self.path.split("?")[0] == "/map":
            body = map_page().encode()
            ctype = "text/html; charset=utf-8"
        elif self.path in ("/", "/index.html"):
            body = PAGE.replace("__VERSION__", VERSION).encode()
            ctype = "text/html; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_tile(self):
        try:
            z, x, y = self.path.split("?")[0][len("/tiles/"):].removesuffix(".png").split("/")
            z, x, y = int(z), int(x), int(y)
            if not (0 <= z <= 19 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
                raise ValueError
        except ValueError:
            self.send_error(404)
            return
        data = get_tile(z, x, y)
        if data is None:
            self.send_error(504, "Tile not cached and the Pi can't reach OpenStreetMap")
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Cache-Control", "max-age=604800")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    cache_init()
    for d in DONGLES:
        threading.Thread(target=listen, args=(d,), daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
