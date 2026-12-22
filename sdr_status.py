#!/usr/bin/env python3
"""SkyHarbor status page - shows which RTL-SDR dongles are plugged in and receiving.

Part of Pi SkyHarbor Feeder: https://github.com/WA7JH/pi-skyharbor-feeder

http://<pi-address>:8095/ is the SkyHarbor map (aircraft and ships together), and
http://<pi-address>:8095/status shows each radio, every local page and your networks,
with Restart buttons. Uses only the Python standard library.

Run as root once:  python3 sdr_status.py --setup   (sets up the Restart buttons)
"""
import collections
import glob
import html
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8095
VERSION = "1.10.0"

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
            "dongles": cards, "others": others,
            "can_restart": restart_ready(), "restartable": restart_labels(),
            "update": _upd["latest"] if update_available() else None}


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
    return page(MAP_PAGE, "map", __CENTER__=centre, __CENTRED__=centred)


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


# ---------------------------------------------------------------- header bar ---
# One bar on every page: logo, Map · Status · Pages, a button per radio, Pi name and time.
BAR_CSS = """
[hidden]{display:none!important}
.bar{display:flex;align-items:center;gap:8px 20px;flex-wrap:wrap;padding:10px 16px;
border-bottom:1px solid #262e37;background:#14181d;position:relative;z-index:1100}
.brand{display:flex;align-items:center;gap:9px;color:#e8ecf0;text-decoration:none;font-size:20px;font-weight:700}
.brand img{width:28px;height:28px}
.brand .ver{font-size:13px;color:#93a0ad;font-weight:400}
.navs{display:flex;align-items:center;gap:18px}
.nav{color:#7cc4ff;text-decoration:none;font:600 15px system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
background:none;border:0;border-bottom:2px solid transparent;padding:2px 0;cursor:pointer}
.nav.cur{color:#e8ecf0;border-bottom-color:#2fc4a8}
.pg{position:relative}
.pgmenu{display:block;position:absolute;left:0;top:calc(100% + 8px);min-width:260px;background:#1f252c;
border:1px solid #2c343d;border-radius:10px;padding:6px 0;box-shadow:0 10px 30px rgba(0,0,0,.45);z-index:1200}
.pgmenu a{display:flex;align-items:center;gap:10px;padding:10px 14px;color:#e8ecf0;text-decoration:none;font-size:15px;white-space:nowrap}
.pgmenu a:hover,.pgmenu a.sel{background:#283038}
.pgmenu a.ext{color:#7cc4ff;font-size:14px;border-top:1px solid #2c343d;margin-top:6px}
.pgdot{width:8px;height:8px;border-radius:50%;background:#2fb35a;flex:none}
.pgdot.down{background:#d9443a}
.pgerr{display:block;padding:10px 14px;color:#93a0ad;font-size:14px}
.pghd{display:block;padding:8px 14px 4px;font-size:11px;font-weight:700;letter-spacing:1px;text-transform:uppercase;color:#93a0ad}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin-left:auto}
.chip{display:inline-flex;align-items:center;gap:6px;height:28px;padding:0 10px;border-radius:14px;background:#1f252c;
border:1px solid #3a4654;color:#e8ecf0;font-size:12px;font-weight:700;text-decoration:none;white-space:nowrap}
.chip i{width:8px;height:8px;border-radius:50%;background:#93a0ad}
.chip span{color:#93a0ad;font-weight:400}
.chip.green{border-color:#2fb35a}.chip.green i{background:#2fb35a}
.chip.amber{border-color:#e0a020}.chip.amber i{background:#e0a020}
.chip.red{border-color:#d9443a}.chip.red i{background:#d9443a}
#meta{color:#93a0ad;font-size:13px}
.updb{font-size:12px;font-weight:700;color:#2a1d00;background:#e0a020;border-radius:10px;padding:3px 9px;text-decoration:none}
@media(max-width:600px){.chips{margin-left:0}}
"""

BAR_JS = r"""<script>
(function(){
const V = window.SH_VIEW || null;
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const SHORT = {'dump1090-fa':'1090', 'dump978-fa':'978', 'ais-catcher':'AIS'};
const rate = n => n >= 1000 ? (n / 1000).toFixed(1) + 'k/min' : n + '/min';
window.shBar = function(j) {
  const m = document.getElementById('meta'); if (m) m.textContent = j.host + ' · ' + j.time;
  const ub = document.getElementById('updb'); ub.hidden = !j.update; if (j.update) ub.textContent = 'Update ' + j.update;
  document.getElementById('chips').innerHTML = j.dongles.map(d =>
    `<a class="chip ${esc(d.state)}" href="/status#r-${esc(d.serial)}" title="${esc(d.name + ' · ' + d.band + ': ' + d.label)}"><i></i>${esc(SHORT[d.service] || d.name)}<span>${d.state === 'red' ? 'unplugged' : d.state === 'amber' ? 'quiet' : rate(d.per_min)}</span></a>`).join('');
};
async function poll() {
  try { const r = await fetch('/status.json', {cache:'no-store'}); window.shBar(await r.json()); } catch (e) {}
}
if (!window.SH_OWN_STATUS) { poll(); setInterval(poll, 5000); }
const btn = document.getElementById('pgbtn'), menu = document.getElementById('pgmenu');
let loaded = false;
async function fill() {
  try {
    const j = await (await fetch('/home.json', {cache:'no-store'})).json();
    const item = p => `<a role="menuitem" href="/view/${esc(p.id)}"${V && V.id === p.id ? ' class="sel" aria-current="page"' : ''}><i class="pgdot${p.up ? '' : ' down'}"></i>${esc(p.title)}</a>`;
    menu.innerHTML = [['air', 'Aircraft'], ['sea', 'Ships'], ['all', 'Other']].map(([k, label]) => {
        const xs = j.pages.filter(p => p.wrap && (p.kind || 'all') === k);
        return xs.length ? `<span class="pghd">${label}</span>` + xs.map(item).join('') : '';
      }).join('')
      + (V ? `<a role="menuitem" class="ext" href="${esc(V.url)}" target="_blank" rel="noopener">Open this page on its own &#8599;</a>` : '');
    loaded = true;
  } catch (e) { menu.innerHTML = '<span class="pgerr">Could not load the list of pages</span>'; }
}
function show(open) { menu.hidden = !open; btn.setAttribute('aria-expanded', open); if (open && !loaded) fill(); }
btn.addEventListener('click', e => { e.stopPropagation(); show(menu.hidden); });
document.addEventListener('click', e => { if (!menu.hidden && !menu.contains(e.target)) show(false); });
document.addEventListener('keydown', e => { if (e.key === 'Escape') show(false); });
})();
</script>"""


def bar(cur, view_title=None):
    def link(href, label, key):
        extra = ' cur" aria-current="page' if cur == key else ''
        return '<a class="nav%s" href="%s">%s</a>' % (extra, href, label)
    pages = (html.escape(view_title) if view_title else "Pages") + " &#9662;"
    return ('<header class="bar"><a class="brand" href="/"><img src="/favicon.svg" alt="">SkyHarbor '
            '<span class="ver">%s</span></a><a class="updb" id="updb" href="/status#updates" hidden>Update</a>'
            '<nav class="navs" aria-label="SkyHarbor">' % VERSION
            + link("/", "Map", "map") + link("/status", "Status", "status")
            + '<span class="pg"><button type="button" class="nav%s" id="pgbtn" aria-haspopup="true" '
              'aria-expanded="false">%s</button><span class="pgmenu" id="pgmenu" role="menu" hidden></span>'
              '</span></nav><span class="chips" id="chips" aria-label="Radios"></span><span id="meta"></span>'
              '</header>' % (" cur" if view_title else "", pages))


def page(template, cur, view_title=None, **extra):
    out = (template.replace("__BAR_CSS__", BAR_CSS).replace("__BAR__", bar(cur, view_title))
           .replace("__BAR_JS__", BAR_JS).replace("__VERSION__", VERSION))
    for k, v in extra.items():
        out = out.replace(k, v)
    return out


# ---------------------------------------------------------------- restart ------
# Restart buttons. The page runs as an unprivileged user, so it can't restart anything
# itself: it drops a file named after the service into RESTART_DIR, and a small root
# service (skyharbor-restart, set up by --setup) restarts only the services listed here.
RESTARTABLE = {
    "dump1090-fa": (["dump1090-fa"], "dump1090-fa, the 1090 MHz decoder"),
    "dump978-fa": (["dump978-fa"], "dump978-fa, the 978 MHz UAT decoder"),
    "ais-catcher": (["ais-catcher"], "AIS-catcher (ships, and its sharing to aiscatcher.org, AIShub and aprs.fi)"),
    "fr24feed": (["fr24feed"], "the Flightradar24 feeder (fr24feed)"),
    "piaware": (["piaware"], "the FlightAware feeder (piaware)"),
    "adsbexchange": (["adsbexchange-feed", "adsbexchange-mlat"], "the ADS-B Exchange feeder"),
    "rbfeeder": (["rbfeeder"], "the AirNav Radar feeder (rbfeeder)"),
    "sxfeeder": (["sxfeeder"], "the ShipXplorer feeder (sxfeeder)"),
    "pfclient": (["pfclient"], "the Plane Finder feeder (pfclient)"),
    "opensky": (["opensky-feeder"], "the OpenSky Network feeder"),
}
RUN_DIR = os.environ.get("RUNTIME_DIRECTORY", "/run/sdr-status").split(":")[0]
RESTART_DIR = os.path.join(RUN_DIR, "restart")
HELPER_PATH_UNIT = "/etc/systemd/system/skyharbor-restart.path"
RESTART_GAP = 30          # seconds between restarts of the same service
_last_restart = {}


def restart_ready():
    return os.path.exists(HELPER_PATH_UNIT) and os.path.isdir(RESTART_DIR) and os.access(RESTART_DIR, os.W_OK)


def restart_labels():
    return {k: v[1] for k, v in RESTARTABLE.items()} if restart_ready() else {}


def request_restart(key):
    """Returns (http status, message)."""
    if key not in RESTARTABLE:
        return 400, "Unknown service"
    if not restart_ready():
        return 503, "Restart buttons aren't set up on this Pi yet"
    now = time.time()
    with lock:
        wait = RESTART_GAP - (now - _last_restart.get(key, 0))
        if wait > 0:
            return 429, "Restarted moments ago; try again in %d s" % (wait + 1)
        _last_restart[key] = now
    try:
        open(os.path.join(RESTART_DIR, key), "w").close()
    except OSError:
        return 503, "Couldn't pass the request on"
    return 200, "Restart requested"


def restart_helper():
    """Runs as root from skyharbor-restart.service: restarts each requested service."""
    try:
        fd = os.open(os.path.join("/run/sdr-status", "restart"), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return
    try:
        names = os.listdir(fd)
        for n in names:
            try:
                os.unlink(n, dir_fd=fd)
            except OSError:
                pass
    finally:
        os.close(fd)
    for n in sorted(set(names)):
        if n == UPDATE_REQUEST:
            try:
                install_update()
            except Exception as e:      # never leave the helper half-done without saying why
                print("update failed: %r" % e)
            continue
        if n not in RESTARTABLE:
            print("ignored request for %r" % n)
            continue
        for unit in RESTARTABLE[n][0]:
            r = subprocess.run(["systemctl", "restart", unit + ".service"], capture_output=True, text=True, timeout=120)
            print("restart %s: %s" % (unit, "ok" if r.returncode == 0 else (r.stderr.strip() or "failed")))


# ---------------------------------------------------------------- watchdog -----
# Runs as root once a minute from skyharbor-watchdog.timer (set up by --setup).
# If a radio's USB device disappears it power-cycles the Pi's USB ports and restarts
# the decoders; if a decoder stops while its radio is plugged in it restarts it.
# Every event is written to WATCHDOG_LOG with the Pi's power flag and temperature,
# and can be sent to a phone through ntfy (see WATCHDOG_CONF).
WATCHDOG_CONF = "/etc/skyharbor-watchdog.conf"
WATCHDOG_LOG = "/var/log/skyharbor-watchdog.log"
WATCHDOG_DIR = "/var/lib/skyharbor-watchdog"
WATCHDOG_STATE = os.path.join(WATCHDOG_DIR, "state.json")
WATCHDOG_STATUS = os.path.join(WATCHDOG_DIR, "status.json")   # readable by the status page
WATCHDOG_DEFAULTS = {
    "ENABLED": "1",            # 0 turns the watchdog off (it still runs, but does nothing)
    "POWER_CYCLE": "1",        # power-cycle USB when a radio disappears
    "RESTART_SERVICES": "1",   # restart a decoder that stopped while its radio is plugged in
    "MISSING_CHECKS": "2",     # checks (minutes) a radio must be gone before acting
    "POWER_OFF_SECONDS": "20",  # how long USB power stays off
    "CYCLE_GAP_MINUTES": "10",  # at least this long between power cycles
    "MAX_CYCLES": "3",         # then stop cycling and just alert, until every radio is back
    "NO_DATA_MINUTES_1090": "15",  # 1090 plugged in but silent this long: restart dump1090-fa (0 = off)
    "NTFY_SERVER": "https://ntfy.sh",
    "NTFY_TOPIC": "",          # empty = no phone alerts
    "NTFY_TOKEN": "",          # only for a private ntfy server that needs one
}
WATCHDOG_CONF_TEXT = """# SkyHarbor watchdog settings. Changes take effect at the next check (within a minute).
# The watchdog checks the radios once a minute. If one disappears from USB it turns the
# Pi's USB power off and on again and restarts the decoders. Every event goes to
# /var/log/skyharbor-watchdog.log and to the Watchdog section of the Status page.

ENABLED=1
POWER_CYCLE=1
RESTART_SERVICES=1
MISSING_CHECKS=2
POWER_OFF_SECONDS=20
CYCLE_GAP_MINUTES=10
MAX_CYCLES=3
NO_DATA_MINUTES_1090=15

# Phone alerts with ntfy (free): install the ntfy app, subscribe to a topic name that
# nobody could guess (for example skyharbor-yourcall-x7k2q9), and put it here.
NTFY_SERVER=https://ntfy.sh
NTFY_TOPIC=
NTFY_TOKEN=
"""
WATCHDOG_RESTART_GAP = 300        # seconds between restarts of the same decoder
WATCHDOG_NODATA_GAP = 1800        # seconds between no-data restarts of dump1090-fa


def wd_conf():
    c = dict(WATCHDOG_DEFAULTS)
    try:
        with open(WATCHDOG_CONF) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    c[k.strip()] = v.strip().strip("'\"")
    except OSError:
        pass
    return c


def _num(c, key):
    try:
        return int(float(c.get(key, "")))
    except ValueError:
        return int(WATCHDOG_DEFAULTS[key])


def pi_health():
    """The Pi's power/throttle flags and CPU temperature, for the log."""
    out = {}
    try:
        r = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=5)
        out["throttled"] = r.stdout.strip().split("=")[-1] or "?"
    except (OSError, subprocess.SubprocessError):
        out["throttled"] = "?"
    t = read("/sys/class/thermal/thermal_zone0/temp")
    out["temp_c"] = round(int(t) / 1000, 1) if t.isdigit() else None
    return out


def wd_log(event, text, health):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    hp = "power flag %s, %s C" % (health.get("throttled"), health.get("temp_c"))
    line = "%s | %s | %s | %s" % (stamp, event, text, hp)
    print(line)
    try:
        with open(WATCHDOG_LOG, "a") as f:
            f.write(line + "\n")
        os.chmod(WATCHDOG_LOG, 0o644)
        if os.path.getsize(WATCHDOG_LOG) > 1000000:     # keep the newest half
            with open(WATCHDOG_LOG) as f:
                lines = f.readlines()
            with open(WATCHDOG_LOG, "w") as f:
                f.writelines(lines[len(lines) // 2:])
    except OSError:
        pass


def wd_alert(c, title, text, urgent=False):
    topic = c.get("NTFY_TOPIC", "")
    if not topic:
        return
    url = c.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/") + "/" + urllib.parse.quote(topic)
    headers = {"Title": "SkyHarbor %s: %s" % (socket.gethostname(), title),
               "Priority": "high" if urgent else "default",
               "Tags": "warning" if urgent else "white_check_mark",
               "User-Agent": USER_AGENT}
    if c.get("NTFY_TOKEN"):
        headers["Authorization"] = "Bearer " + c["NTFY_TOKEN"]
    try:
        req = urllib.request.Request(url, data=text.encode(), headers=headers, method="POST")
        urllib.request.urlopen(req, timeout=10).close()
    except (OSError, ValueError) as e:
        print("ntfy alert not sent: %r" % e)


def _model():
    return read("/proc/device-tree/model").rstrip("\x00")


def usb_power_cycle(c, hubs):
    """Turn USB power off and on. Returns a short description of what was done."""
    off = max(5, min(_num(c, "POWER_OFF_SECONDS"), 120))
    model = _model()
    hubs = set(hubs)
    if any(m in model for m in ("Pi 4", "Pi 400", "Compute Module 4")):
        hubs |= {"1-1", "2"}     # Pi 4: VBUS only goes off with both the USB 2 and USB 3 hub off
    if not hubs:
        hubs = {"1-1"}
    if shutil.which("uhubctl"):
        order = sorted(hubs, key=lambda h: (h != "2", h))      # USB 3 side off first, on last
        try:
            for h in reversed(order):
                subprocess.run(["uhubctl", "-l", h, "-a", "off"], capture_output=True, timeout=30)
            time.sleep(off)
        finally:                                               # never leave the ports off
            for h in order:
                subprocess.run(["uhubctl", "-l", h, "-a", "on"], capture_output=True, timeout=30)
        return "USB power off %d s (hubs %s)" % (off, ", ".join(order))
    # No uhubctl: make the hub drop and re-find its devices. Not a true power cut.
    done = []
    for h in sorted(hubs):
        p = "/sys/bus/usb/devices/%s/authorized" % h
        if os.path.exists(p):
            try:
                with open(p, "w") as f:
                    f.write("0")
                time.sleep(3)
            finally:
                with open(p, "w") as f:
                    f.write("1")
            done.append(h)
    return "USB hub reset %s (uhubctl not installed, so no power cut)" % (", ".join(done) or "none")


def _svc_state(unit):
    try:
        r = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=15)
        return r.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _svc_enabled(unit):
    try:
        r = subprocess.run(["systemctl", "is-enabled", unit], capture_output=True, text=True, timeout=15)
        return r.stdout.strip() in ("enabled", "enabled-runtime", "static", "alias")
    except (OSError, subprocess.SubprocessError):
        return False


def _restart(unit):
    r = subprocess.run(["systemctl", "restart", unit], capture_output=True, text=True, timeout=120)
    return "ok" if r.returncode == 0 else (r.stderr.strip()[-200:] or "failed")


def _page_cards():
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/status.json" % PORT, timeout=5) as r:
            return {d["serial"]: d for d in json.load(r).get("dongles", [])}
    except (OSError, ValueError, KeyError):
        return {}


def watchdog():
    """One check (run once a minute as root by skyharbor-watchdog.timer)."""
    if os.geteuid() != 0:
        raise SystemExit("Run it as root.")
    c = wd_conf()
    os.makedirs(WATCHDOG_DIR, exist_ok=True)
    os.chmod(WATCHDOG_DIR, 0o755)
    try:
        with open(WATCHDOG_STATE) as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    st.setdefault("missing", {})      # serial -> {"since": t, "checks": n, "alerted": bool}
    st.setdefault("ports", {})        # serial -> last USB port seen
    st.setdefault("restarts", {})     # unit -> time of last restart
    st.setdefault("cycles", 0)
    st.setdefault("last_cycle", 0)
    st.setdefault("gave_up", False)
    now = time.time()
    enabled = c.get("ENABLED", "1") == "1"
    health = None

    def hl():
        nonlocal health
        if health is None:
            health = pi_health()
        return health

    def label(d):
        return "%s %s (%s)" % (d.get("name", "radio"), d.get("band", ""), d["serial"])

    usb = usb_dongles()
    if enabled:
        for d in DONGLES:
            s = d["serial"]
            if s in usb:
                st["ports"][s] = usb[s]["usb_port"]
                m = st["missing"].pop(s, None)
                if m and m.get("alerted"):
                    mins = max(1, round((now - m["since"]) / 60))
                    wd_log("BACK", "%s is back on %s after %d min" % (label(d), usb[s]["usb_port"], mins), hl())
                    wd_alert(c, "%s radio back" % d.get("name", "radio"),
                             "%s is back on USB port %s after %d min." % (label(d), usb[s]["usb_port"], mins))
            else:
                m = st["missing"].setdefault(s, {"since": now, "checks": 0, "alerted": False})
                m["checks"] += 1

        need = max(1, _num(c, "MISSING_CHECKS"))
        down = [d for d in DONGLES if st["missing"].get(d["serial"], {}).get("checks", 0) >= need]
        for d in down:
            m = st["missing"][d["serial"]]
            if not m["alerted"]:
                m["alerted"] = True
                where = st["ports"].get(d["serial"], "unknown port")
                wd_log("DROPPED", "%s is gone from USB (last seen on %s)" % (label(d), where), hl())
                wd_alert(c, "%s radio dropped" % d.get("name", "radio"),
                         "%s is gone from USB (last on port %s). Power flag %s, %s C."
                         % (label(d), where, hl()["throttled"], hl()["temp_c"]), urgent=True)

        if not down:
            if st["cycles"] or st["gave_up"]:
                st["cycles"], st["gave_up"] = 0, False
        elif c.get("POWER_CYCLE", "1") == "1":
            gap = _num(c, "CYCLE_GAP_MINUTES") * 60
            if st["cycles"] < _num(c, "MAX_CYCLES"):
                if now - st["last_cycle"] >= gap:
                    hubs = {st["ports"][d["serial"]].rsplit(".", 1)[0]
                            for d in down if "." in st["ports"].get(d["serial"], "")}
                    names = ", ".join(d.get("name", d["serial"]) for d in down)
                    st["cycles"] += 1
                    st["last_cycle"] = now
                    how = usb_power_cycle(c, hubs)
                    time.sleep(15)
                    usb = usb_dongles()
                    back = [d for d in down if d["serial"] in usb]
                    wd_log("POWER CYCLE", "try %d for %s: %s; back: %s" % (
                        st["cycles"], names, how, ", ".join(d.get("name", "") for d in back) or "none"), hl())
                    # Every radio lost power, so every decoder with a radio restarts.
                    for d in DONGLES:
                        if d["serial"] in usb and d.get("service"):
                            res = _restart(d["service"])
                            st["restarts"][d["service"]] = time.time()
                            wd_log("RESTART", "%s after the power cycle: %s" % (d["service"], res), hl())
            elif not st["gave_up"]:
                st["gave_up"] = True
                names = ", ".join(label(d) for d in down)
                wd_log("GAVE UP", "%s still gone after %d power cycles; needs a hands-on check "
                       "(stick, cable, connector, or USB power)" % (names, st["cycles"]), hl())
                wd_alert(c, "radio still down", "%s is still gone after %d USB power cycles. "
                         "It needs a hands-on check." % (names, st["cycles"]), urgent=True)

        if c.get("RESTART_SERVICES", "1") == "1":
            cards = None
            for d in DONGLES:
                unit = d.get("service")
                if not unit or d["serial"] not in usb or not _svc_enabled(unit):
                    continue
                if now - st["restarts"].get(unit, 0) < WATCHDOG_RESTART_GAP:
                    continue
                state = _svc_state(unit)
                if state in ("inactive", "failed"):
                    res = _restart(unit)
                    st["restarts"][unit] = time.time()
                    wd_log("RESTART", "%s was %s with its radio plugged in: %s" % (unit, state, res), hl())
                    continue
                limit = _num(c, "NO_DATA_MINUTES_1090") * 60
                if unit == "dump1090-fa" and limit > 0 and state == "active":
                    if cards is None:
                        cards = _page_cards()
                    card = cards.get(d["serial"])
                    age = card.get("last_age") if card else None
                    if age is not None and age >= limit and now - st["restarts"].get(unit + ":nodata", 0) >= WATCHDOG_NODATA_GAP:
                        res = _restart(unit)
                        st["restarts"][unit] = st["restarts"][unit + ":nodata"] = time.time()
                        wd_log("RESTART", "%s heard nothing for %d min with its radio plugged in: %s"
                               % (unit, age // 60, res), hl())

    with open(WATCHDOG_STATE + ".new", "w") as f:
        json.dump(st, f)
    os.replace(WATCHDOG_STATE + ".new", WATCHDOG_STATE)
    summary = {"enabled": enabled, "last_run": time.time(), "alerts": bool(c.get("NTFY_TOPIC")),
               "power_cycle": c.get("POWER_CYCLE", "1") == "1", "uhubctl": bool(shutil.which("uhubctl")),
               "missing": sorted(s for s, m in st["missing"].items() if m.get("alerted")),
               "cycles": st["cycles"], "gave_up": st["gave_up"]}
    with open(WATCHDOG_STATUS + ".new", "w") as f:
        json.dump(summary, f)
    os.chmod(WATCHDOG_STATUS + ".new", 0o644)
    os.replace(WATCHDOG_STATUS + ".new", WATCHDOG_STATUS)


def watchdog_info():
    """For the status page (runs unprivileged): the watchdog's summary and newest events."""
    try:
        with open(WATCHDOG_STATUS) as f:
            info = json.load(f)
        info["installed"] = True
        info["last_ago"] = round(time.time() - info.get("last_run", 0))
    except (OSError, ValueError):
        info = {"installed": False}
    events = []
    try:
        with open(WATCHDOG_LOG, "rb") as f:
            f.seek(0, 2)
            start = max(0, f.tell() - 8000)
            f.seek(start)
            lines = f.read().decode("utf-8", "replace").splitlines()
            if start:
                lines = lines[1:]          # the first line may be cut in half
        for line in reversed(lines[-8:]):
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 3:
                events.append({"time": parts[0], "event": parts[1], "text": parts[2],
                               "health": parts[3] if len(parts) > 3 else ""})
    except OSError:
        pass
    info["events"] = events
    return info


SETUP_FILES = {
    "/etc/systemd/system/skyharbor-restart.service": """[Unit]
Description=SkyHarbor restart buttons (restarts only the SkyHarbor feeder services)

[Service]
Type=oneshot
TimeoutStartSec=300
ExecStart=/usr/bin/python3 /opt/sdr-status/sdr_status.py --restart-helper
""",
    HELPER_PATH_UNIT: """[Unit]
Description=Watch for SkyHarbor restart button presses

[Path]
DirectoryNotEmpty=/run/sdr-status/restart
Unit=skyharbor-restart.service

[Install]
WantedBy=multi-user.target
""",
    "/etc/systemd/system/sdr-status.service.d/runtime.conf": """[Service]
# /run/sdr-status/restart: where the restart and update buttons leave their requests
RuntimeDirectory=sdr-status
RuntimeDirectoryMode=0755
# /var/lib/sdr-status: SkyHarbor's settings (automatic updates on or off)
StateDirectory=sdr-status
""",
    # Watchdog: checks the radios once a minute (see watchdog() above).
    "/etc/systemd/system/skyharbor-watchdog.service": """[Unit]
Description=SkyHarbor watchdog (power-cycles USB and restarts decoders when a radio drops)
After=sdr-status.service

[Service]
Type=oneshot
TimeoutStartSec=300
ExecStart=/usr/bin/python3 /opt/sdr-status/sdr_status.py --watchdog
""",
    "/etc/systemd/system/skyharbor-watchdog.timer": """[Unit]
Description=Run the SkyHarbor watchdog every minute

[Timer]
OnBootSec=2min
OnUnitInactiveSec=60s
AccuracySec=5s

[Install]
WantedBy=timers.target
""",
    # Keep the system log across reboots, so what happened before a reboot can still be read.
    "/etc/systemd/journald.conf.d/skyharbor-persistent.conf": "[Journal]\nStorage=persistent\nSystemMaxUse=200M\n",
    # Hardware watchdog: the Pi reboots itself if it locks up completely (after the next reboot).
    "/etc/systemd/system.conf.d/skyharbor-hw-watchdog.conf": "[Manager]\nRuntimeWatchdogSec=15s\n",
    # Stop Linux's TV-tuner driver grabbing the radios at boot (takes effect after a reboot).
    "/etc/modprobe.d/skyharbor-rtl-blacklist.conf": """blacklist dvb_usb_rtl28xxu
blacklist rtl2832
blacklist rtl2830
blacklist rtl2832_sdr
""",
}


def setup():
    """sudo python3 sdr_status.py --setup : sets up the Restart and Update buttons (run by the installer)."""
    if os.geteuid() != 0:
        raise SystemExit("Run it as root:  sudo python3 /opt/sdr-status/sdr_status.py --setup")
    files = dict(SETUP_FILES)
    try:
        import grp
        grp.getgrnam("aiscatcher")
        files["/etc/systemd/system/sdr-status.service.d/ais-read.conf"] = "[Service]\nSupplementaryGroups=aiscatcher\n"
    except (ImportError, KeyError):
        pass
    for path, text in files.items():
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        print("wrote", path)
    # http://<pi>/ now opens the map: update SkyHarbor's own redirect page if it's there.
    idx = "/var/www/html/index.html"
    try:
        with open(idx) as f:
            text = f.read()
        if "SkyHarbor" in text and ":8095/home" in text:
            with open(idx, "w") as f:
                f.write(text.replace(":8095/home", ":8095/"))
            print("updated", idx)
    except OSError:
        pass
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "--now", "skyharbor-restart.path"], check=True)
    # Watchdog settings: written once, never overwritten (they hold your ntfy topic).
    if not os.path.exists(WATCHDOG_CONF):
        with open(WATCHDOG_CONF, "w") as f:
            f.write(WATCHDOG_CONF_TEXT)
        print("wrote", WATCHDOG_CONF)
    os.chmod(WATCHDOG_CONF, 0o600)
    os.makedirs(WATCHDOG_DIR, exist_ok=True)
    os.chmod(WATCHDOG_DIR, 0o755)
    subprocess.run(["systemctl", "enable", "--now", "skyharbor-watchdog.timer"], check=False)
    subprocess.run(["systemctl", "restart", "systemd-journald"], check=False)
    # uhubctl switches USB power; install it in the background so setup doesn't wait on apt.
    if not shutil.which("uhubctl"):
        subprocess.run(["systemd-run", "--no-block", "--unit", "skyharbor-uhubctl-install",
                        "/usr/bin/env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "-y", "install", "uhubctl"],
                       capture_output=True, check=False)
        print("installing uhubctl in the background")
    print("SkyHarbor setup done. Now run:  systemctl restart sdr-status")


# ---------------------------------------------------------------- updates ------
# SkyHarbor checks GitHub for a newer sdr_status.py twice a day (and on "Check now").
# Installing is done by the root helper above: it downloads the new file, checks it,
# keeps the old one as sdr_status.py.bak, restarts the page and puts the old file back
# if the new one doesn't come up. Only SkyHarbor's own page is updated, never the feeders.
RAW_BASE = "https://raw.githubusercontent.com/WA7JH/pi-skyharbor-feeder/"
LATEST_COMMIT = "https://api.github.com/repos/WA7JH/pi-skyharbor-feeder/commits/main"
UPDATE_REQUEST = "skyharbor-update"
INSTALLED_FILE = "/opt/sdr-status/sdr_status.py"
CHECK_EVERY = 12 * 3600
STATE_DIR = os.environ.get("STATE_DIRECTORY", "").split(":")[0] or CACHE_DIR
SETTINGS_FILE = os.path.join(STATE_DIR, "settings.json")
_upd = {"latest": None, "notes": "", "checked": 0.0, "error": "", "requested": 0.0}


def vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or "")[:3])


def load_settings():
    try:
        with open(SETTINGS_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_settings(data):
    tmp = SETTINGS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, SETTINGS_FILE)


def _fetch_head(url, limit):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Range": "bytes=0-%d" % (limit - 1)})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read(limit).decode("utf-8", "replace")


def update_src():
    """Where to read the newest files. Asks GitHub for the newest commit and reads the files
    at that commit, which GitHub's file cache can't serve stale; falls back to main."""
    try:
        req = urllib.request.Request(LATEST_COMMIT, headers={"User-Agent": USER_AGENT,
                                                             "Accept": "application/vnd.github.sha"})
        with urllib.request.urlopen(req, timeout=15) as r:
            sha = r.read(100).decode().strip()
        if re.fullmatch(r"[0-9a-f]{40}", sha):
            return RAW_BASE + sha + "/"
    except (urllib.error.URLError, OSError, ValueError):
        pass
    return RAW_BASE + "main/"


def update_available():
    return bool(_upd["latest"]) and vtuple(_upd["latest"]) > vtuple(VERSION)


def check_updates():
    try:
        src = update_src()
        m = re.search(r'^VERSION = "([0-9.]+)"', _fetch_head(src + "sdr_status.py", 8192), re.M)
        if not m:
            raise ValueError("no version found")
        latest, notes = m.group(1), ""
        try:
            sec = re.search(r"^## (\S+)[^\n]*\n(.*?)(?=^## |\Z)", _fetch_head(src + "CHANGELOG.md", 20000), re.M | re.S)
            if sec and sec.group(1) == latest:
                notes = re.sub(r"\*\*|`", "", sec.group(2).strip()).replace("\n- ", "\n• ")
                notes = re.sub(r"^- ", "• ", notes)[:4000]
        except (urllib.error.URLError, OSError, ValueError):
            pass
        with lock:
            _upd.update(latest=latest, notes=notes, checked=time.time(), error="")
    except (urllib.error.URLError, OSError, ValueError) as e:
        with lock:
            _upd.update(checked=time.time(), error="Couldn't reach GitHub (%s)" % e.__class__.__name__)
    if update_available() and load_settings().get("auto_update"):
        request_update()


def update_loop():
    time.sleep(120)
    while True:
        check_updates()
        time.sleep(CHECK_EVERY)


def request_update():
    if not update_available():
        return 409, "SkyHarbor is already up to date"
    if not restart_ready():
        return 503, "Updating from the page isn't set up on this Pi yet"
    with lock:
        if time.time() - _upd["requested"] < 180:
            return 429, "An update is already under way"
        _upd["requested"] = time.time()
    try:
        open(os.path.join(RESTART_DIR, UPDATE_REQUEST), "w").close()
    except OSError:
        return 503, "Couldn't pass the request on"
    return 200, "Updating to %s. SkyHarbor restarts and is back in about a minute." % _upd["latest"]


def update_info():
    with lock:
        u = dict(_upd)
    return {"current": VERSION, "latest": u["latest"], "available": update_available(), "notes": u["notes"],
            "checked_ago": int(time.time() - u["checked"]) if u["checked"] else None, "error": u["error"],
            "auto": bool(load_settings().get("auto_update")), "can_update": restart_ready(),
            "updating": time.time() - u["requested"] < 180}


def install_update():
    """Root helper: replace sdr_status.py with the newest from GitHub, roll back if it fails."""
    req = urllib.request.Request(update_src() + "sdr_status.py", headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as r:
        text = r.read(5000000).decode("utf-8")
    m = re.search(r'^VERSION = "([0-9.]+)"', text, re.M)
    if not m or vtuple(m.group(1)) <= vtuple(VERSION):
        print("update: nothing newer on GitHub")
        return
    compile(text, INSTALLED_FILE, "exec")          # refuses a damaged download (raises SyntaxError)
    new, bak = INSTALLED_FILE + ".new", INSTALLED_FILE + ".bak"
    with open(new, "w") as f:
        f.write(text)
    os.chmod(new, 0o644)
    shutil.copy2(INSTALLED_FILE, bak)
    os.replace(new, INSTALLED_FILE)
    print("update: installed %s (was %s)" % (m.group(1), VERSION))
    r = subprocess.run(["/usr/bin/python3", INSTALLED_FILE, "--setup"], capture_output=True, text=True, timeout=120)
    print("update: setup", "ok" if r.returncode == 0 else r.stderr.strip()[-500:])
    subprocess.run(["systemctl", "restart", "sdr-status"], timeout=60)
    ok = False
    for _ in range(20):
        time.sleep(3)
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/status.json" % PORT, timeout=3) as r:
                ok = json.load(r).get("version") == m.group(1)
        except (OSError, ValueError):
            ok = False
        if ok:
            break
    if ok:
        print("update: SkyHarbor %s is running" % m.group(1))
        return
    print("update: %s didn't start, putting %s back" % (m.group(1), VERSION))
    shutil.copy2(bak, INSTALLED_FILE)
    subprocess.run(["systemctl", "restart", "sdr-status"], timeout=60)


# ---------------------------------------------------------------- home --------
# Every page and data port a SkyHarbor Pi can offer. Each is checked live. An item
# is listed when its software is installed (the "installed" file exists) or when it
# answers; listed items that don't answer get a red dot.
PAGES = [
    {"id": "status", "title": "SkyHarbor status", "desc": "Which radio is which, live message counts",
     "port": 8095, "path": "/status", "self": True, "kind": "all"},
    {"id": "map", "title": "SkyHarbor map", "desc": "Aircraft (1090 and UAT) and ships on one map",
     "port": 8095, "path": "/", "self": True, "kind": "all"},
    {"id": "skyaware", "title": "SkyAware 1090", "desc": "FlightAware's aircraft map for 1090 MHz",
     "port": 80, "path": "/skyaware/", "installed": "/etc/default/dump1090-fa", "kind": "air"},
    {"id": "skyaware978", "title": "SkyAware 978 (UAT)", "desc": "FlightAware's aircraft map for 978 MHz",
     "port": 80, "path": "/skyaware978/", "installed": "/etc/default/dump978-fa", "kind": "air"},
    {"id": "tar1090", "title": "ADS-B Exchange map", "desc": "tar1090 aircraft map",
     "port": 80, "path": "/adsbx/", "installed": None, "kind": "air"},
    {"id": "fr24", "title": "Flightradar24 feeder", "desc": "fr24feed status and settings",
     "port": 8754, "path": "/", "installed": "/etc/fr24feed.ini", "kind": "air"},
    {"id": "planefinder", "title": "Plane Finder client", "desc": "Plane Finder's live map, statistics and settings",
     "port": 30053, "path": "/", "installed": "/etc/pfclient-config.json", "kind": "air"},
    {"id": "ais", "title": "AIS-catcher ships", "desc": "Ship map, vessel list and statistics",
     "port": 8100, "path": "/", "installed": "/etc/AIS-catcher/config.json", "kind": "sea"},
]
FEEDS = [
    {"title": "Aircraft, BaseStation / SBS", "port": 30003, "use": "Studio, Virtual Radar Server, PlanePlotter",
     "installed": "/etc/default/dump1090-fa", "kind": "air"},
    {"title": "Aircraft, Beast binary", "port": 30005, "use": "other ADS-B decoders and feeders",
     "installed": "/etc/default/dump1090-fa", "kind": "air"},
    {"title": "UAT 978, raw", "port": 30978, "use": "FR24 UAT feeder, ADS-B Exchange",
     "installed": "/etc/default/dump978-fa", "kind": "air"},
    {"title": "UAT 978, JSON", "port": 30979, "use": "apps that read dump978 JSON",
     "installed": "/etc/default/dump978-fa", "kind": "air"},
    {"title": "Ships, NMEA", "port": 10110, "use": "Studio, OpenCPN, other chart plotters",
     "installed": "/etc/AIS-catcher/config.json", "kind": "sea"},
]
NETWORKS = [
    # Aircraft networks
    {"title": "FlightAware", "url": "https://www.flightaware.com/adsb/stats/", "proc": "piaware", "restart": "piaware",
     "installed": "/usr/bin/piaware", "kind": "air"},
    {"title": "Flightradar24", "url": "https://www.flightradar24.com/account/data-sharing", "proc": "fr24feed", "restart": "fr24feed",
     "installed": "/etc/fr24feed.ini", "kind": "air"},
    {"title": "ADS-B Exchange", "url": "https://www.adsbexchange.com/myip/", "proc": "feed-adsbx", "restart": "adsbexchange",
     "installed": "/etc/default/adsbexchange", "kind": "air"},
    {"title": "AirNav Radar", "url": "https://www.airnavradar.com/", "proc": "rbfeeder", "restart": "rbfeeder",
     "installed": "/etc/rbfeeder.ini", "kind": "air"},
    {"title": "Plane Finder", "url": "https://planefinder.net/account/receivers", "proc": "pfclient", "restart": "pfclient",
     "installed": "/etc/pfclient-config.json", "kind": "air"},
    {"title": "OpenSky Network", "url": "https://opensky-network.org/", "proc": "openskyd-dump1090", "restart": "opensky",
     "installed": "/lib/systemd/system/opensky-feeder.service", "kind": "air"},
    # Ship networks
    {"title": "aiscatcher.org", "url": "https://www.aiscatcher.org/", "proc": "AIS-catcher", "restart": "ais-catcher",
     "installed": "/etc/AIS-catcher/config.json", "kind": "sea"},
    # Set up as extra AIS-catcher outputs: listed when its settings mention them.
    {"title": "AIShub", "url": "https://www.aishub.net/", "proc": "AIS-catcher", "restart": "ais-catcher",
     "ais_output": "aishub.net", "kind": "sea"},
    {"title": "aprs.fi", "url": "https://aprs.fi/", "proc": "AIS-catcher", "restart": "ais-catcher",
     "ais_output": "aprs.fi", "kind": "sea"},
    # ShipXplorer's own feeder takes AIS-catcher's ships over a local UDP port and forwards them.
    {"title": "ShipXplorer", "url": "https://www.shipxplorer.com/", "proc": "sxfeeder", "restart": "sxfeeder",
     "installed": "/etc/sxfeeder.ini", "kind": "sea"},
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
            pages.append({"id": p["id"], "title": p["title"], "desc": p["desc"], "port": p["port"],
                          "path": p["path"], "up": up, "wrap": not p.get("self"), "kind": p.get("kind", "all")})
    feeds = []
    for f in FEEDS:
        up = results.get("f%d" % f["port"], False)
        if listed(f, up):
            feeds.append({"title": f["title"], "port": f["port"], "use": f["use"], "up": up, "kind": f.get("kind", "all")})
    nets = []
    for n in NETWORKS:
        up = n["proc"][:15] in procs   # /proc comm names are cut to 15 characters
        if listed(n, up):
            nets.append({"title": n["title"], "url": n["url"], "up": up, "restart": n.get("restart"),
                         "kind": n.get("kind", "all")})
    data = {"host": socket.gethostname(), "time": time.strftime("%H:%M:%S"), "version": VERSION,
            "pages": pages, "feeds": feeds, "networks": nets}
    _home_cache.update(t=now, data=data)
    return data


STATUS_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SkyHarbor status</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<style>
:root{--bg:#14181d;--card:#1f252c;--txt:#e8ecf0;--dim:#93a0ad;--link:#7cc4ff;
--green:#2fb35a;--amber:#e0a020;--red:#d9443a}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);
font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
__BAR_CSS__
h2{font-size:13px;text-transform:uppercase;letter-spacing:1px;color:var(--dim);margin:22px 16px 8px;font-weight:600}
#cards{padding:0 12px;display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(300px,1fr))}
.card{background:var(--card);border-radius:12px;overflow:hidden;border:2px solid transparent;scroll-margin-top:12px}
.card.green{border-color:var(--green)}.card.amber{border-color:var(--amber)}.card.red{border-color:var(--red)}
.card:target{box-shadow:0 0 0 3px #7cc4ff}
.state{padding:14px 16px;font-size:24px;font-weight:700;letter-spacing:.5px}
.green .state{background:var(--green);color:#06210f}
.amber .state{background:var(--amber);color:#2a1d00}
.red .state{background:var(--red);color:#fff}
.body{padding:12px 16px 16px}
.title{font-size:22px;font-weight:700}
.band{color:var(--dim);font-size:14px;margin-bottom:10px}
.big{font-size:40px;font-weight:700;line-height:1.1;font-variant-numeric:tabular-nums}
.unit{font-size:15px;color:var(--dim);font-weight:400}
.row{display:flex;justify-content:space-between;padding:6px 0;border-top:1px solid #2c343d;font-size:15px}
.row span:first-child{color:var(--dim)}
.mono{font-family:ui-monospace,Consolas,monospace}
.acts{display:flex;align-items:center;gap:12px;padding-top:12px;border-top:1px solid #2c343d}
.rs{background:#283038;color:var(--txt);border:1px solid #3a4654;border-radius:8px;padding:0 16px;min-height:40px;
font:600 14px system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;cursor:pointer}
.rs:hover{border-color:var(--link)}
.rs:disabled{opacity:.5;cursor:default}
.rsmsg{color:var(--dim);font-size:13px}
.pulse{animation:p 1s ease-out}
@keyframes p{from{background:#3a4a3a}to{background:transparent}}
#others{padding:10px 16px 0;color:var(--amber)}
.grid{padding:0 12px;display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(260px,1fr))}
a.tile{display:block;background:var(--card);border-radius:12px;padding:14px 16px;color:var(--txt);
text-decoration:none;border:2px solid transparent}
a.tile:hover{border-color:#3a4654}
a.tile.down{opacity:.55}
.t{font-size:18px;font-weight:700;display:flex;align-items:center;gap:8px}
.d{color:var(--dim);font-size:14px;margin-top:4px}
.u{color:var(--link);font-size:13px;margin-top:8px;font-family:ui-monospace,Consolas,monospace;word-break:break-all}
.dot{width:10px;height:10px;border-radius:50%;background:var(--green);flex:none}
.down .dot,.dot.down{background:var(--red)}
.list{margin:0 12px;background:var(--card);border-radius:12px;overflow:hidden}
.item{display:flex;align-items:center;gap:10px 14px;padding:11px 16px;border-top:1px solid #2c343d;font-size:15px;flex-wrap:wrap}
.item:first-child{border-top:none}
.item .grow{flex:1;min-width:150px}
.item .sub{color:var(--dim);font-size:13px}
.item .rs{min-height:36px;padding:0 12px}
.mlink{font-family:ui-monospace,Consolas,monospace;color:var(--link)}
.item a{color:var(--link);text-decoration:none;font-weight:600}
.btns{display:flex;gap:8px;flex-wrap:wrap}
.rs.primary{background:#2fc4a8;color:#06210f;border-color:#2fc4a8}
.dot.amber{background:var(--amber)}
.sw{display:flex;align-items:flex-start;gap:12px;cursor:pointer}
.sw input{width:20px;height:20px;margin:1px 0 0;accent-color:#2fc4a8;flex:none}
details.item{display:block}
details.item summary{cursor:pointer;color:var(--link);font-weight:600}
.notes-text{white-space:pre-wrap;color:var(--txt);font-size:14px;line-height:1.5;margin-top:8px}
.grp{font-size:15px;font-weight:700;color:var(--txt);margin:14px 16px 8px}
.grp:first-child{margin-top:4px}
.help{margin:16px;color:var(--dim);font-size:13px}
.help code{color:var(--txt)}
footer{padding:22px 16px 20px;color:var(--dim);font-size:12px}
#err{display:none;margin:12px;padding:12px;border-radius:8px;background:var(--red);color:#fff;font-weight:700}
</style></head><body>
__BAR__
<div id="err">Lost contact with the Pi - retrying...</div>
<h2>Radios</h2>
<main id="cards"></main>
<div id="others"></div>
<h2 id="watchdog">Watchdog</h2>
<div class="list" id="wd"></div>
<h2 id="pagesh">Pages on this Pi</h2>
<div id="pages"></div>
<h2 id="netsh">Your networks</h2>
<div id="nets"></div>
<h2 id="feedsh">Data for other apps</h2>
<div id="feeds"></div>
<h2 id="updates">Updates</h2>
<div class="list" id="upd"></div>
<p class="help" id="rshelp" hidden>The Restart and Update buttons need a one-time setup on the Pi. In a terminal run
<code>sudo python3 /opt/sdr-status/sdr_status.py --setup</code> then <code>sudo systemctl restart sdr-status</code>.</p>
<footer>Pi SkyHarbor Feeder · Imagined by WA7JH · Built by Claude</footer>
<script>window.SH_OWN_STATUS = true;</script>
__BAR_JS__
<script>
const prev = {}, rs = {};
let S = null, H = null, labels = {}, scrolled = false;
const host = location.hostname;
function esc(s){return String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function ago(a){if(a===null)return 'never';if(a<60)return a+' s ago';
 if(a<3600)return Math.floor(a/60)+' min ago';return Math.floor(a/3600)+' h ago'}
function url(p){return 'http://' + host + (p.port === 80 ? '' : ':' + p.port) + p.path}
function rsButton(svc){
 if(!svc || !labels[svc]) return '';
 const st = rs[svc] || {}, busy = st.until && Date.now() < st.until;
 return `<button type="button" class="rs" data-svc="${esc(svc)}"${busy?' disabled':''}>Restart</button><span class="rsmsg">${esc(st.msg||'')}</span>`;
}
function renderStatus(){
 const j = S; if(!j) return;
 labels = j.restartable || {};
 window.shBar(j);
 document.getElementById('rshelp').hidden = j.can_restart;
 document.getElementById('cards').innerHTML = j.dongles.map(d=>{
  let extra='';
  if(d.uplinks_per_min!==undefined) extra+=`<div class="row"><span>Ground stations (last min)</span><span>${d.uplinks_per_min} msgs</span></div><div class="row"><span>Aircraft msgs (last min)</span><span>${d.downlinks_per_min} msgs</span></div>`;
  if(d.aircraft!==undefined) extra+=`<div class="row"><span>Aircraft (with position)</span><span>${d.aircraft} (${d.with_pos})</span></div>`;
  const flash = prev[d.serial]!==undefined && d.per_10s>0 && d.last_age!==null && d.last_age<=2 ? ' pulse':'';
  const btn = rsButton(d.service);
  return `<section class="card ${d.state}" id="r-${esc(d.serial)}">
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
    ${btn ? `<div class="acts">${btn}</div>` : ''}
   </div></section>`}).join('');
 j.dongles.forEach(d=>prev[d.serial]=d.per_min);
 document.getElementById('others').innerHTML = j.others.length ? 'Other SDRs detected: ' + j.others.map(x=>`<span class="mono">${esc(x.serial)}</span> on USB ${esc(x.usb_port)}`).join(', ') : '';
 if(!scrolled && location.hash){ scrolled = true; const el = document.getElementById(location.hash.slice(1)); if(el) el.scrollIntoView(); }
}
function show(id, on){ document.getElementById(id).style.display = on ? '' : 'none'; }
const GROUPS = [['all', 'SkyHarbor'], ['air', 'Aircraft'], ['sea', 'Ships']];
function grouped(items, wrapClass, one){
 return GROUPS.map(([k, label]) => [label, items.filter(x => (x.kind || 'all') === k)]).filter(g => g[1].length)
  .map(([label, xs]) => `<h3 class="grp">${label}</h3><div class="${wrapClass}">${xs.map(one).join('')}</div>`).join('');
}
function renderHome(){
 const j = H; if(!j) return;
 const pages = j.pages.filter(p => p.id !== 'status');
 show('pagesh', pages.length); show('pages', pages.length);
 document.getElementById('pages').innerHTML = grouped(pages, 'grid', p => `<a class="tile${p.up?'':' down'}" href="${esc(p.wrap ? '/view/' + p.id : p.path)}">
   <div class="t"><span class="dot"></span>${esc(p.title)}</div>
   <div class="d">${esc(p.desc)}${p.up?'':' · not responding'}</div>
   <div class="u">${esc((p.wrap ? url(p) : url({port:8095, path:p.path})).replace('http://',''))}</div></a>`);
 show('netsh', j.networks.length); show('nets', j.networks.length);
 document.getElementById('nets').innerHTML = grouped(j.networks, 'list', n => `<div class="item"><span class="dot${n.up?'':' down'}"></span>
   <div class="grow">${esc(n.title)}<div class="sub">${n.up?'feeder running':'feeder not running'}</div></div>
   ${rsButton(n.restart)}<a href="${esc(n.url)}" target="_blank" rel="noopener">Stats &#8599;</a></div>`);
 show('feedsh', j.feeds.length); show('feeds', j.feeds.length);
 document.getElementById('feeds').innerHTML = grouped(j.feeds, 'list', f => `<div class="item"><span class="dot${f.up?'':' down'}"></span>
   <div class="grow">${esc(f.title)}<div class="sub">${esc(f.use)}${f.up?'':' · not responding'}</div></div>
   <span class="mlink">${esc(host)}:${f.port}</span></div>`);
}
document.addEventListener('click', async e => {
 const b = e.target.closest('button.rs[data-svc]'); if(!b) return;
 const svc = b.dataset.svc;
 if(!confirm('Restart ' + (labels[svc] || svc) + '?\n\nIt stops for a few seconds, then starts again.')) return;
 rs[svc] = {msg:'Restarting...', until:Date.now() + 30000}; renderStatus(); renderHome();
 try{
  const r = await fetch('/restart', {method:'POST', headers:{'Content-Type':'application/json','X-SkyHarbor':'restart'},
   body:JSON.stringify({service:svc})});
  const j = await r.json();
  rs[svc].msg = r.ok ? 'Restart sent at ' + new Date().toLocaleTimeString() : j.message;
  if(!r.ok) rs[svc].until = 0;
 }catch(err){ rs[svc] = {msg:'Could not reach the Pi'}; }
 renderStatus(); renderHome();
});
let loadedV = null, U = null, updMsg = '';
function renderUpd(){
 const u = U; if(!u) return;
 const old = document.querySelector('#upd details'), open = old && old.open;
 const state = u.updating ? 'Updating to ' + u.latest + '...' : u.available ? 'Version ' + u.latest + ' is available'
  : u.error ? u.error : u.latest ? 'Up to date' : 'Not checked yet';
 const checked = u.checked_ago === null ? '' : ' · checked ' + ago(u.checked_ago);
 const install = u.available && u.can_update && !u.updating ? '<button type="button" class="rs primary" data-upd="install">Update now</button>' : '';
 document.getElementById('upd').innerHTML =
  `<div class="item"><span class="dot${u.available ? ' amber' : ''}"></span>
   <div class="grow">SkyHarbor ${esc(u.current)}<div class="sub">${esc(state)}${checked}${updMsg ? ' · ' + esc(updMsg) : ''}</div></div>
   <span class="btns"><button type="button" class="rs" data-upd="check">Check now</button>${install}</span></div>
  <div class="item"><label class="sw grow"><input type="checkbox" id="autoupd"${u.auto ? ' checked' : ''}${u.can_update ? '' : ' disabled'}>
   <span>Install updates automatically<div class="sub">SkyHarbor checks GitHub twice a day and installs new versions by itself. It only updates SkyHarbor's own pages, never FlightAware, Flightradar24 or the other feeders.</div></span></label></div>`
  + (u.available && u.notes ? `<details class="item"${open ? ' open' : ''}><summary>What's new in ${esc(u.latest)}</summary><div class="notes-text">${esc(u.notes)}</div></details>` : '');
}
async function tickUpd(){ try{ U = await (await fetch('/update.json', {cache:'no-store'})).json(); renderUpd(); }catch(e){} }
async function updPost(body){
 const r = await fetch('/update', {method:'POST', headers:{'Content-Type':'application/json','X-SkyHarbor':'restart'}, body:JSON.stringify(body)});
 return [r.ok, (await r.json()).message];
}
document.addEventListener('click', async e => {
 const b = e.target.closest('button[data-upd]'); if(!b) return;
 if(b.dataset.upd === 'install'){
  if(!confirm('Update SkyHarbor to ' + U.latest + '?\n\nThe SkyHarbor pages restart and are back in about a minute. Your feeders keep running.')) return;
  updMsg = 'Starting the update...'; renderUpd();
  try{ const [ok, msg] = await updPost({action:'install'}); updMsg = msg; }catch(err){ updMsg = 'Could not reach the Pi'; }
 } else {
  b.disabled = true; updMsg = 'Checking...'; renderUpd();
  try{ const [ok, msg] = await updPost({action:'check'}); updMsg = ''; }catch(err){ updMsg = 'Could not reach the Pi'; }
 }
 tickUpd();
});
document.addEventListener('change', async e => {
 if(e.target.id !== 'autoupd') return;
 try{ const [ok, msg] = await updPost({action:'auto', auto:e.target.checked}); updMsg = ok ? (e.target.checked ? 'Automatic updates on' : 'Automatic updates off') : msg; }
 catch(err){ updMsg = 'Could not reach the Pi'; }
 tickUpd();
});
async function tick(){
 try{const r=await fetch('/status.json',{cache:'no-store'});
  S = await r.json();
  if(loadedV === null) loadedV = S.version; else if(S.version !== loadedV) { location.reload(); return; }
  renderStatus(); document.getElementById('err').style.display='none'}
 catch(e){document.getElementById('err').style.display='block'}
}
async function tickHome(){
 try{const r=await fetch('/home.json',{cache:'no-store'}); H = await r.json(); renderHome();}catch(e){}
}
const WD_DOT = {'DROPPED':' down', 'GAVE UP':' down', 'POWER CYCLE':' amber', 'RESTART':' amber', 'BACK':''};
function renderWd(w){
 const el = document.getElementById('wd');
 if(!w.installed){ el.innerHTML = `<div class="item"><span class="dot amber"></span><div class="grow">Not set up yet
   <div class="sub">In a terminal run <code>sudo python3 /opt/sdr-status/sdr_status.py --setup</code></div></div></div>`; return; }
 const fresh = w.last_ago < 180, on = w.enabled && fresh;
 const bits = [w.enabled ? 'Checks the radios every minute' : 'Turned off in /etc/skyharbor-watchdog.conf',
  'last check ' + ago(w.last_ago), w.alerts ? 'phone alerts on' : 'phone alerts off (set NTFY_TOPIC)'];
 if(w.enabled && !w.uhubctl) bits.push('uhubctl not installed yet, so it can only reset USB, not switch its power');
 if(w.gave_up) bits.push('stopped power-cycling after ' + w.cycles + ' tries: a radio needs a hands-on check');
 let h = `<div class="item"><span class="dot${on ? (w.missing.length ? ' down' : '') : ' amber'}"></span>
   <div class="grow">${on ? (w.missing.length ? 'A radio is missing' : 'All radios present') : (w.enabled ? 'Not running' : 'Off')}
   <div class="sub">${esc(bits.join(' · '))}</div></div></div>`;
 h += w.events.length ? w.events.map(e => `<div class="item"><span class="dot${WD_DOT[e.event] ?? ''}"></span>
   <div class="grow">${esc(e.event)}: ${esc(e.text)}<div class="sub">${esc(e.time)} · ${esc(e.health)}</div></div></div>`).join('')
  : '<div class="item"><div class="grow sub">No events yet. Drops, power cycles and restarts will be listed here.</div></div>';
 el.innerHTML = h;
}
async function tickWd(){ try{ renderWd(await (await fetch('/watchdog.json', {cache:'no-store'})).json()); }catch(e){} }
tick(); setInterval(tick,2000); tickHome(); setInterval(tickHome,10000); tickUpd(); setInterval(tickUpd,15000); tickWd(); setInterval(tickWd,15000);
</script></body></html>"""


MAP_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SkyHarbor map</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="stylesheet" href="lib/leaflet.css">
<script src="lib/leaflet.js"></script>
<style>
:root{--bg:#14181d;--card:#1f252c;--txt:#e8ecf0;--dim:#93a0ad;
--adsb:#4ea3ff;--uat:#e0a020;--ship:#2fc4a8;--fixed:#b48cff;--red:#d9443a}
*{box-sizing:border-box}
html,body{height:100%;margin:0;background:var(--bg);color:var(--txt);
font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
body{display:flex;flex-direction:column}
__BAR_CSS__
#map{flex:1;background:#0e1114}
.leaflet-tile-pane{filter:invert(1) hue-rotate(180deg) brightness(.85) contrast(.9) saturate(.5)}
#legend{position:absolute;z-index:1000;right:10px;bottom:24px;background:rgba(31,37,44,.94);
border-radius:12px;padding:10px 14px;font-size:14px;min-width:190px;box-shadow:0 2px 10px rgba(0,0,0,.5)}
#legend label{display:flex;align-items:center;gap:8px;padding:4px 0;cursor:pointer}
#legend .n{margin-left:auto;font-variant-numeric:tabular-nums;color:var(--dim)}
.sw{width:12px;height:12px;border-radius:3px;display:inline-block}
#err{display:none;position:absolute;z-index:1001;left:60px;top:70px;padding:10px;border-radius:8px;background:var(--red);color:#fff;font-weight:700}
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
__BAR__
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
</script>
__BAR_JS__
</body></html>"""


# Other programs' pages (SkyAware, Flightradar24, AIS-catcher) shown inside SkyHarbor,
# under the same header bar. Their own files are never changed.
FRAME_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__ · SkyHarbor</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<style>
*{box-sizing:border-box}
html,body{height:100%;margin:0;background:#14181d;color:#e8ecf0;
font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
body{display:flex;flex-direction:column}
__BAR_CSS__
iframe{flex:1;width:100%;border:0;background:#fff}
</style></head><body>
__BAR__
<iframe id="frame" title="__TITLE__"></iframe>
<script>
const port = __PORT__, path = "__PATH__";
const url = 'http://' + location.hostname + (port === 80 ? '' : ':' + port) + path;
document.getElementById('frame').src = url;
window.SH_VIEW = {id: "__ID__", url: url};
</script>
__BAR_JS__
</body></html>"""


def frame_page(page_id):
    p = next((x for x in PAGES if x["id"] == page_id and not x.get("self")), None)
    if not p:
        return None
    return page(FRAME_PAGE, "view", p["title"], __TITLE__=html.escape(p["title"]), __PORT__=str(p["port"]),
                __PATH__=p["path"], __ID__=p["id"])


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
        elif self.path.split("?")[0] == "/watchdog.json":
            body = json.dumps(watchdog_info()).encode()
            ctype = "application/json"
        elif self.path.split("?")[0] == "/update.json":
            body = json.dumps(update_info()).encode()
            ctype = "application/json"
        elif self.path.split("?")[0] in ("/home", "/home/"):
            # The old home page's list is now on the status page.
            self.send_response(302)
            self.send_header("Location", "/status")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        elif self.path.split("?")[0].split("#")[0] in ("/status", "/status/"):
            body = page(STATUS_PAGE, "status").encode()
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
        elif self.path.startswith("/view/"):
            view = frame_page(self.path.split("?")[0][len("/view/"):].strip("/"))
            if view is None:
                self.send_error(404)
                return
            body = view.encode()
            ctype = "text/html; charset=utf-8"
        elif self.path.split("?")[0] in ("/", "/index.html", "/map"):
            body = map_page().encode()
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

    def do_POST(self):
        route = self.path.split("?")[0]
        if route not in ("/restart", "/update"):
            self.send_error(404)
            return
        # Only SkyHarbor's own page can ask: other sites can't send this header without the
        # Pi's permission (which it never gives), and their Origin wouldn't match.
        origin = self.headers.get("Origin")
        if self.headers.get("X-SkyHarbor") != "restart" or (
                origin and origin.split("://", 1)[-1] != self.headers.get("Host", "")):
            code, msg = 403, "Not allowed"
        else:
            try:
                n = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(min(n, 1000)) or b"{}")
                if not isinstance(req, dict):
                    raise ValueError
            except ValueError:
                req = {}
            if route == "/restart":
                code, msg = request_restart(req.get("service"))
            elif req.get("action") == "check":
                check_updates()
                code, msg = 200, "Checked"
            elif req.get("action") == "install":
                code, msg = request_update()
            elif req.get("action") == "auto":
                try:
                    settings = load_settings()
                    settings["auto_update"] = bool(req.get("auto"))
                    save_settings(settings)
                    code, msg = 200, "Saved"
                    if settings["auto_update"] and update_available():
                        request_update()
                except OSError:
                    code, msg = 503, "Couldn't save the setting"
            else:
                code, msg = 400, "Unknown request"
        body = json.dumps({"ok": code == 200, "message": msg}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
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
    import sys
    if "--setup" in sys.argv:
        setup()
        sys.exit(0)
    if "--restart-helper" in sys.argv:
        restart_helper()
        sys.exit(0)
    if "--watchdog" in sys.argv:
        watchdog()
        sys.exit(0)
    try:
        os.makedirs(RESTART_DIR, exist_ok=True)   # only works when systemd gave us /run/sdr-status
    except OSError:
        pass
    cache_init()
    threading.Thread(target=update_loop, daemon=True).start()
    for d in DONGLES:
        threading.Thread(target=listen, args=(d,), daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
