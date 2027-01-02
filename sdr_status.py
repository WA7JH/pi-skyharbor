#!/usr/bin/env python3
"""SkyHarbor status page - shows which RTL-SDR dongles are plugged in and receiving.

Part of Pi SkyHarbor Feeder: https://github.com/WA7JH/pi-skyharbor

http://<pi-address>:8095/ is the SkyHarbor map (aircraft and ships together), and
http://<pi-address>:8095/status shows each radio, every local page and your networks,
with Restart buttons. Uses only the Python standard library.

Run as root once:  python3 sdr_status.py --setup   (sets up the Restart buttons and the watchdog)
"""
import collections
import csv
import ctypes
import ctypes.util
import fcntl
import functools
import glob
import gzip
import hashlib
import hmac
import html
import importlib.util
import ipaddress
import json
import math
import os
import re
import secrets
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8095
VERSION = "2.16.6"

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
last_msg = {d["serial"]: None for d in DONGLES}
# These hold time.monotonic(), which keeps going when the Pi's clock is changed. By the ordinary
# clock, setting it back would make old messages look new until it caught up.


def is_uat(d):
    return d.get("service") == "dump978-fa"


AIDS_MAX = 2000
aids = {}                     # buoys and other aids to navigation: mmsi -> {"atype", "off", "virt"}


def aid_heard(line):
    """AIS-catcher's ship list doesn't say what kind of buoy it heard, so that's read from the buoy's
    own report (AIS message 21). Everything needed is in the first sentence."""
    p = line.split(b",")
    if len(p) < 7 or not p[0].endswith(b"VDM") or p[2] != b"1" or p[5][:1] != b"E":
        return
    bits = "".join(format((c - 48 if c < 88 else c - 56) & 63, "06b") for c in p[5])
    if len(bits) < 43:
        return
    whole = len(bits) >= 270
    with lock:
        if len(aids) < AIDS_MAX or int(bits[8:38], 2) in aids:
            # "off position" only counts when the buoy has a GPS time (seconds below 60)
            aids[int(bits[8:38], 2)] = {"atype": int(bits[38:43], 2), "virt": whole and bits[269] == "1",
                                        "off": whole and bits[259] == "1" and int(bits[253:259], 2) < 60}


def listen(d):
    """Stay connected to the decoder's output port and count message lines."""
    s = d["serial"]
    uat, ais = is_uat(d), d.get("service") == "ais-catcher"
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
                        if ais:
                            aid_heard(line)
                        if uat:
                            if line.startswith(b"+"):
                                up += 1
                            elif line.startswith(b"-"):
                                down += 1
                    if n:
                        now = time.monotonic()
                        with lock:
                            stamps[s].extend([now] * n)
                            up_stamps[s].extend([now] * up)
                            down_stamps[s].extend([now] * down)
                            last_msg[s] = now
        except OSError:
            pass
        time.sleep(3)


# ---------------------------------------------------------------- APRS ---------
# Optional: receive-only APRS on 144.39 MHz (set up with --setup-aprs). rtl_fm feeds
# Dire Wolf, which decodes every position format (Mic-E included) into a daily CSV log;
# SkyHarbor follows that log. Nothing is transmitted, digipeated or forwarded.
APRS_SERVICE = "skyharbor-aprs"
APRS_UNIT = "/etc/systemd/system/skyharbor-aprs.service"
APRS_LOG_DIR = "/var/log/skyharbor-aprs"
APRS_KEEP = 2 * 3600          # stations shown on the map for this long after last heard
aprs_stations = {}


def aprs_installed():
    return os.path.exists(APRS_UNIT)


def _csv_records(buf):
    """Split Dire Wolf's CSV text into complete records (a quoted field can hold a newline).
    Returns (records, leftover)."""
    out, start, quoted = [], 0, False
    for i, ch in enumerate(buf):
        if ch == '"':
            quoted = not quoted
        elif ch == "\n" and not quoted:
            out.append(buf[start:i])
            start = i + 1
    return out, buf[start:]


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def aprs_packet(row, s):
    now = time.time()
    t = _num(row.get("utime")) or now
    if now - t < 120:                      # live packet (not one replayed at start-up)
        with lock:
            stamps[s].append(time.monotonic())
            last_msg[s] = time.monotonic()
    lat, lon = _num(row.get("latitude")), _num(row.get("longitude"))
    if lat is None or lon is None or (lat == 0 and lon == 0) or now - t > APRS_KEEP:
        return
    name = (row.get("name") or row.get("source") or "").strip()
    if not name:
        return
    alt = _num(row.get("altitude"))
    with lock:
        aprs_stations[name] = {
            "call": name, "src": (row.get("source") or "").strip(), "via": (row.get("heard") or "").strip(),
            "lat": lat, "lon": lon, "symbol": (row.get("symbol") or "")[:2],
            "speed": _num(row.get("speed")), "course": _num(row.get("course")),
            "alt_ft": round(alt * 3.28084) if alt is not None else None,
            "comment": " ".join((row.get("comment") or "").split())[:120],
            "status": " ".join((row.get("status") or "").split())[:80], "heard": t}


def aprs_listen(d):
    """Follow Dire Wolf's newest daily log, counting packets and keeping station positions."""
    s, path, f, header, buf = d["serial"], None, None, None, ""
    while True:
        try:
            files = sorted(glob.glob(os.path.join(APRS_LOG_DIR, "*.log")))
            newest = files[-1] if files else None
            if newest != path:
                if f:
                    f.close()
                f, path, header, buf = (open(newest, encoding="utf-8", errors="replace") if newest else None), newest, None, ""
            if f:
                chunk = f.read()
                if chunk:
                    recs, buf = _csv_records(buf + chunk)
                    for rec in recs:
                        fields = next(csv.reader([rec]), [])
                        if not fields:
                            continue
                        if fields[0] == "chan":
                            header = fields
                        elif header:
                            aprs_packet(dict(zip(header, fields)), s)
        except OSError:
            path = None
        with lock:
            for k in [k for k, v in aprs_stations.items() if time.time() - v["heard"] > APRS_KEEP]:
                del aprs_stations[k]
        time.sleep(1)


def map_aprs():
    now = time.time()
    with lock:
        return [dict(v, age=int(now - v["heard"])) for v in aprs_stations.values()]


APRS_CONF = """# SkyHarbor: APRS receive only. Nothing is transmitted, digipeated or forwarded.
ADEVICE stdin null
ARATE 24000
ACHANNELS 1
CHANNEL 0
MYCALL N0CALL
MODEM 1200
AGWPORT 0
KISSPORT 0
"""


def setup_aprs():
    """sudo python3 sdr_status.py --setup-aprs : add receive-only APRS (needs a 4th dongle)."""
    if os.geteuid() != 0:
        raise SystemExit("Run it as root:  sudo python3 /opt/sdr-status/sdr_status.py --setup-aprs")
    print("Installing Dire Wolf and the RTL-SDR tools...")
    subprocess.run(["apt-get", "install", "-y", "direwolf", "rtl-sdr"], check=True)
    if subprocess.run(["id", "-u", APRS_SERVICE], capture_output=True).returncode != 0:
        subprocess.run(["useradd", "--system", "--no-create-home", "--shell", "/usr/sbin/nologin",
                        "--groups", "plugdev", APRS_SERVICE], check=True)
    serial = next((j["entry"]["serial"] for j in JOBS if j["id"] == "aprs"), "00000144")
    os.makedirs("/etc/skyharbor", exist_ok=True)
    with open("/etc/skyharbor/direwolf.conf", "w") as f:
        f.write(APRS_CONF)
    with open(APRS_UNIT, "w") as f:
        f.write("""[Unit]
Description=SkyHarbor APRS receive (rtl_fm and Dire Wolf, receive only)
After=network.target

[Service]
User=%s
SupplementaryGroups=plugdev
LogsDirectory=skyharbor-aprs
LogsDirectoryMode=0755
ExecStart=/bin/sh -c 'rtl_fm -d %s -f 144.39M -s 24000 - 2>/dev/null | direwolf -c /etc/skyharbor/direwolf.conf -r 24000 -t 0 -q hd -l %s'
Restart=always
RestartSec=15

[Install]
WantedBy=multi-user.target
""" % (APRS_SERVICE, serial, APRS_LOG_DIR))
    # Old daily logs: keep two weeks.
    with open("/etc/cron.daily/skyharbor-aprs", "w") as f:
        f.write("#!/bin/sh\nfind %s -name '*.log' -mtime +14 -delete 2>/dev/null\nexit 0\n" % APRS_LOG_DIR)
    os.chmod("/etc/cron.daily/skyharbor-aprs", 0o755)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", APRS_SERVICE], check=True)
    print("APRS receive is installed. Plug in the APRS dongle (on a 2 m antenna), then open\n"
          "SkyHarbor's Radio setup page and make it the APRS radio. Then: systemctl restart sdr-status")


# ---------------------------------------------------------------- drones -------
# Optional: receive-only drone Remote ID (set up with --setup-drones). An ESP32-S3 on USB
# hears drones' Wi-Fi and Bluetooth broadcasts; remoteid.py decodes them. Nothing is sent
# to a drone or to any network. Remote ID isn't verified: it's what the drone says about itself.
DRONE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "remoteid.py")
DRONE_FW = os.path.join(os.path.dirname(os.path.abspath(__file__)), "remoteid-esp32s3.bin")
DRONE_FILE_SHA = "7004bfbab782b4ba54df9618df7cb924fa9fc27c397b0b28e9cc2d6199accf2f"
DRONE_FW_URL = "https://github.com/WA7JH/pi-skyharbor/releases/download/remoteid-fw-1.0.0-2/remoteid-esp32s3.bin"
DRONE_FW_SHA = "eb76369c4208ace7691bcf18a48a9b906dd82802276d945ad7ff94129de98d08"
DRONE_GROUP_CONF = "/etc/systemd/system/sdr-status.service.d/drones.conf"
DRONE_PAUSE = "/run/skyharbor/drone-setup"       # exists while the receiver is being set up
DRONE_KEEP = 60               # seconds a drone stays on the map after it was last heard
ESP32_USB = ("303a", "1001")  # the ESP32-S3's own USB port (every ESP32-S3 has it, whatever it's used for)
_drones = {"rx": None, "error": ""}


def drones_installed():
    return os.path.exists(DRONE_FILE)


def esp32_boards():
    """USB ports with an ESP32-S3 on them."""
    return sorted(os.path.basename(d) for d in glob.glob("/sys/bus/usb/devices/*")
                  if (read(d + "/idVendor"), read(d + "/idProduct")) == ESP32_USB)


def drones_start():
    if not drones_installed():
        return
    try:
        spec = importlib.util.spec_from_file_location("remoteid", DRONE_FILE)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        rx = mod.Receiver(lambda: {"enabled": not os.path.exists(DRONE_PAUSE),
                                   "esp32": os.environ.get("SKYHARBOR_DRONE_PORT", "auto"), "wifi": ""})
        rx.start()
        _drones["rx"] = rx
    except Exception as e:            # a bad file must never stop SkyHarbor
        _drones["error"] = "couldn't start (%s)" % e.__class__.__name__


def pilots_shown():
    return bool(load_settings().get("drone_pilots"))


def drone_card():
    """The Drones card and bar button, or None if drone tracking isn't installed."""
    if not drones_installed():
        return None
    rx, boards = _drones["rx"], esp32_boards()
    state, detail = rx.state["esp32"] if rx else ("error", _drones["error"] or "not started")
    paused = os.path.exists(DRONE_PAUSE)
    heard, hubs = rx.snapshot(DRONE_KEEP) if rx else [], usb_hubs()
    # A board that's plugged in but not sending Remote ID data either needs its program, or is for something else.
    blank = state == "error" and "no Remote ID data" in detail
    if paused:
        color, label = "amber", "SETTING UP THE RECEIVER"
    elif state == "ok":
        color, label = "green", "LISTENING"
    elif state == "waiting":
        color, label = "amber", "STARTING"
    elif blank:
        color, label = "amber", "RECEIVER NOT SET UP"
    elif rx and not boards and "SKYHARBOR_DRONE_PORT" not in os.environ:
        color, label = "red", "UNPLUGGED"
    else:
        color, label = "amber", "NOT LISTENING"
    ages = [time.time() - d["ts"] / 1000 for d in heard]
    return {"state": color, "label": label, "detail": detail if color != "green" else "", "count": len(heard),
            "last_age": round(min(ages)) if ages else None, "boards": boards, "places": [usb_place(b, hubs) or b for b in boards], "pilots": pilots_shown(),
            "can_flash": blank and not paused and len(boards) == 1 and restart_ready() and os.path.exists(DRONE_FW),
            "result": drone_result()}


def drone_result():
    r = _load_json(os.path.join(os.path.dirname(DRONE_PAUSE), "drone-result.json"))
    return r if isinstance(r, dict) and time.time() - r.get("time", 0) < 900 else None


def map_drones():
    rx = _drones["rx"]
    if not rx:
        return []
    now, pilots, out = time.time(), pilots_shown(), []
    for d in rx.snapshot(DRONE_KEEP):
        d = {k: d[k] for k in ("id", "idt", "ua", "lat", "lon", "alt", "hgt", "hgtRef", "spd", "trk", "vr", "status",
                               "pilot", "op", "desc", "ts")}
        d["age"] = max(0, int(now - d["ts"] / 1000))      # "ts" is when its position was heard, in ms
        if not pilots:                # the page never even receives these unless they're turned on
            d["pilot"], d["op"] = None, ""
        out.append(d)
    return out


def _get_checked(url, sha, path):
    """As root: download a file, and install it only if it's exactly the one expected."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read(5000000)
    if hashlib.sha256(data).hexdigest() != sha:
        raise ValueError("%s isn't the expected file" % os.path.basename(path))
    with open(path + ".new", "wb") as f:
        f.write(data)
    os.chmod(path + ".new", 0o644)
    os.replace(path + ".new", path)


def _file_sha(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return ""


def drone_files():
    """As root: fetch the decoder and the receiver's program if they're missing or out of date."""
    if _file_sha(DRONE_FW) != DRONE_FW_SHA:
        _get_checked(DRONE_FW_URL, DRONE_FW_SHA, DRONE_FW)
    if _file_sha(DRONE_FILE) != DRONE_FILE_SHA:
        _get_checked(update_src() + "remoteid.py", DRONE_FILE_SHA, DRONE_FILE)


# esptool writes the receiver's program to the board. Raspberry Pi OS Bookworm doesn't have it, so
# SkyHarbor keeps its own copy, the same version everywhere, apart from the system's Python.
ESPTOOL_DIR = "/opt/sdr-status/esptool"
ESPTOOL = ESPTOOL_DIR + "/bin/esptool.py"
ESPTOOL_VERSION = "4.8.1"


def esptool_ok():
    try:
        r = subprocess.run([ESPTOOL, "version"], capture_output=True, text=True, timeout=60)
        return r.returncode == 0 and ESPTOOL_VERSION in r.stdout.split()
    except (OSError, subprocess.SubprocessError):
        return False


def install_esptool():
    """As root: put esptool in its own folder. Stops with a plain message if that fails."""
    if esptool_ok():
        return
    for cmd, what in ((["apt-get", "install", "-y", "python3-venv"], "install python3-venv"),
                      (["python3", "-m", "venv", "--clear", ESPTOOL_DIR], "make a folder for esptool"),
                      ([ESPTOOL_DIR + "/bin/pip", "install", "--prefer-binary", "esptool==" + ESPTOOL_VERSION], "download esptool")):
        if subprocess.run(cmd).returncode:
            if cmd[0] == "apt-get" and not subprocess.run(["apt-get", "update"]).returncode and not subprocess.run(cmd).returncode:
                continue                         # the package list was out of date
            raise SystemExit("Couldn't %s, so drone tracking wasn't installed. The reason is above.\n"
                             "Check the Pi's internet connection, then run this again." % what)
    if not esptool_ok():
        raise SystemExit("esptool was installed but doesn't run, so drone tracking wasn't installed.")


def setup_drones():
    """sudo python3 sdr_status.py --setup-drones : add receive-only drone Remote ID (needs an ESP32-S3)."""
    need_root("--setup-drones")
    print("Installing the ESP32 setup tool. This can take a few minutes...")
    install_esptool()
    print("Downloading the drone decoder and the receiver's program...")
    drone_files()
    os.makedirs(os.path.dirname(DRONE_GROUP_CONF), exist_ok=True)
    with open(DRONE_GROUP_CONF, "w") as f:
        f.write("[Service]\n# lets SkyHarbor read the drone receiver's USB serial port\nSupplementaryGroups=dialout\n")
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "restart", "sdr-status"], check=True)
    print("Drone tracking is installed. Plug in the ESP32-S3 by its USB port, then open SkyHarbor's\n"
          "Status page. If the board is new, press Set up as drone receiver on the Drones card.")


DRONE_RE = re.compile(r"skyharbor-drone\.([0-9][0-9.-]{0,30})$")


def request_drone_flash(port):
    card = drone_card()
    if not card or not card["can_flash"]:
        return 409, "There's no ESP32-S3 waiting to be set up"
    if card["boards"] != [port]:
        return 409, "That board isn't plugged in any more"
    return _radio_request("skyharbor-drone." + port)


def flash_drone(port):
    """Root helper: put the Remote ID program on the ESP32-S3 on a USB port."""
    res = {"ok": False, "time": 0}
    os.makedirs(os.path.dirname(DRONE_PAUSE), mode=0o755, exist_ok=True)
    try:
        ttys = glob.glob("/sys/bus/usb/devices/%s/%s:*/tty/tty*" % (port, port))
        if esp32_boards() != [port] or len(ttys) != 1:
            res["message"] = "The board changed or was unplugged; nothing was written."
        elif _file_sha(DRONE_FW) != DRONE_FW_SHA:
            res["message"] = "The receiver's program is missing or damaged. Run --setup-drones again."
        else:
            open(DRONE_PAUSE, "w").close()
            time.sleep(5)                 # SkyHarbor lets go of the port
            tool = ESPTOOL if os.path.exists(ESPTOOL) else shutil.which("esptool") or shutil.which("esptool.py") or "esptool"
            for extra in ([], ["--no-stub"]):      # the second way needs nothing but the chip's own loader
                try:
                    r = subprocess.run([tool, "--chip", "esp32s3", "--port", "/dev/" + os.path.basename(ttys[0])] + extra
                                       + ["write_flash", "0x0", DRONE_FW], capture_output=True, text=True, timeout=130)
                except subprocess.TimeoutExpired:
                    r = subprocess.CompletedProcess([], 1, "", "the board stopped answering")
                res["ok"] = r.returncode == 0 and "Hash of data verified" in r.stdout
                if res["ok"] or not esp32_boards():
                    break
            res["message"] = ("The drone receiver is set up. It starts listening within a few seconds; if not, "
                              "unplug it and plug it back in." if res["ok"] else "Couldn't write to the board: "
                              + ((r.stdout + r.stderr).strip().splitlines() or ["no answer"])[-1][:200])
    except (OSError, subprocess.SubprocessError) as e:
        res["message"] = "Couldn't write to the board (%s)." % e.__class__.__name__
    finally:
        try:
            os.remove(DRONE_PAUSE)
        except OSError:
            pass
    print("drone receiver:", res["message"])
    res["time"] = time.time()
    path = os.path.join(os.path.dirname(DRONE_PAUSE), "drone-result.json")
    with open(path + ".new", "w") as f:
        json.dump(res, f)
    os.chmod(path + ".new", 0o644)
    os.replace(path + ".new", path)
    write_radio_result({"kind": "drone", "ok": res["ok"], "message": res["message"], "changed": res["ok"]})


# ---------------------------------------------------------------- GPS ----------
# Optional: a USB GPS (set up with --setup-gps). gps.py runs as its own service, skyharbor-gps, and
# leaves what it knows in GPS_DIR. chrony keeps the Pi's clock right, from the internet or the GPS,
# and gives the time (NTP) to the local network if that's turned on.
GPS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gps.py")
GPS_FILE_SHA = "aee0f47ebf286016d947c7dea26a2bcea41d73ba3934dda1fe34ff2677a9f864"
GPS_SERVICE = "skyharbor-gps"
GPS_UNIT = "/etc/systemd/system/skyharbor-gps.service"
GPS_CONF = "/etc/skyharbor/gps.conf"
GPS_DIR = "/run/skyharbor-gps"
GPS_OLD = 15                  # seconds without news before the reader counts as stopped
CHRONY_CONF = "/etc/chrony/chrony.conf"
CHRONY_GPS = "/etc/chrony/conf.d/skyharbor-gps.conf"
CHRONY_LAN = "/etc/chrony/conf.d/skyharbor-lan.conf"      # there while the Pi gives time to the network
LAN_NETS = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7", "fe80::/10"]      # home and office networks only
TIME_RE = re.compile(r"skyharbor-time\.(on|off)\Z")
CHRONY_GPS_TEXT = """# SkyHarbor: time from the USB GPS. "delay" tells chrony how rough it is (about 0.1 s either way),
# so it goes by internet time whenever that's good, and by the GPS when it isn't.
refclock SOCK /run/chrony/skyharbor.sock refid GPS poll 4 delay 0.2 precision 0.01
"""
GPS_UNIT_TEXT = """[Unit]
Description=SkyHarbor GPS reader (position, satellites and time from a USB GPS)
After=chrony.service

[Service]
ExecStart=/usr/bin/python3 /opt/sdr-status/gps.py
RuntimeDirectory=skyharbor-gps
RuntimeDirectoryMode=0755
StateDirectory=skyharbor-gps
Restart=always
RestartSec=10
NoNewPrivileges=yes
ProtectHome=yes
ProtectSystem=strict
# /run/chrony is made anew when chrony restarts, so allow all of /run
ReadWritePaths=/run
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
"""


def gps_installed():
    return os.path.exists(GPS_UNIT)


def gps_info():
    """What the reader last said, or None if it isn't installed. "state" is "stopped" if it has gone silent."""
    if not gps_installed():
        return None
    d = _load_json(os.path.join(GPS_DIR, "gps.json"))
    d = d if isinstance(d, dict) else {}
    if not d or _gps_age(d) > GPS_OLD:
        d = dict(d, state="stopped", fix=False, mode=0, inUse=0, sats=[], feeding=False, clients=d.get("clients") or [])
    d["serving"], d["can_switch"], d["address"] = os.path.exists(CHRONY_LAN), restart_ready(), my_address() or ""
    d["at"] = time.time()
    return d


_gps_seen = {"at": None, "since": 0.0}


def _gps_age(d):
    """How long the reader has said the same thing, by a clock that can't be moved."""
    now = time.monotonic()
    if d.get("at") != _gps_seen["at"]:
        _gps_seen.update(at=d.get("at"), since=now)
    return now - _gps_seen["since"]


def gps_card():
    """The GPS card and bar button on the Status page, or None if there's no GPS set up."""
    d = gps_info()
    if d is None:
        return None
    state, label = {"ok": ("green", "FIX"), "lost": ("red", "UNPLUGGED"), "stopped": ("amber", "READER NOT RUNNING"),
                    "starting": ("amber", "STARTING")}.get(d["state"], ("amber", "NOT WORKING"))
    if d["state"] == "ok" and not d.get("fix"):
        state, label = "amber", "NO FIX YET"
    clock = d.get("clock") or {}
    return {"state": state, "label": label, "detail": d.get("detail") or "", "in_use": d.get("inUse") or 0, "in_view": len(d.get("sats") or []),
            "mode": d.get("mode") or 0, "name": d.get("name") or "", "port": d.get("port") or "", "source": clock.get("source") or "none", "serving": d["serving"],
            "clients": len(d.get("clients") or [])}


def gps_sky():
    d = _load_json(os.path.join(GPS_DIR, "sky.json")) if gps_installed() else None
    return d if isinstance(d, dict) and "shots" in d else {"now": int(time.time() * 1000), "mins": 0, "known": 0, "shots": [], "blocked": []}


def request_time(on):
    """The page's switch: give the time to the local network, or stop."""
    if not gps_installed():
        return 400, "No GPS is set up on this Pi"
    if not restart_ready():
        return 503, "The switch isn't set up on this Pi yet"
    try:
        open(os.path.join(RESTART_DIR, "skyharbor-time." + ("on" if on else "off")), "w").close()
    except OSError:
        return 503, "Couldn't pass the request on"
    return 200, "Turning it %s..." % ("on" if on else "off")


def serve_time(on):
    """As root: chrony answers the local network's time requests, or stops. Nothing restarts, so the clock isn't disturbed."""
    if on:
        with open(CHRONY_LAN, "w") as f:
            f.write("# SkyHarbor: give the time to the local network. Turn it off on SkyHarbor's GPS page.\n"
                    + "".join("allow %s\n" % n for n in LAN_NETS))
    elif os.path.exists(CHRONY_LAN):
        os.remove(CHRONY_LAN)
    for n in LAN_NETS:
        subprocess.run(["chronyc", "allow" if on else "deny", n], capture_output=True, timeout=20)


def _gps_module():
    spec = importlib.util.spec_from_file_location("skyharbor_gps", GPS_FILE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def gps_file():
    """As root: fetch the reader if it's missing or out of date. True if it changed."""
    if _file_sha(GPS_FILE) == GPS_FILE_SHA:
        return False
    _get_checked(update_src() + "gps.py", GPS_FILE_SHA, GPS_FILE)
    return True


def pick_gps(mod, given=""):
    """Which port the GPS is on: "auto" for one that says it's a GPS. Any other device is only used if you choose it."""
    if given:
        if not os.path.exists(given):
            raise SystemExit("There's nothing at %s" % given)
        return given
    found, others = mod.find_ports()
    if found:
        print("Found a GPS: %s" % mod.short_name(found[0]))
        return "auto"
    before = mod.conf_port()
    if before != "auto":
        print("Keeping the port chosen before: %s" % before)
        return before
    if not others:
        print("No GPS is plugged in yet. SkyHarbor will find it when you plug it in.")
        return "auto"
    print("None of the USB serial devices says it's a GPS. These could be one:")
    for i, p in enumerate(others, 1):
        print("  %d. %s" % (i, mod.short_name(p)))
    print("Only choose one if you're sure. Opening the wrong one can reset a mesh radio or key a transmitter.")
    try:
        a = input("Number of the GPS (or press Enter if it isn't here): ").strip()
    except EOFError:
        a = ""
    return others[int(a) - 1] if a.isdigit() and 1 <= int(a) <= len(others) else "auto"


def setup_gps(given=""):
    """sudo python3 sdr_status.py --setup-gps [port] : add a USB GPS and a time server for the local network."""
    need_root("--setup-gps")
    gps_file()
    port = pick_gps(_gps_module(), given)
    print("Installing chrony, which keeps the Pi's clock right...")
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
    cmd = ["apt-get", "install", "-y", "chrony"]
    if subprocess.run(cmd, env=env).returncode and (subprocess.run(["apt-get", "update"]).returncode or subprocess.run(cmd, env=env).returncode):
        raise SystemExit("Couldn't install chrony, so the GPS wasn't set up. The reason is above.")
    if not re.search(r"^\s*confdir\s+/etc/chrony/conf\.d\b", read(CHRONY_CONF), re.M):
        raise SystemExit("%s doesn't read /etc/chrony/conf.d, so the GPS wasn't set up. Add this line to it and\n"
                         "run this again:  confdir /etc/chrony/conf.d" % CHRONY_CONF)
    os.makedirs(os.path.dirname(GPS_CONF), exist_ok=True)
    first = not gps_installed()
    with open(GPS_CONF, "w") as f:
        f.write("# The GPS's port, or auto to find one that says it's a GPS.\nPORT=%s\n" % port)
    with open(CHRONY_GPS, "w") as f:
        f.write(CHRONY_GPS_TEXT)
    subprocess.run(["systemctl", "restart", "chrony"], check=False)
    if _svc_state("chrony") != "active":         # never leave the Pi without its clock
        os.remove(CHRONY_GPS)
        subprocess.run(["systemctl", "restart", "chrony"], check=False)
        raise SystemExit("chrony didn't start with the GPS added, so that was undone. See: journalctl -u chrony")
    if first:
        serve_time(True)
    with open(GPS_UNIT, "w") as f:
        f.write(GPS_UNIT_TEXT)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", GPS_SERVICE], check=True)
    subprocess.run(["systemctl", "restart", GPS_SERVICE], check=True)
    ip = my_address() or "<this Pi>"
    print("The GPS is set up. Open http://%s:%d/gps to see the sky and the time server.\n"
          "The first fix can take a few minutes, with a clear view of the sky.%s"
          % (ip, PORT, "\nTo give your devices the time, set their NTP server to %s" % ip if os.path.exists(CHRONY_LAN) else ""))


def remove_gps():
    """sudo python3 sdr_status.py --remove-gps : undo --setup-gps. chrony stays, and keeps the clock right from the internet."""
    need_root("--remove-gps")
    subprocess.run(["systemctl", "disable", "--now", GPS_SERVICE], check=False)
    for path in (GPS_UNIT, GPS_CONF, CHRONY_GPS, CHRONY_LAN):
        if os.path.exists(path):
            os.remove(path)
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "restart", "chrony"], check=False)
    print("The GPS and the time server are removed.")


def read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def usb_dongles():
    found = {}
    for dev in glob.glob(USB_DEVICES + "/*"):
        if (read(dev + "/idVendor"), read(dev + "/idProduct")) in RTL_IDS:
            found[read(dev + "/serial")] = {
                "usb_port": os.path.basename(dev),
                "product": read(dev + "/product"),
            }
    return found


def service_state(name):
    want = {"dump1090-fa": "dump1090-fa", "ais-catcher": "AIS-catcher", APRS_SERVICE: "direwolf"}.get(name, name)
    for c in glob.glob("/proc/[0-9]*/comm"):
        if read(c) == want:
            return "active"
    return "not running"


# dump1090-fa and skyaware978 both rewrite aircraft.json every second, even with nothing in range.
# One this old means the decoder has stopped, and its aircraft aren't where it says any more.
AIRCRAFT_STALE = 30


def aircraft_file(path, now=None):
    """A decoder's aircraft.json as (data, age in seconds, fresh). An old file's data is never used:
    it comes back as {}. The age is None if there's no file, or nothing says when it was written."""
    j = _load_json(path)
    if not isinstance(j, dict):
        return {}, None, False
    written = j.get("now")
    if isinstance(written, bool) or not isinstance(written, (int, float)):
        try:
            written = os.path.getmtime(path)
        except OSError:
            return j, None, True
    age = (now or time.time()) - written
    # Far in the future is no better: the Pi's clock was set back and nothing has written the file since.
    if abs(age) > AIRCRAFT_STALE:
        return {}, max(0, round(age)), False
    return j, max(0, round(age)), True


_no_list = {}                 # path -> time.monotonic() when its aircraft list was first found missing


def list_stopped(path, age, fresh):
    """True if a decoder isn't keeping its aircraft list up to date. A missing list gets a short
    grace period, because there isn't one for a moment each time a decoder starts."""
    if fresh:
        _no_list.pop(path, None)
        return False
    if age is not None:
        return True
    return time.monotonic() - _no_list.setdefault(path, time.monotonic()) > AIRCRAFT_STALE


def aircraft_counts(path):
    """(aircraft, aircraft with a position), or None if the decoder isn't keeping its list up to date."""
    j, _, fresh = aircraft_file(path)
    ac = j.get("aircraft")
    if not fresh or not isinstance(ac, list):
        return None
    return len(ac), sum(1 for a in ac if "lat" in a)


def heard_ago(serial):
    """Seconds since this radio's last message, or None if there hasn't been one."""
    with lock:
        last = last_msg.get(serial)
    return None if last is None else round(time.monotonic() - last)


def status():
    now, wall = time.monotonic(), time.time()
    usb, listed = usb_dongles(), usb_list()
    for u in listed:                     # of radios that share a serial, show the one that's working
        if u.get("in_use") and u["serial"] in usb:
            usb[u["serial"]] = u
    off, power, hubs = off_serials(), load_power(), usb_hubs()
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
        u = usb.get(s)
        svc = service_state(d["service"])
        age = heard_ago(s)
        data_age, stopped = None, False
        if d.get("aircraft_json"):
            _, data_age, fresh = aircraft_file(d["aircraft_json"])
            stopped = list_stopped(d["aircraft_json"], data_age, fresh)
        if not u and power:
            state, label = "amber", "USB POWER IS OFF"
        elif not u and s in off:
            state, label = "amber", "USB DATA TURNED OFF"
        elif not u:
            state, label = "red", "UNPLUGGED"
        elif svc != "active":
            state, label = "amber", "PLUGGED IN - service " + svc
        elif stopped:
            state, label = "amber", "DECODER NOT UPDATING"
        elif age is not None and age <= d["quiet_after"]:
            state, label = "green", "RECEIVING"
        else:
            state, label = "amber", "PLUGGED IN - no signal"
        card = {"name": d["name"], "band": d["band"], "serial": s,
                "state": state, "label": label, "service": d["service"],
                "service_state": svc, "usb_port": u["usb_port"] if u else None,
                "per_min": per_min, "per_10s": per_10s, "last_age": age, "port_off": not u and s in off,
                "power_off": bool(not u and power), "usb_place": usb_place(u["usb_port"], hubs) if u else "",
                "data_age": data_age, "not_updating": stopped}
        if is_uat(d):
            card["uplinks_per_min"], card["downlinks_per_min"] = up_min, down_min
        if d["service"] == APRS_SERVICE:
            with lock:
                card["stations"] = sum(1 for v in aprs_stations.values() if wall - v["heard"] < 3600)
        if d.get("aircraft_json") and u:
            c = aircraft_counts(d["aircraft_json"])
            if c:
                card["aircraft"], card["with_pos"] = c
        if d.get("aircraft_json") or d["service"] == "ais-catcher":
            card["range"] = dict(range_info(s), located=bool(_station["v"]))
        cards.append(card)
    known = {d["serial"] for d in DONGLES}
    others = [{"serial": u["eff"] or "(none)", "usb_port": u["usb_port"], "product": u["product"]}
              for u in listed if u["eff"] not in known]
    return {"host": socket.gethostname(), "time": time.strftime("%H:%M:%S"), "version": VERSION,
            "dongles": cards, "others": others, "shared": shared_serials(listed), "drones": drone_card(), "gps": gps_card(), "space": space_warnings(),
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
_ships_cache = {"t": None, "ok": None, "data": []}     # times are time.monotonic(); the ages in data are as of "ok"


def _load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None


# FlightAware's decoder comes with a list of aircraft types for its own map (SkyAware), so an
# aircraft's type is known without asking the internet. It's split into files by address:
# A1.json has the aircraft starting with A1, or says which longer names to look under.
TYPE_DB = "/usr/share/skyaware/html/db"
_types = {"files": {}, "hex": {}, "desc": None}


def _type_file(name):
    data = _types["files"].get(name)
    if data is None:
        data = _types["files"][name] = _load_json(os.path.join(TYPE_DB, name + ".json")) or {}
    return data


def aircraft_type(hexid):
    """(type code, ICAO description) for an aircraft's address, such as ("C172", "L1P"). Empty when unknown."""
    hexid = hexid.upper()
    if not re.fullmatch(r"[0-9A-F]{6}", hexid):
        return "", ""
    known = _types["hex"].get(hexid)
    if known:
        return known
    rec = {}
    for n in range(1, 6):
        part = _type_file(hexid[:n])
        if hexid[n:] in part:
            rec = part[hexid[n:]]
            break
        if hexid[:n + 1] not in part.get("children", ()):
            break
    code = str(rec.get("t") or "").upper()
    if len(_types["hex"]) > 20000:
        _types["hex"].clear()
    known = _types["hex"][hexid] = code, str(rec.get("desc") or type_desc(code))
    return known


def type_desc(code):
    if _types["desc"] is None:
        _types["desc"] = _load_json(os.path.join(TYPE_DB, "aircraft_types", "icao_aircraft_types.json")) or {}
    return str((_types["desc"].get(code) or {}).get("desc") or "")


def map_aircraft():
    out = []
    for d in DONGLES:
        path = d.get("aircraft_json")
        if not path:
            continue
        j = aircraft_file(path)[0]
        src = "UAT" if is_uat(d) else "1090"
        for a in j.get("aircraft", []):
            if "lat" not in a or "lon" not in a or a.get("seen_pos", 0) > 60:
                continue
            alt = a.get("alt_baro", a.get("alt_geom"))
            code, desc = aircraft_type(a.get("hex", ""))
            out.append({"hex": a.get("hex", ""), "flight": (a.get("flight") or "").strip(),
                        "lat": a["lat"], "lon": a["lon"], "alt": alt,
                        "gs": a.get("gs"), "track": a.get("track"),
                        "squawk": a.get("squawk"), "emergency": a.get("emergency"), "seen": a.get("seen"), "src": src,
                        "t": a.get("t") or code, "desc": desc, "cat": a.get("category") or "",
                        "vr": a.get("baro_rate", a.get("geom_rate"))})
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
    """Ships from AIS-catcher's /api/ships_array.json, cached for 5 seconds. Their ages are as of now."""
    if not any(d.get("service") == "ais-catcher" for d in DONGLES):
        return []
    now = time.monotonic()
    if _ships_cache["t"] is None or now - _ships_cache["t"] >= 5:
        _load_ships(now)
        now = time.monotonic()
    ok = _ships_cache["ok"]
    older = round(now - ok) if ok is not None else 0
    return [dict(v, age=v["age"] + older if v["age"] is not None else None) for v in _ships_cache["data"]]


def _load_ships(now):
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
                          "kind": ship_kind(row[0], g(4)), "type": g(4), "nav": status,
                          "len": (g(6) or 0) + (g(7) or 0) or None, "aid": aids.get(row[0])})
        _ships_cache["ok"] = now
    except Exception:
        # keep showing the last good list for 2 minutes if AIS-catcher hiccups
        ok = _ships_cache["ok"]
        ships = _ships_cache["data"] if ok is not None and now - ok < 120 else []
    _ships_cache.update(t=now, data=ships)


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


_station = {"v": None, "t": None}


def get_station():
    """The receiver's location, looked up at most once a minute until found."""
    now = time.monotonic()
    if _station["v"] is None and (_station["t"] is None or now - _station["t"] > 60):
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


def map_sources():
    """How old each decoder's data is. "ok" is False if it has stopped keeping its list up to date."""
    out, off = [], off_serials()
    for d in DONGLES:
        if d["serial"] in off:              # turned off on the Status page: nothing is expected
            continue
        if d.get("aircraft_json"):
            _, age, fresh = aircraft_file(d["aircraft_json"])
            out.append({"src": "UAT" if is_uat(d) else "1090", "ok": not list_stopped(d["aircraft_json"], age, fresh), "age": age})
        elif d.get("service") == "ais-catcher":
            map_ships()                     # looks again if it's been 5 seconds
            got = _ships_cache["ok"]
            age = round(time.monotonic() - got) if got is not None else None
            # "age" is when AIS-catcher last answered, which it does even with a radio that hears nothing.
            # "heard" is the last message, which is what the map shows. A quiet spell is normal for ships.
            out.append({"src": "AIS", "ok": age is not None and age <= AIRCRAFT_STALE, "age": age, "heard": heard_ago(d["serial"])})
    return out


def map_data():
    data = {"time": time.strftime("%H:%M:%S"), "host": socket.gethostname(),
            "station": get_station(), "aircraft": map_aircraft(), "ships": map_ships(),
            "aprs": map_aprs(), "aprs_on": any(d["service"] == APRS_SERVICE for d in DONGLES),
            "drones": map_drones(), "drones_on": drones_installed(), "cache": cache_info(),
            "sources": map_sources()}
    # The Pi's clock in ms. CommsUnit takes each drone's "ts" from it to get the position's age,
    # so it's read last: no drone's "ts" can be later than this one.
    data["ts"] = int(time.time() * 1000)
    return data



# ---------------------------------------------------------------- range -------
# How far each radio hears: the farthest aircraft or ship now, in the last hour and today
# (the Pi's local day). Sampled every 10 seconds from what the decoders already publish.
RANGE_EVERY = 10
RANGE_MAX_NM = 400            # beyond this a position is taken to be wrong
RANGE_AGREE_NM = 5            # two reports this close together agree
RANGE_KEEP = 60               # how long an aircraft's last report waits for a second one to compare with
RANGE_KEEP_SHIP = 600         # moored ships may only report every 3 minutes
_range = {}                   # serial -> {"now", "mins": deque of (minute, best), "day", "today"}


def distance_nm(lat1, lon1, lat2, lon2):
    """Great-circle distance in nautical miles, and the bearing from the first point in degrees."""
    a1, a2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    h = math.sin((a2 - a1) / 2) ** 2 + math.cos(a1) * math.cos(a2) * math.sin(dl / 2) ** 2
    brg = math.atan2(math.sin(dl) * math.cos(a2),
                     math.cos(a1) * math.sin(a2) - math.sin(a1) * math.cos(a2) * math.cos(dl))
    return 2 * 3440.065 * math.asin(min(1, math.sqrt(h))), math.degrees(brg) % 360


def range_targets(d, now=None):
    """{id: (lat, lon, name, t)} for what this radio is hearing directly, right now.
    t is when the position was heard, or None if the decoder doesn't say."""
    out = {}
    if d.get("aircraft_json"):
        j = aircraft_file(d["aircraft_json"], now)[0]
        for a in j.get("aircraft", []):
            # Leave out positions this radio didn't hear from the aircraft itself: worked out
            # by a network (MLAT) or repeated by a ground station (TIS-B, ADS-R).
            if (a.get("lat") is None or a.get("lon") is None or a.get("seen_pos", 0) > 30
                    or "lat" in (a.get("mlat") or []) or "lat" in (a.get("tisb") or [])
                    or str(a.get("type", "")).startswith(("tisb", "adsr", "mlat"))):
                continue
            t = j["now"] - a["seen_pos"] if "now" in j and "seen_pos" in a else None
            out[a.get("hex", "")] = (a["lat"], a["lon"],
                                     (a.get("flight") or "").strip() or a.get("hex", "").upper(), t)
    elif d.get("service") == "ais-catcher":
        for v in map_ships():
            if v["kind"] in ("Base station", "Aid to navigation", "SAR aircraft") or (v["age"] or 0) > 60:
                continue
            # AIS-catcher's age is for any message, even one with no position in it, so it can't
            # say when the position was heard.
            out[v["mmsi"]] = (v["lat"], v["lon"], v["name"] or str(v["mmsi"]), None)
    return out


def range_confirmed(prev, key, lat, lon, t, now):
    """True once two different reports from the same aircraft or ship agree on where it is.
    prev keeps the newest report from each: {id: {"lat", "lon", "t", "at", "ok"}}."""
    p = prev.get(key)
    if p:
        if t is not None and p["t"] is not None:
            same = abs(t - p["t"]) < 1               # both times are rounded to 0.1 s
        else:
            same = (lat, lon) == (p["lat"], p["lon"])
        if same:                                     # the report we already have, still listed
            p["at"] = now
            return p["ok"]
    ok = False
    if p:
        # An aircraft may have moved on since: allow 720 knots.
        far = max(RANGE_AGREE_NM, abs(t - p["t"]) * 0.2) if t is not None and p["t"] is not None else RANGE_AGREE_NM
        ok = distance_nm(p["lat"], p["lon"], lat, lon)[0] <= far
    prev[key] = {"lat": lat, "lon": lon, "t": t, "at": now, "ok": ok}
    return ok


def range_sample(d, st, now=None):
    now = now or time.time()
    r = _range.setdefault(d["serial"], {"now": None, "mins": collections.deque(), "day": "", "today": None, "prev": {}})
    best, prev = None, r["prev"]
    for key, (lat, lon, name, t) in range_targets(d, now).items():
        try:
            lat, lon = float(lat), float(lon)
            nm, brg = distance_nm(st["lat"], st["lon"], lat, lon)
        except (TypeError, ValueError):
            continue
        # One bad position mustn't set a record, however long it stays listed.
        if not range_confirmed(prev, key, lat, lon, t, now) or nm > RANGE_MAX_NM:
            continue
        if best is None or nm > best["nm"]:
            best = {"nm": round(nm, 1), "brg": round(brg) % 360, "name": name, "t": int(now)}
    keep = RANGE_KEEP if d.get("aircraft_json") else RANGE_KEEP_SHIP
    for key in [k for k, p in prev.items() if now - p["at"] > keep]:
        del prev[key]
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    minute = int(now // 60)
    changed = False
    with lock:
        r["now"] = best
        if r["day"] != day:
            r["day"], r["today"] = day, None
        while r["mins"] and r["mins"][0][0] <= minute - 60:
            r["mins"].popleft()
        if best:
            if r["mins"] and r["mins"][-1][0] == minute:
                if best["nm"] > r["mins"][-1][1]["nm"]:
                    r["mins"][-1] = (minute, best)
            else:
                r["mins"].append((minute, best))
            if not r["today"] or best["nm"] > r["today"]["nm"]:
                r["today"], changed = best, True
    return changed


def range_file():
    return os.path.join(STATE_DIR, "range.json")


def range_load():
    """Pick up today's records after a restart or an update."""
    data = _load_json(range_file())
    if not isinstance(data, dict):
        return
    for s, v in data.items():
        t = v.get("today") if isinstance(v, dict) else None
        if isinstance(t, dict) and isinstance(t.get("nm"), (int, float)) and {"brg", "name", "t"} <= set(t):
            _range[s] = {"now": None, "mins": collections.deque(), "day": str(v.get("day")), "today": t, "prev": {}}


def range_save():
    with lock:
        data = {s: {"day": r["day"], "today": r["today"]} for s, r in _range.items()}
    try:
        with open(range_file() + ".tmp", "w") as f:
            json.dump(data, f)
        os.replace(range_file() + ".tmp", range_file())
    except OSError:
        pass


def range_loop():
    range_load()
    changed, saved = False, 0.0
    while True:
        try:
            for d in DONGLES:                              # so a missing list is noticed with no page open
                if d.get("aircraft_json"):
                    list_stopped(d["aircraft_json"], *aircraft_file(d["aircraft_json"])[1:])
            st = get_station()
            if st:
                for d in DONGLES:
                    if d.get("aircraft_json") or d.get("service") == "ais-catcher":
                        changed = range_sample(d, st) or changed
            if changed and time.time() - saved > 300:      # go easy on the SD card
                range_save()
                changed, saved = False, time.time()
        except Exception as e:                             # odd data must never stop the page
            print("range: %r" % e)
        time.sleep(RANGE_EVERY)


def range_info(serial):
    """For a radio's card: farthest now, in the last hour and today (None = nothing yet)."""
    with lock:
        r = _range.get(serial)
        if not r:
            return {"now": None, "hour": None, "today": None}
        cut = int(time.time() // 60) - 60
        hour = max((b for m, b in r["mins"] if m > cut), key=lambda b: b["nm"], default=None)
        today = r["today"] if r["day"] == time.strftime("%Y-%m-%d") else None
        return {"now": r["now"], "hour": hour, "today": today}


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
USER_AGENT = "SkyHarbor/%s (+https://github.com/WA7JH/pi-skyharbor)" % VERSION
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


# The map's symbols are CommsUnit's, from the symbols folder of this project (GPL v3, see its README).
# Like Leaflet they're downloaded once and kept, and only used if they're exactly the files this
# version expects. Without them the map draws its own simple shapes.
SYMBOLS = {  # name -> (sha256, content type)
    "mapdraw.js": ("2a18f2f81e252591e4d67e159840ac655abf5e98a8fc65fbac82fa3e1fdc8af9", "application/javascript"),
    "mapdraw.css": ("683c86261dd5f3d5d49df5f7797c7a912d9b49963f4e2b9960be2ee7f5593383", "text/css"),
    "aircraft.js": ("473310c9e8ff5d267669bbe272409180b765f2e1376414255304d796ef2bfadd", "application/javascript"),
    "gps-sky.js": ("f2579ad4ab9e881537af44fecdedfba887b31aea089cdc31d1d985eec509ab78", "application/javascript"),
    "sym0.png": ("b22875a93e0a114b4d4e6da1089349fabfc82cf0ceff78b5f3e2d72ef357847f", "image/png"),
    "sym1.png": ("cbc5d527fb3d063637a89ad06af5d923f6fcc9e616a8801e2be0aeb502d75d12", "image/png"),
    "sym2.png": ("97c73ed53e93a35a2be00ce84abf82c7e6fc4772388e1efd3c120c6ce594c4a5", "image/png"),
}
_symbols = {}                 # name -> data, filled only when every file is here


def load_symbol(name):
    """One symbol file, from the cache or GitHub. Raises OSError or ValueError if the right one can't be had."""
    sha = SYMBOLS[name][0]
    path = os.path.join(CACHE_DIR, "lib", sha[:12] + "-" + name)
    good = lambda data: hashlib.sha256(data).hexdigest() == sha
    try:
        with open(path, "rb") as f:
            data = f.read()
        if good(data):
            return data
    except OSError:
        pass
    data = _fetch(RAW_BASE + "main/symbols/" + name)
    if not good(data):                      # GitHub's file cache can be a few minutes behind
        data = _fetch(update_src() + "symbols/" + name)
    if not good(data):
        raise ValueError("%s isn't the expected file" % name)
    _save(path, data)
    return data


def symbols_loop():
    """In the background, so a page never waits for a download."""
    while True:
        try:
            _symbols.update({n: load_symbol(n) for n in SYMBOLS})
            return
        except (urllib.error.URLError, OSError, ValueError):
            time.sleep(60)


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
.chips.lost .chip{border-color:#3a4654;color:#93a0ad}.chips.lost .chip i{background:#5a6673}
@media(max-width:600px){.chips{margin-left:0}}
"""

# Comes before each page's own script. Fetches live data, and gives up on a Pi that doesn't answer.
GET_JS = r"""<script>
const SH_LOST = 10;          // seconds without an update before a page says it has lost contact
async function shGet(url) {
  const stop = new AbortController(), t = setTimeout(() => stop.abort(), 8000);
  try { const r = await fetch(url, {cache:'no-store', signal:stop.signal}); if (!r.ok) throw new Error(r.status); return await r.json(); }
  finally { clearTimeout(t); }
}
</script>"""

BAR_JS = r"""<script>
(function(){
const V = window.SH_VIEW || null;
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const SHORT = {'dump1090-fa':'1090', 'dump978-fa':'978', 'ais-catcher':'AIS', 'skyharbor-aprs':'APRS'};
const rate = n => n >= 1000 ? (n / 1000).toFixed(1) + 'k/min' : n + '/min';
const opened = performance.now();
let heard = null, host = '';
// The chips say what was true when the Pi last answered, so gray them out once it has stopped.
function fresh() {
  const lost = (performance.now() - (heard ?? opened)) / 1000 > SH_LOST;
  document.getElementById('chips').classList.toggle('lost', lost);
  if (lost) document.getElementById('meta').textContent = (host ? host + ' · ' : '') + 'no contact';
}
window.shBar = function(j) {
  heard = performance.now(); host = j.host; fresh();
  const m = document.getElementById('meta'); if (m) m.textContent = j.host + ' · ' + j.time;
  const ub = document.getElementById('updb'); ub.hidden = !j.update; if (j.update) ub.textContent = 'Update ' + j.update;
  document.getElementById('chips').innerHTML = j.dongles.map(d =>
    `<a class="chip ${esc(d.state)}" href="/status#r-${esc(d.serial)}" title="${esc(d.name + ' · ' + d.band + ': ' + d.label)}"><i></i>${esc(SHORT[d.service] || d.name)}<span>${d.power_off ? 'no power' : d.port_off ? 'data off' : d.state === 'red' ? 'unplugged' : d.not_updating && d.state === 'amber' ? 'not updating' : d.state === 'amber' ? 'quiet' : rate(d.per_min)}</span></a>`).join('')
    + (j.drones ? `<a class="chip ${esc(j.drones.state)}" href="/status#r-drones" title="${esc('Drones: ' + j.drones.label)}"><i></i>DRONE<span>${j.drones.state === 'red' ? 'unplugged' : j.drones.state === 'amber' ? 'not ready' : j.drones.count + ' heard'}</span></a>` : '')
    + (j.gps ? `<a class="chip ${esc(j.gps.state)}" href="/gps" title="${esc('GPS: ' + j.gps.label)}"><i></i>GPS<span>${j.gps.state === 'red' ? 'unplugged' : j.gps.state === 'green' ? j.gps.in_use + ' used' : j.gps.label === 'NO FIX YET' ? 'no fix' : 'not ready'}</span></a>` : '');
  document.getElementById('gpslink').hidden = !j.gps;
};
let busy = false;
async function poll() {
  if (busy) return;
  busy = true;
  try { window.shBar(await shGet('/status.json')); } catch (e) {}
  busy = false;
}
if (!window.SH_OWN_STATUS) { poll(); setInterval(poll, 5000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); }); }
setInterval(fresh, 1000);
const btn = document.getElementById('pgbtn'), menu = document.getElementById('pgmenu');
let loaded = false;
async function fill() {
  try {
    const j = await (await fetch('/home.json', {cache:'no-store'})).json();
    const item = p => `<a role="menuitem" href="/view/${esc(p.id)}"${V && V.id === p.id ? ' class="sel" aria-current="page"' : ''}><i class="pgdot${p.up ? '' : ' down'}"></i>${esc(p.title)}</a>`;
    menu.innerHTML = '<span class="pghd">SkyHarbor</span><a role="menuitem" href="/radios"><i class="pgdot"></i>Radio setup</a>' + [['air', 'Aircraft'], ['sea', 'Ships'], ['all', 'Other']].map(([k, label]) => {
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
    return ('<header class="bar"><a class="brand" href="/"><img src="/favicon.svg" alt=""><span id="brand">__SITE__</span> '
            '<span class="ver">%s</span></a><a class="updb" id="updb" href="/status#updates" hidden>Update</a>'
            '<nav class="navs" aria-label="SkyHarbor">' % VERSION
            + link("/", "Map", "map") + link("/status", "Status", "status")
            + '<span id="gpslink"%s>%s</span>' % ("" if cur == "gps" else " hidden", link("/gps", "GPS", "gps"))
            + '<span class="pg"><button type="button" class="nav%s" id="pgbtn" aria-haspopup="true" '
              'aria-expanded="false">%s</button><span class="pgmenu" id="pgmenu" role="menu" hidden></span>'
              '</span></nav><span class="chips" id="chips" aria-label="Radios"></span><span id="meta"></span>'
              '</header>' % (" cur" if view_title else "", pages)) + GET_JS


def page(template, cur, view_title=None, **extra):
    out = (template.replace("__BAR_CSS__", BAR_CSS).replace("__BAR__", bar(cur, view_title))
           .replace("__BAR_JS__", BAR_JS).replace("__VERSION__", VERSION))
    for k, v in extra.items():
        out = out.replace(k, v)
    return out.replace("__SITE__", html.escape(page_name()))       # last, so nothing in the name gets replaced


# ---------------------------------------------------------------- restart ------
# Restart buttons. The page runs as an unprivileged user, so it can't restart anything
# itself: it drops a file named after the service into RESTART_DIR, and a small root
# service (skyharbor-restart, set up by --setup) restarts only the services listed here.
RESTARTABLE = {
    "dump1090-fa": (["dump1090-fa"], "dump1090-fa, the 1090 MHz decoder"),
    # skyaware978 writes the aircraft list. If it has frozen, restarting only the decoder doesn't help.
    "dump978-fa": (["dump978-fa", "skyaware978"], "dump978-fa and skyaware978, the 978 MHz UAT decoder and its aircraft list"),
    "ais-catcher": (["ais-catcher"], "AIS-catcher (ships, and its sharing to aiscatcher.org, AIShub and aprs.fi)"),
    "fr24feed": (["fr24feed"], "the Flightradar24 feeder (fr24feed)"),
    "piaware": (["piaware"], "the FlightAware feeder (piaware)"),
    "adsbexchange": (["adsbexchange-feed", "adsbexchange-mlat"], "the ADS-B Exchange feeder"),
    "rbfeeder": (["rbfeeder"], "the AirNav Radar feeder (rbfeeder)"),
    "sxfeeder": (["sxfeeder"], "the ShipXplorer feeder (sxfeeder)"),
    "pfclient": (["pfclient"], "the Plane Finder feeder (pfclient)"),
    "opensky": (["opensky-feeder"], "the OpenSky Network feeder"),
    APRS_SERVICE: ([APRS_SERVICE], "APRS receive (Dire Wolf)"),
    GPS_SERVICE: ([GPS_SERVICE], "the GPS reader"),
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
    held = None
    for n in sorted(set(names)):
        if n == REBOOT_REQUEST:
            continue                     # handled last, below
        m = LABEL_RE.match(n)
        drone = DRONE_RE.match(n)
        port, socket, power = PORT_RE.match(n), SOCKET_RE.match(n), POWER_REQUEST.match(n)
        if m or drone or port or socket or power or n == NUMBER_REQUEST:
            held = held or radio_lock(wait=True)     # keep the watchdog away while writing
        if m:
            try:
                label_dongle(*m.groups())
            except Exception as e:
                print("label failed: %r" % e)
            continue
        if port:
            try:
                ok, message = switch_port(int(port.group(1)), port.group(2) == "on", port.group(3).lstrip("."))
            except Exception as e:
                ok, message = False, "Couldn't switch the port (%s)." % e.__class__.__name__
            print("port:", message)
            write_radio_result({"port": int(port.group(1)), "ok": ok, "message": message}, PORT_RESULT)
            continue
        if socket:
            try:
                ok, message = switch_socket(socket.group(1), socket.group(2) == "on", socket.group(3).lstrip("."))
            except Exception as e:
                ok, message = False, "Couldn't switch the socket (%s)." % e.__class__.__name__
            print("socket:", message)
            write_radio_result({"socket": socket.group(1), "ok": ok, "message": message}, PORT_RESULT)
            continue
        if power:
            power_request(power.group(1))
            continue
        if drone:
            try:
                flash_drone(drone.group(1))
            except Exception as e:
                print("drone receiver setup failed: %r" % e)
            continue
        if n == NUMBER_REQUEST:
            try:
                write_radio_result(number_radios())
            except Exception as e:
                print("numbering failed: %r" % e)
            continue
        if n == TEST_REQUEST:
            send_test_alert()
            continue
        if TIME_RE.match(n):
            try:
                if gps_installed():
                    serve_time(TIME_RE.match(n).group(1) == "on")
            except (OSError, subprocess.SubprocessError) as e:
                print("time server switch failed: %r" % e)
            continue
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
    if REBOOT_REQUEST in names:
        print("reboot requested from the Radio setup page")
        subprocess.run(["systemctl", "reboot"], timeout=60)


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
    "MAX_CYCLES": "3",         # tries for each radio, then just alert until that radio is back
    "NO_DATA_MINUTES_1090": "15",  # 1090 plugged in but silent this long: restart dump1090-fa (0 = off)
    # Phone alert when a radio that was hearing traffic has heard nothing for this long (0 = never).
    # Each band has its own pace: aircraft are nearly always in range, ships and UAT come and go.
    "QUIET_ALERT_MINUTES_1090": "30",
    "QUIET_ALERT_MINUTES_AIS": "180",
    "QUIET_ALERT_MINUTES_978": "1440",
    "QUIET_ALERT_MINUTES_APRS": "360",
    "NTFY_SERVER": "https://ntfy.sh",
    "NTFY_TOPIC": "",          # empty = no phone alerts
    "NTFY_TOKEN": "",          # only for a private ntfy server that needs one
}
WATCHDOG_CONF_TEXT = """# SkyHarbor watchdog settings. Changes take effect at the next check (within a minute).
# The watchdog checks the radios once a minute. If one disappears from USB it turns the
# Pi's USB power off and on again and restarts the decoders. For a radio on a hub with its
# own power supply it resets only that radio's socket. POWER_CYCLE=0 stops both. Every event goes to
# /var/log/skyharbor-watchdog.log and to the Watchdog section of the Status page.

ENABLED=1
POWER_CYCLE=1
RESTART_SERVICES=1
MISSING_CHECKS=2
POWER_OFF_SECONDS=20
CYCLE_GAP_MINUTES=10
MAX_CYCLES=3
NO_DATA_MINUTES_1090=15

# Alert when a radio that was hearing traffic has heard nothing for this many minutes (0 = never).
QUIET_ALERT_MINUTES_1090=30
QUIET_ALERT_MINUTES_AIS=180
QUIET_ALERT_MINUTES_978=1440
QUIET_ALERT_MINUTES_APRS=360

# Phone alerts with ntfy (free). The easy way is to run this and scan the QR code:
#   sudo python3 /opt/sdr-status/sdr_status.py --add-phone
# It picks a topic name that nobody could guess, and writes it here.
NTFY_SERVER=https://ntfy.sh
NTFY_TOPIC=
NTFY_TOKEN=
"""
RADIO_LOCK = "/run/skyharbor/radio.lock"     # held while writing to a dongle or switching USB power
WATCHDOG_RESTART_GAP = 300        # seconds between restarts of the same decoder
WATCHDOG_NODATA_GAP = 1800        # seconds between no-data restarts of dump1090-fa


def radio_lock(wait):
    """As root: one program at a time may write to dongles, or restart decoders and switch USB power.
    Returns the open lock (kept until it's closed or the program ends), or None if it's busy."""
    os.makedirs(os.path.dirname(RADIO_LOCK), mode=0o755, exist_ok=True)
    f = open(RADIO_LOCK, "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        return f
    except OSError:
        f.close()
        return None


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


def wd_num(c, key):
    try:
        return int(float(c.get(key, "")))
    except ValueError:
        return int(WATCHDOG_DEFAULTS[key])


LOG_DIR = "/var/log"
JOURNAL_CONF = "/etc/systemd/journald.conf.d/skyharbor-persistent.conf"
JOURNAL_MAX = 200                # MB


def journal_limit():
    """MB the system journal may use: a third of the space that holds the logs, up to JOURNAL_MAX. Some Pis
    keep /var/log in memory, in as little as 50 MB, and share it with every other program's logs."""
    try:
        v = os.statvfs(LOG_DIR)
        return max(8, min(JOURNAL_MAX, v.f_blocks * v.f_frsize // 3000000))
    except OSError:
        return JOURNAL_MAX


def space_warnings():
    """For the Status page: what's wrong with the Pi's free space, if anything."""
    out = []
    try:
        card, logs = os.statvfs("/"), os.statvfs(LOG_DIR)
        size, free = card.f_blocks * card.f_frsize, card.f_bavail * card.f_frsize
        if free < min(1e9, size * 0.05):
            out.append("The Pi's card is nearly full: %.1f GB free of %.0f GB. Updates and settings can fail until you free some space." % (free / 1e9, size / 1e9))
        size, free = logs.f_blocks * logs.f_frsize, logs.f_bavail * logs.f_frsize
        if os.stat(LOG_DIR).st_dev != os.stat("/").st_dev and size and free < size * 0.1:
            out.append("The Pi's log space (/var/log) is nearly full: %.0f MB free of %.0f MB. New log entries can be lost. "
                       "The README's troubleshooting table says what to do." % (free / 1e6, size / 1e6))
    except OSError:
        pass
    return out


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


ALERT_FILE = os.path.join(WATCHDOG_DIR, "last-alert.json")     # written by root, readable by the status page
TEST_REQUEST = "skyharbor-testalert"
_alert = {"requested": 0.0}


def wd_alert(c, title, text, urgent=False, test=False):
    """Send a phone alert, and note for the Status page how that went."""
    topic = c.get("NTFY_TOPIC", "")
    if not topic:
        return
    url = c.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/") + "/" + urllib.parse.quote(topic)
    headers = {"Title": ("%s: %s" % (full_name(), title)).encode(),       # bytes, so any letters work
               "Priority": "high" if urgent else "default",
               "Tags": "warning" if urgent else "white_check_mark",
               "User-Agent": USER_AGENT}
    if c.get("NTFY_TOKEN"):
        headers["Authorization"] = "Bearer " + c["NTFY_TOKEN"]
    why = ""
    try:
        req = urllib.request.Request(url, data=text.encode(), headers=headers, method="POST")
        urllib.request.urlopen(req, timeout=10).close()
    except urllib.error.HTTPError as e:
        why = "ntfy refused it (error %d)" % e.code
    except (OSError, ValueError):
        why = "the Pi couldn't reach ntfy"
    if why:
        print("ntfy alert not sent: %s" % why)
    _note_alert({"time": time.time(), "title": title, "ok": not why, "why": why, "test": test})


def _note_alert(note):
    try:
        with open(ALERT_FILE + ".new", "w") as f:
            json.dump(note, f)
        os.chmod(ALERT_FILE + ".new", 0o644)
        os.replace(ALERT_FILE + ".new", ALERT_FILE)
    except OSError as e:
        print("alert not noted: %r" % e)


def send_test_alert():
    """Root helper: the Send test alert button."""
    c = wd_conf()
    if c.get("NTFY_TOPIC"):
        wd_alert(c, "Test", "SkyHarbor's phone alerts are working.", test=True)
    else:
        _note_alert({"time": time.time(), "title": "Test", "ok": False, "why": "phone alerts aren't set up", "test": True})


def last_alert():
    a = _load_json(ALERT_FILE)
    return a if isinstance(a, dict) and isinstance(a.get("time"), (int, float)) else None


def test_busy():
    last = last_alert()
    return time.time() - _alert["requested"] < 45 and not (last and last["time"] >= _alert["requested"])


def request_test():
    """Returns (http status, message)."""
    if not restart_ready():
        return 503, "Test alerts aren't set up on this Pi yet"
    with lock:
        wait = 10 - (time.time() - _alert["requested"])
        if test_busy() or wait > 0:
            return 429, "A test was just sent. Try again in a few seconds"
        before, _alert["requested"] = _alert["requested"], time.time()
    try:
        open(os.path.join(RESTART_DIR, TEST_REQUEST), "w").close()
    except OSError:
        _alert["requested"] = before
        return 503, "Couldn't pass the request on"
    return 200, "Sending..."


def alerts_data():
    """For the Status page: which radios send phone alerts, about what, and how each is doing. The ntfy
    topic isn't in here: whoever has it can read the alerts."""
    w = _load_json(WATCHDOG_STATUS)
    w = w if isinstance(w, dict) else {}
    quiet, trouble, st = w.get("quiet") or {}, w.get("trouble") or {}, status()
    radios = []
    for card in st["dongles"]:
        s, unit = card["serial"], card["service"]
        minutes, told = quiet.get(unit) or 0, trouble.get(s) or {}
        state, text = "ok", "OK now"
        if card.get("power_off") or card["port_off"]:
            state, text = "off", "Paused, because you turned it off"
        elif s in w.get("missing", []):
            state, text = "bad", "Gone from USB"
        elif s in w.get("not_watched", []):
            state, text = "off", "Paused, because its program is turned off"
        elif told.get("told") == "stopped":
            state, text = "bad", "Its program won't stay running"
        elif told.get("told") == "quiet":
            state, text = "bad", "Hears nothing"
        elif not card["usb_port"]:
            state, text = "wait", "Not found on USB. An alert follows if it stays that way"
        elif minutes and s not in w.get("heard", []) and card["last_age"] is None:
            state, text = "wait", "The silence alert starts once it hears something"
        radios.append({"name": card["name"], "quiet": minutes, "state": state, "text": text, "kind": "radio",
                       "at": told.get("at") if state == "bad" else None})
    d, told = st["drones"], w.get("drone") or {}
    if d:
        state, text = ("bad", "Not working") if told.get("told") else ("off", "Paused, because you turned it off") if drone_is_off() \
            else ("ok", "OK now") if d["state"] == "green" else ("wait", "Alerts start once the receiver is listening")
        radios.append({"name": "Drones", "quiet": 0, "state": state, "text": text, "kind": "drones", "at": told.get("at") if state == "bad" else None})
    d, told = st.get("gps"), w.get("gps") or {}
    if d:
        state, text = ("bad", "Not working") if told.get("told") else ("off", "Paused, because you turned it off") if gps_is_off() \
            else ("ok", "OK now") if d["state"] == "green" else ("wait", "Alerts start once it has a fix")
        radios.append({"name": "GPS", "quiet": 0, "state": state, "text": text, "kind": "gps", "at": told.get("at") if state == "bad" else None})
    fresh = time.time() - w.get("last_run", 0) < 180
    return {"on": bool(w.get("alerts")), "running": bool(fresh and w.get("enabled")), "last": last_alert(), "radios": radios,
            "can_test": bool(w.get("alerts")) and restart_ready(), "busy": test_busy(), "site": site_name(), "page_name": page_name()}


# ---------------------------------------------------------------- phone setup --
# "sudo python3 sdr_status.py --add-phone" (the installer runs it too) shows a QR code that opens a
# page on this Pi. It walks people through getting the ntfy app, subscribing and sending a test.
# The topic works like a password, so the page only gives it out for the code in the QR code, which
# stops working after PHONE_MINUTES or too many wrong tries.
PHONE_FILE = "/run/skyharbor/phone-setup.json"      # only root and the status page can read it
PHONE_MINUTES, PHONE_TRIES = 15, 20
CODE_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"     # nothing that looks like something else
_phone = {"code": "", "wrong": 0}


def qr_code(text):
    """A QR code as rows of True (dark) and False. Always version 4, level L, mask 0: up to 78 bytes."""
    data, n = text.encode(), 33
    if len(data) > 78:
        raise ValueError("too long for this QR code")
    bits = "0100" + format(len(data), "08b") + "".join(format(x, "08b") for x in data) + "0000"
    bits += "0" * (-len(bits) % 8)
    words = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)][:80]
    words += [(0xEC, 0x11)[i % 2] for i in range(80 - len(words))]
    exp, log, x = [0] * 512, [0] * 256, 1                    # error correction: Reed-Solomon, 20 bytes
    for i in range(255):
        exp[i] = exp[i + 255] = x
        log[x] = i
        x = x << 1 ^ (0x11D if x & 0x80 else 0)
    gen = [1]
    for i in range(20):
        gen = [(exp[log[a] + i] if a else 0) ^ b for a, b in zip([0] + gen, gen + [0])]
    rest = words + [0] * 20
    for i in range(80):
        if rest[i]:
            for j, g in enumerate(gen):
                rest[i + j] ^= exp[log[rest[i]] + log[g]] if g and j else 0
            rest[i] = 0
    stream = "".join(format(w, "08b") for w in words + rest[80:]) + "0" * 7
    m = [[None] * n for _ in range(n)]
    for r0, c0 in ((0, 0), (0, n - 7), (n - 7, 0)):          # the three big squares, with a light edge
        for r in range(max(0, r0 - 1), min(n, r0 + 8)):
            for c in range(max(0, c0 - 1), min(n, c0 + 8)):
                m[r][c] = max(abs(r - r0 - 3), abs(c - c0 - 3)) in (0, 1, 3)
    for r in range(24, 29):                                  # the small one
        for c in range(24, 29):
            m[r][c] = max(abs(r - 26), abs(c - 26)) != 1
    for i in range(8, n - 8):
        m[6][i] = m[i][6] = i % 2 == 0
    fmt = [x == "1" for x in "111011111000100"]              # says level L, mask 0
    for i in range(15):
        r, c = (8, (0, 1, 2, 3, 4, 5, 7, 8)[i]) if i < 8 else ((7, 5, 4, 3, 2, 1, 0)[i - 8], 8)
        m[r][c] = fmt[i]
        r, c = (n - 1 - i, 8) if i < 7 else (8, n - 15 + i)
        m[r][c] = fmt[i]
    m[n - 8][8] = True
    pos, up = 0, True
    for right in [c for c in range(n - 1, 0, -2) if c > 6] + [5, 3, 1]:
        for r in range(n - 1, -1, -1) if up else range(n):
            for c in (right, right - 1):
                if m[r][c] is None:
                    m[r][c] = (stream[pos] == "1") != ((r + c) % 2 == 0)
                    pos += 1
        up = not up
    return m


def qr_lines(text):
    """The QR code for a terminal, two rows to a line, black on white whatever the terminal's colors."""
    m = qr_code(text)
    wide = len(m) + 8
    rows = [[False] * wide] * 4 + [[False] * 4 + r + [False] * 4 for r in m] + [[False] * wide] * 5
    return ["\033[30;107m" + "".join({(0, 0): " ", (1, 0): "\u2580", (0, 1): "\u2584", (1, 1): "\u2588"}[bool(a), bool(b)]
                                     for a, b in zip(rows[i], rows[i + 1])) + "\033[0m" for i in range(0, len(rows) - 1, 2)]


def my_address():
    """This Pi's address on the home network. Nothing is sent: it only asks which way traffic would go."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as x:
            x.connect(("192.0.2.1", 9))
            return x.getsockname()[0]
    except OSError:
        return socket.gethostname() + ".local"


def set_wd_conf(key, value):
    """As root: change one line of the watchdog's settings and leave the rest alone."""
    with open(WATCHDOG_CONF) as f:
        lines = f.read().splitlines()
    at = [i for i, x in enumerate(lines) if x.split("=")[0].strip() == key]
    if at:
        lines[at[-1]] = "%s=%s" % (key, value)
    else:
        lines.append("%s=%s" % (key, value))
    fd = os.open(WATCHDOG_CONF + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(WATCHDOG_CONF + ".new", WATCHDOG_CONF)


def start_phone_setup():
    """As root: pick a topic if there isn't one yet, and make a new code. Returns the code."""
    topic = wd_conf().get("NTFY_TOPIC", "")
    if not topic:
        topic = "skyharbor-" + "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(16))
        set_wd_conf("NTFY_TOPIC", topic)
    c = wd_conf()
    code = "".join(secrets.choice(CODE_CHARS) for _ in range(6))
    os.makedirs(os.path.dirname(PHONE_FILE), mode=0o755, exist_ok=True)
    fd = os.open(PHONE_FILE + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"code": code, "until": time.monotonic() + PHONE_MINUTES * 60, "topic": topic,
                   "server": c.get("NTFY_SERVER") or "https://ntfy.sh", "sign_in": bool(c.get("NTFY_TOKEN"))}, f)
    try:
        page = os.stat("/run/sdr-status")                    # its folder belongs to the user the page runs as
        os.chown(PHONE_FILE + ".new", page.st_uid, page.st_gid)
    except OSError:
        pass
    os.replace(PHONE_FILE + ".new", PHONE_FILE)
    summary = _load_json(WATCHDOG_STATUS)
    if isinstance(summary, dict):
        _save_status(dict(summary, alerts=True))             # don't wait a minute to show that alerts are on
    return code


def add_phone():
    """sudo python3 sdr_status.py --add-phone : show a QR code that sets up alerts on a phone."""
    need_root("--add-phone")
    if not os.path.exists(WATCHDOG_CONF) or not os.path.exists(HELPER_PATH_UNIT):
        raise SystemExit("Run this first:  sudo python3 /opt/sdr-status/sdr_status.py --setup")
    code, began = start_phone_setup(), time.time()
    page = "http://%s:%d/phone" % (my_address(), PORT)
    print("\nScan this with your phone's camera. Your phone needs to be on the same home\nnetwork as this Pi.\n")
    try:
        print("\n".join(qr_lines(page + "?code=" + code)))
    except (ValueError, UnicodeEncodeError):
        print("(This terminal can't show the QR code.)")
    print("\nNo camera, or it won't scan? Open this on your phone:  %s\nand enter the code  %s\n\n"
          "The code works for %d minutes." % (page, code, PHONE_MINUTES))
    try:
        keys = open("/dev/tty")
    except OSError:
        return
    with keys:
        print("Waiting for your test alert... press Enter to skip.", flush=True)
        while time.time() - began < PHONE_MINUTES * 60:
            last = last_alert()
            if last and last.get("test") and last["time"] >= began:
                if last["ok"]:
                    print("The test alert was sent. If it's on your phone, you're done.")
                    return
                print("The test alert didn't go out: %s. Try again on your phone, or press Enter to skip." % last["why"], flush=True)
                began = time.time()
            if select.select([keys], [], [], 1)[0]:
                keys.readline()
                return


def phone_request(req):
    """The phone page's requests, which all need the code. Returns (http status, reply)."""
    now, data = time.monotonic(), _load_json(PHONE_FILE)
    live = isinstance(data, dict) and isinstance(data.get("code"), str) and now < data.get("until", 0)
    if live and data["code"] != _phone["code"]:
        _phone.update(code=data["code"], wrong=0)
    if not live or _phone["wrong"] >= PHONE_TRIES:
        return 410, {"message": "That code has run out. For a new one, run this on the Pi: "
                                "sudo python3 /opt/sdr-status/sdr_status.py --add-phone"}
    given = "".join(str(req.get("code") or "").upper().split())
    if not hmac.compare_digest(given.encode(), data["code"].encode()):
        _phone["wrong"] += 1
        return 403, {"message": "That code isn't right. Check it on the Pi's screen."}
    if req.get("action") == "test":
        code, message = request_test()
        return code, {"message": message}
    if req.get("action") == "result":
        last = last_alert()
        return 200, {"busy": test_busy(), "last": last if last and last.get("test") else None}
    return 200, {"server": data["server"], "topic": data["topic"], "sign_in": data["sign_in"], "name": page_name()}


# ---------------------------------------------------------------- USB ports ----
# The USB ports section of the Status page: a picture of this Pi's sockets with what's in
# each, and on a Pi 4 a button to turn one off. The page only leaves a request; the root
# helper acts on it.
# "Off" disconnects the port in Linux, so the Pi ignores whatever is plugged in. It can't
# cut one port's power: all four sockets share one power switch. Linux forgets it at a
# reboot, so PORTS_OFF_FILE remembers it, and skyharbor-ports.service and the watchdog
# turn the port off again.
PORTS_OFF_FILE = os.path.join(WATCHDOG_DIR, "ports-off.json")     # written by root only
# The end of an "off" request is the port_id() of what the page showed on that port.
PORT_RE = re.compile(r"skyharbor-port\.([1-4])\.(on|off)((?:\.[0-9a-f]{8}){0,24})\Z")
PORT_RESULT = "port-result.json"
USB_DEVICES = "/sys/bus/usb/devices"
# Where each model's sockets are, as you look into them with the board flat. Sockets 1 and 2
# are the pair next to the network port (top, bottom), 3 and 4 the other pair. Each has the
# names Linux gives a device plugged straight into it: USB 2 first, then USB 3.
BY_LAN = {1: "Next to the network port, top", 2: "Next to the network port, bottom",
          3: "Far from the network port, top", 4: "Far from the network port, bottom"}
BLUE_BLACK = {1: "Blue, top", 2: "Blue, bottom", 3: "Black, top", 4: "Black, bottom"}
LAYOUTS = [
    {"model": "Pi 4 Model B", "hub": ("1-1", "2109", "3431"), "lan": "right", "where": BLUE_BLACK, "blue": True,
     "usb": {1: ["1-1.1", "2-1"], 2: ["1-1.2", "2-2"], 3: ["1-1.3"], 4: ["1-1.4"]}, "switch": True},
    {"model": "Pi 5 Model B", "hub": ("usb3", "1d6b", "0002"), "lan": "left", "where": BLUE_BLACK, "blue": True,
     "usb": {1: ["3-1", "4-1"], 2: ["1-1", "2-1"], 3: ["1-2"], 4: ["3-2"]}, "switch": False},
    {"model": "Pi 3 Model B Plus", "hub": ("1-1", "0424", "2514"), "lan": "left", "where": BY_LAN, "blue": False,
     "usb": {1: ["1-1.1.2"], 2: ["1-1.1.3"], 3: ["1-1.3"], 4: ["1-1.2"]}, "switch": False},
    {"model": "Pi 3 Model B Rev", "hub": ("1-1", "0424", "9514"), "lan": "left", "where": BY_LAN, "blue": False,
     "usb": {1: ["1-1.2"], 2: ["1-1.3"], 3: ["1-1.4"], 4: ["1-1.5"]}, "switch": False},
    {"model": "Pi 2 Model B Rev", "hub": ("1-1", "0424", "9514"), "lan": "left", "where": BY_LAN, "blue": False,
     "usb": {1: ["1-1.2"], 2: ["1-1.3"], 3: ["1-1.4"], 4: ["1-1.5"]}, "switch": False},
]
PORT_STOPS = {"dump1090-fa": "Airplanes", "dump978-fa": "UAT aircraft and ground stations",
              "ais-catcher": "Ships", APRS_SERVICE: "APRS stations"}
_port = {"requested": 0.0}


def port_layout():
    """This Pi's entry in LAYOUTS, or None for a model that isn't there."""
    model = _model()
    return next((x for x in LAYOUTS if x["model"] in model), None)


def ports_supported():
    """The model is known, and its USB hub is the one that LAYOUTS describes."""
    lay = port_layout()
    if not lay:
        return False
    hub = os.path.join(USB_DEVICES, lay["hub"][0])
    return (read(hub + "/idVendor"), read(hub + "/idProduct")) == lay["hub"][1:]


def ports_switchable():
    """Only on a Pi 4 Model B so far. On a Pi 2 or 3, turning one port off can cut them all."""
    lay = port_layout()
    return bool(lay and lay["switch"])


def _port_parent(name):
    """The hub and port number behind a socket's name: 1-1.2 is port 2 of 1-1, 3-1 is port 1 of usb3."""
    hub, _, port = name.rpartition("." if "." in name else "-")
    return (hub if "." in name else "usb" + hub), int(port)


def port_switches(n):
    """The files that turn a socket off: its USB 2 side, then (blue sockets) its USB 3 side."""
    paths = []
    for name in port_layout()["usb"][n] if ports_switchable() else ():
        hub, port = _port_parent(name)
        intf = hub[3:] + "-0:1.0" if hub.startswith("usb") else hub + ":1.0"
        paths.append(os.path.join(USB_DEVICES, "%s/%s-port%d/disable" % (intf, hub, port)))
    return [p for p in paths if os.path.exists(p)]


def port_of(usb_port):
    """The socket (1-4) that a USB device such as 1-1.2 or 1-1.3.4 is on, or None."""
    lay = port_layout()
    return next((n for n, names in (lay["usb"].items() if lay else ())
                 if any(usb_port == x or (usb_port or "").startswith(x + ".") for x in names)), None)


def port_devices(n):
    """USB devices on a socket, the one plugged straight into it first."""
    names = [os.path.basename(d) for d in glob.glob(USB_DEVICES + "/*") if ":" not in d]
    return sorted((x for x in names if port_of(x) == n), key=lambda x: (x.count("."), x))


def port_id(n):
    """Which devices are on a socket, as one short code each ("" if there are none). It's made from
    the vendor, product and serial, not the device number: that changes at every reconnect."""
    return devices_id(port_devices(n))


def devices_id(names):
    """port_id() for any list of USB devices."""
    codes = []
    for name in names:
        path = os.path.join(USB_DEVICES, name)
        product, serial, vendor = (read(path + "/" + x) for x in ("idProduct", "serial", "idVendor"))
        if vendor:                       # read last: if it's blank, the device went away meanwhile
            codes.append(hashlib.sha256(("%s:%s:%s" % (vendor, product, serial)).encode()).hexdigest()[:8])
    return ".".join(sorted(codes))


def port_changed(n, shown):
    """Why a socket can't be turned off (it has something the page didn't show), or "".
    Something that has gone is fine: a failing stick comes and goes."""
    return newly_there(port_id(n), shown) and "What's plugged into port %d has changed, so it was left on. Check it and try again." % n


def newly_there(now, shown):
    """"new" if now, a port_id(), has a device that shown doesn't, or ""."""
    more = collections.Counter(filter(None, now.split("."))) - collections.Counter(shown.split("."))
    return "new" if more else ""


def port_protected(n):
    """Why this socket must stay on (a drive or the network is on it), or ""."""
    return protected(lambda part: port_of(part) == n)


def protected(is_here):
    """port_protected() for any place: is_here says whether a USB device such as 1-1.2 is on it."""
    def on_port(path):
        return any(is_here(part) for part in os.path.realpath(path).split("/"))
    if any(on_port(b) for b in glob.glob("/sys/block/*")):
        return "A USB drive is on this port, so it stays on."
    if any(on_port(i) for i in glob.glob("/sys/class/net/*")):
        return "A network adapter is on this port, so it stays on."
    return ""


def load_ports_off():
    """{port: {"since", "name", "pic", "serials"}} for the ports turned off from the page."""
    data = _load_json(PORTS_OFF_FILE)
    if not isinstance(data, dict) or not ports_switchable():     # or the SD card moved to another model
        return {}
    return {int(k): v for k, v in data.items() if k in ("1", "2", "3", "4") and isinstance(v, dict)}


def save_ports_off(off):
    os.makedirs(WATCHDOG_DIR, exist_ok=True)
    os.chmod(WATCHDOG_DIR, 0o755)
    with open(PORTS_OFF_FILE + ".new", "w") as f:
        json.dump({str(k): v for k, v in off.items()}, f)
    os.chmod(PORTS_OFF_FILE + ".new", 0o644)
    os.replace(PORTS_OFF_FILE + ".new", PORTS_OFF_FILE)


def off_serials():
    return {s for p in list(load_ports_off().values()) + load_sockets_off() for s in p.get("serials", [])}


def forget_moved(usb):
    """As root: a radio seen on another socket no longer belongs to the one that's off, so the
    watchdog looks after it again. usb is {serial: usb_list() entry}."""
    off, moved = load_ports_off(), False
    for n, p in off.items():
        stay = [s for s in p.get("serials", []) if s not in usb or port_of(usb[s]["usb_port"]) == n]
        if stay != p.get("serials", []):
            p["serials"], moved = stay, True
    if moved:
        save_ports_off(off)
    off, moved = load_sockets_off(), False
    for e in off:
        here = socket_path(e)
        stay = [s for s in e.get("serials", []) if s not in usb or (here and on_socket(usb[s]["usb_port"], here))]
        if stay != e.get("serials", []):
            e["serials"], moved = stay, True
    if moved:
        save_sockets_off(off)


def spot_taken(usb_port):
    """True if something is plugged in at this USB path now, such as 1-1.2 or 1-1.3.4.
    A blue socket has two paths, one for USB 2 and one for USB 3 devices, so it looks at both."""
    names = port_layout()["usb"][port_of(usb_port)]
    rest = next(usb_port[len(x):] for x in names if usb_port == x or usb_port.startswith(x + "."))
    return any(os.path.exists(os.path.join(USB_DEVICES, x + rest)) for x in names)


def _write_switch(path, value):
    with open(path, "w") as f:
        f.write(value)


def port_set(n, on):
    """As root: connect or disconnect a socket. Returns True if every side took it."""
    return _set_switches(port_switches(n), on)


def apply_ports_off():
    """As root: turn off again the ports that were off (after a reboot or a USB power cycle)."""
    off = load_ports_off()
    if not ports_supported():                  # none are ever off unless this Pi can switch them
        return
    for n in sorted(off):
        why = port_protected(n)
        if why:
            print("port %d left on: %s" % (n, why))
        elif not port_set(n, False):
            print("port %d couldn't be turned off" % n)
    apply_sockets_off()


class _CtrlTransfer(ctypes.Structure):
    _fields_ = [("bRequestType", ctypes.c_uint8), ("bRequest", ctypes.c_uint8), ("wValue", ctypes.c_uint16),
                ("wIndex", ctypes.c_uint16), ("wLength", ctypes.c_uint16), ("timeout", ctypes.c_uint32),
                ("data", ctypes.c_void_p)]


def ports_connected():
    """As root: sockets where the hub feels something plugged in, even if it never answers.
    Asks only the hub (a standard "get port status"), never the radios."""
    found = set()
    code = (3 << 30) | (ctypes.sizeof(_CtrlTransfer) << 16) | (ord("U") << 8)      # USBDEVFS_CONTROL
    for n, names in port_layout()["usb"].items():
        hub, port = _port_parent(names[0])
        hub = os.path.join(USB_DEVICES, hub)
        try:
            fd = os.open("/dev/bus/usb/%03d/%03d" % (int(read(hub + "/busnum")), int(read(hub + "/devnum"))), os.O_RDWR)
        except (OSError, ValueError):
            continue
        try:
            buf = ctypes.create_string_buffer(4)
            fcntl.ioctl(fd, code, _CtrlTransfer(0xA3, 0, 0, port, 4, 1000, ctypes.addressof(buf)))
            if buf.raw[0] & 1:
                found.add(n)
        except OSError:
            pass
        finally:
            os.close(fd)
    return found


def _job_for(serial):
    return next((d for d in DONGLES if d["serial"] == serial), None)


def describe_port(n, radios, connected=()):
    """What's on a socket: name, short name for the picture, serial, kind and what stops without it."""
    return describe_devices(port_devices(n), radios, n in connected)


def is_gps(dev, card=None):
    """True if this USB device is a GPS: the one SkyHarbor reads, or one that says it's a GPS."""
    path = os.path.join(USB_DEVICES, dev)
    if read(path + "/idVendor") == "1546" or re.search(r"\b(gps|gnss|u-?blox)\b", read(path + "/product"), re.I):      # 1546 is u-blox
        return True
    tty = os.path.basename(os.path.realpath(card["port"])) if card and card.get("port") else ""
    return bool(tty and (glob.glob("%s:*/%s" % (path, tty)) or glob.glob("%s:*/tty/%s" % (path, tty))))


def describe_devices(devs, radios, connected=False):
    """describe_port() for any list of USB devices, the one plugged straight in first."""
    if not devs:
        if connected:
            return {"name": "Something that doesn't answer", "pic": "Unknown", "serial": "", "kind": "bad", "warn": "",
                    "text": "Plugged in, but the Pi can't identify it", "serials": []}
        return {"name": "Nothing found", "pic": "Empty", "serial": "", "kind": "empty", "warn": "",
                "text": "No device detected", "serials": []}
    first, path = devs[0], os.path.join(USB_DEVICES, devs[0])
    here = [radios[x] for x in devs if x in radios]
    out = {"serial": "", "kind": "other", "text": "Connected", "serials": [u["eff"] for u in here if u["eff"]]}
    jobs = [j for j in (_job_for(s) for s in out["serials"]) if j]
    stops = [PORT_STOPS.get(j.get("service"), j["name"]) for j in jobs]
    if read(path + "/bDeviceClass") == "09":
        names = [j["name"] for j in jobs]
        extra = sum(1 for x in devs[1:] if read(os.path.join(USB_DEVICES, x, "bDeviceClass")) != "09") - len(names)
        if extra > 0:
            names.append("%d other device%s" % (extra, "" if extra == 1 else "s"))
        out.update(name="USB hub", pic="Hub", text=", ".join(names) or "Nothing on it",
                   warn="Everything on this hub will disconnect%s until you turn this port back on."
                        % (" (%s)" % ", ".join(names) if names else ""))
    elif first in radios:
        out["serial"] = radios[first]["eff"]
        if jobs:
            out.update(name="%s · %s" % (jobs[0]["name"], jobs[0].get("band", "")), pic=jobs[0]["name"],
                       warn="%s will stop until you turn this port back on." % stops[0])
        else:
            out.update(name="Radio without a job", pic="Radio", text="Set it up in Radio setup", warn="")
    elif (read(path + "/idVendor"), read(path + "/idProduct")) == ESP32_USB:
        drone = drones_installed()
        out.update(name="Drone receiver" if drone else "ESP32-S3 board", pic="Drones" if drone else "ESP32",
                   warn="Drones will stop until you turn this port back on." if drone
                        else "This board will disconnect until you turn this port back on.")
    elif is_gps(first, gps_card()):
        gps = gps_card()
        out.update(name="GPS receiver", pic="GPS", warn="The GPS and its time will stop until you turn this port back on." if gps
                   else "The GPS will disconnect until you turn this port back on.")
        if gps and gps["label"] in ("FIX", "NO FIX YET"):
            out.update(kind="ok" if gps["state"] == "green" else "bad", text="%d satellites" % gps["in_use"] if gps["state"] == "green" else "No fix")
    else:
        name = read(path + "/product")[:40] or "USB device"
        out.update(name=name, pic="Device", warn="%s will disconnect until you turn this port back on." % name)
    return out


_seen = {"ports": {}, "hubs": {}}      # what was last on each port, for while its power or data is off


def radio_state(d, cards):
    """Put how a radio is doing, from its status card, in its describe_port() entry."""
    if d["kind"] == "other" and d["serial"] in cards:
        c = cards[d["serial"]]
        d["kind"] = "ok" if c["state"] == "green" else "bad"
        d["text"] = {"green": "Receiving", "red": "Waiting for a replug"}.get(
            c["state"], "No signal" if c["service_state"] == "active" else "Its decoder isn't running")


def ports_data():
    """For the status page (runs unprivileged)."""
    if not ports_supported():
        return {"show": False}
    off, radios = load_ports_off(), {u["usb_port"]: u for u in usb_list()}
    connected = (_load_json(WATCHDOG_STATUS) or {}).get("connected", [])
    cards = {c["serial"]: c for c in status()["dongles"]}
    result = _load_json(os.path.join(RUN_DIR, PORT_RESULT))
    if not isinstance(result, dict) or time.time() - result.get("time", 0) > 60:
        result = None
    ports, lay, switch, power = [], port_layout(), ports_switchable(), load_power()
    for n, where in lay["where"].items():
        d = describe_port(n, radios, connected)
        if power:                                   # show what was there before the power went off
            d.update(_seen["ports"].get(n) or {}, kind="empty", text="No power")
        elif n not in off:
            _seen["ports"][n] = {"name": d["name"], "pic": d["pic"], "serial": d["serial"]}
        saved = off.get(n)
        if saved and not port_devices(n):
            d.update(name=saved.get("name") or "Nothing found", pic=saved.get("pic") or "Empty",
                     serial=(saved.get("serials") or [""])[0], text="Off: turned off from this page")
        elif saved:
            d["text"] = port_protected(n) or "Being turned off"
        else:
            radio_state(d, cards)
        locked = "" if saved or not switch else port_protected(n)
        ports.append({"n": n, "where": where, "name": d["name"], "pic": d["pic"], "serial": d["serial"],
                      "kind": d["kind"], "text": d["text"], "id": port_id(n), "warn": d.get("warn", ""), "on": not saved, "locked": locked,
                      "blue": lay["blue"] and n < 3})
    return {"show": True, "ports": ports, "model": _model().split(" Rev")[0], "lan": lay["lan"], "switch": switch,
            "can": switch and restart_ready() and all(port_switches(n) for n in lay["usb"]),
            "busy": _port_busy(result), "result": result,
            "hubs": hubs_data(radios, cards, switch, off, power), "power": power_data() if switch else None, "hint": moved_hint(off, radios)}


def _port_busy(result):
    asked = _port["requested"]
    return time.time() - asked < 60 and not (result and result.get("time", 0) >= asked)


def request_port(n, on, shown=""):
    """shown is the port_id() the page had when it asked. Returns (http status, message)."""
    if n not in (1, 2, 3, 4) or isinstance(n, bool):
        return 400, "Unknown port"
    if not ports_supported() or not port_switches(n):
        return 503, "This Pi can't turn single ports off"
    if not restart_ready():
        return 503, "The port buttons aren't set up on this Pi yet"
    if not on and port_protected(n):
        return 409, port_protected(n)
    name = "skyharbor-port.%d.%s" % (n, "on" if on else "off" + ("." + shown if shown else ""))
    if not PORT_RE.match(name):
        return 400, "Unknown request"
    if not on and port_changed(n, shown):
        return 409, port_changed(n, shown)
    return _port_request(name, "Turning port %d's data %s..." % (n, "on" if on else "off"))


def _port_request(name, done):
    """Leave a request to switch something for the root helper. Returns (http status, message)."""
    if load_power():
        return 409, "The Pi's USB power is off. Power it back on first."
    with lock:
        result = _load_json(os.path.join(RUN_DIR, PORT_RESULT))
        if _port_busy(result if isinstance(result, dict) else None):
            return 429, "Still switching a port; try again in a moment"
        before, _port["requested"] = _port["requested"], time.time()
    try:
        open(os.path.join(RESTART_DIR, name), "w").close()
    except OSError:
        _port["requested"] = before
        return 503, "Couldn't pass the request on"
    return 200, done


def switch_port(n, on, shown=""):
    """Root helper: turn a socket on or off and remember it. shown is the port_id() the page had
    when it asked: anything else there now stays on. Returns (ok, message)."""
    if not ports_supported() or not port_switches(n):
        return False, "This Pi can't turn single ports off."
    if load_power():
        return False, "The Pi's USB power is off. Power it back on first."
    off = load_ports_off()
    if not on:
        why = port_protected(n)
        if why:
            return False, why
        if n in off:
            return port_set(n, False), "Port %d's data is off." % n
        d = describe_port(n, {u["usb_port"]: u for u in usb_list()}, ports_connected())
        serials = set(d["serials"])
        # A radio that dropped off this port earlier is expected to be missing too, unless
        # something else has its place now: then it was taken out, or it's a fault to report.
        here = {u["eff"] for u in usb_list()}
        for s, last in ((_load_json(WATCHDOG_STATE) or {}).get("ports") or {}).items():
            if port_of(last) == n and s not in here and not spot_taken(last):
                serials.add(s)
        why = port_changed(n, shown)                 # last, so nothing can slip in while it looks
        if why:
            return False, why
        # Remember it first, so the watchdog never takes this for a dropped radio.
        off[n] = {"since": time.time(), "name": d["name"], "pic": d["pic"], "serials": sorted(serials)}
        save_ports_off(off)
        if not port_set(n, False):
            del off[n]
            save_ports_off(off)
            port_set(n, True)
            return False, "Port %d couldn't be turned off." % n
        wd_log("PORT OFF", "Port %d (%s): data turned off from the Status page" % (n, d["name"]), pi_health())
        return True, "Port %d's data is off." % n
    was = off.pop(n, None)
    save_ports_off(off)
    if not port_set(n, True):
        if was:
            off[n] = was
            save_ports_off(off)
            port_set(n, False)
        return False, "Port %d couldn't be turned on." % n
    for _ in range(10):                              # give it time to connect
        time.sleep(1)
        if port_devices(n):
            time.sleep(2)
            break
    apply_sockets_off()                              # a hub that comes back has all its sockets on
    restarted = restart_radios(lambda u: port_of(u["usb_port"]) == n)
    wd_log("PORT ON", "Port %d: data turned on from the Status page" % n, pi_health())
    if restarted:
        return True, "Port %d's data is on, and %s restarted." % (n, " and ".join(restarted))
    return True, "Port %d's data is on%s." % (n, "" if port_devices(n) else ", but no device has connected")


# ---------------------------------------------------------------- USB hubs -----
# A hub plugged into one of the Pi's sockets is drawn next to them, with all its own sockets.
# A 7-port hub is usually two 4-port chips, one plugged into the other inside the case; those
# are shown as one hub. Sockets are numbered in the order the chips have them, which may run
# either way along the case, so the page has a Flip button.
# Turning a socket off works like a Pi port: it disconnects the data. The hub's own supply
# usually keeps the stick powered. What's off is remembered by hub model and place on the hub,
# so it still counts if the hub is moved to another Pi port.
SOCKETS_OFF_FILE = os.path.join(WATCHDOG_DIR, "sockets-off.json")     # written by root only
SOCKET_RE = re.compile(r"skyharbor-socket\.([0-9]+-[0-9]+(?:\.[0-9]+){1,6})\.(on|off)((?:\.[0-9a-f]{8}){0,20})\Z")


def _hub_model(name):
    path = os.path.join(USB_DEVICES, name)
    return "%s:%s" % (read(path + "/idVendor"), read(path + "/idProduct"))


def _hub_ports(name):
    """How many ports a hub chip has, or 0 if this isn't a hub."""
    path = os.path.join(USB_DEVICES, name)
    try:
        return min(int(read(path + "/maxchild")), 16) if read(path + "/bDeviceClass") == "09" else 0
    except ValueError:
        return 0


def _hub_sockets(chip):
    """The names a device gets in each of a hub's sockets, in order, looking through the chips inside it."""
    out = []
    for i in range(1, _hub_ports(chip) + 1):
        name = "%s.%d" % (chip, i)
        if name.count(".") < 6 and _hub_ports(name) and _hub_model(name) == _hub_model(chip):
            out += _hub_sockets(name)
        else:
            out.append(name)
    return out


def usb_hubs():
    """{Pi port: {"name": "1-1.2", "id": "045b:0209", "sockets": ["1-1.2.1", ...]}} for hubs plugged into the Pi."""
    out = {}
    for n, names in port_layout()["usb"].items() if ports_supported() else ():
        name = names[0]
        if _hub_ports(name):
            out[n] = {"name": name, "id": _hub_model(name), "sockets": _hub_sockets(name)}
    return out


def hub_usb(n):
    """How the hub on a Pi port is connected: 3 if it has a USB 3 side there, else 2. A USB 3 hub
    on a black port, or on a USB 2 cable, runs as USB 2."""
    return 3 if any(_hub_ports(x) for x in port_layout()["usb"][n][1:]) else 2


def _usb3_twin(name):
    """Where a USB 3 device on this hub socket would be (1-1.2.3 is 2-2.3), or "" if the hub has no matching USB 3 side."""
    n = port_of(name)
    names = port_layout()["usb"].get(n, []) if n else []
    if len(names) < 2 or not name.startswith(names[0] + "."):
        return ""
    twin = names[1] + name[len(names[0]):]
    chip, chip3 = name.rpartition(".")[0], twin.rpartition(".")[0]
    return twin if _hub_ports(chip3) and _hub_ports(chip3) == _hub_ports(chip) else ""


def on_socket(dev, name):
    """True if a USB device is on this hub socket, or on something plugged into it."""
    return any(x and (dev == x or (dev or "").startswith(x + ".")) for x in (name, _usb3_twin(name)))


def socket_devices(name):
    names = [os.path.basename(d) for d in glob.glob(USB_DEVICES + "/*") if ":" not in d]
    return sorted((x for x in names if on_socket(x, name)), key=lambda x: (x.count("."), x))


def socket_switches(name):
    """The files that turn a hub's socket off: its USB 2 side, then its USB 3 side if there is one."""
    paths = []
    for x in (name, _usb3_twin(name)):
        if x:
            hub, _, port = x.rpartition(".")
            paths.append(os.path.join(USB_DEVICES, "%s:1.0/%s-port%s/disable" % (hub, hub, port)))
    return [p for p in paths if os.path.exists(p)]


def hub_can_switch(chip):
    """As root: True if this hub chip says it can switch each port by itself (from its hub descriptor)."""
    path = os.path.join(USB_DEVICES, chip)
    code = (3 << 30) | (ctypes.sizeof(_CtrlTransfer) << 16) | (ord("U") << 8)      # USBDEVFS_CONTROL
    try:
        fd = os.open("/dev/bus/usb/%03d/%03d" % (int(read(path + "/busnum")), int(read(path + "/devnum"))), os.O_RDWR)
    except (OSError, ValueError):
        return False
    try:
        buf = ctypes.create_string_buffer(16)
        fcntl.ioctl(fd, code, _CtrlTransfer(0xA0, 6, 0x2900, 0, 16, 1000, ctypes.addressof(buf)))
        return buf.raw[1] == 0x29 and buf.raw[3] & 3 == 1
    except OSError:
        return False
    finally:
        os.close(fd)


def switchable_hubs():
    """As root: the models of the hubs behind the Pi's ports that can switch single sockets."""
    chips = {x.rpartition(".")[0] for h in usb_hubs().values() for x in h["sockets"]} if ports_switchable() else set()
    can = {c: hub_can_switch(c) for c in chips}
    return sorted({_hub_model(c) for c in chips} - {_hub_model(c) for c in chips if not can[c]})


def load_sockets_off():
    """[{"hub", "at", "port", "name", "pic", "serials"}] for the hub sockets turned off from the page."""
    data = _load_json(SOCKETS_OFF_FILE)
    if not isinstance(data, list) or not ports_switchable():
        return []
    return [e for e in data if isinstance(e, dict) and isinstance(e.get("hub"), str) and isinstance(e.get("at"), str)]


def save_sockets_off(off):
    os.makedirs(WATCHDOG_DIR, exist_ok=True)
    os.chmod(WATCHDOG_DIR, 0o755)
    with open(SOCKETS_OFF_FILE + ".new", "w") as f:
        json.dump(off, f)
    os.chmod(SOCKETS_OFF_FILE + ".new", 0o644)
    os.replace(SOCKETS_OFF_FILE + ".new", SOCKETS_OFF_FILE)


def socket_path(entry, hubs=None):
    """Where a saved socket is now, such as 1-1.2.1.3, or "" if its hub isn't plugged in. The hub
    counts wherever it is, unless there are two of that model: then only the one on the same port."""
    hubs = usb_hubs() if hubs is None else hubs
    same = {n: h for n, h in hubs.items() if h["id"] == entry["hub"]}
    h = same.get(entry.get("port")) or (next(iter(same.values())) if len(same) == 1 else None)
    name = h["name"] + entry["at"] if h else ""
    return name if h and name in h["sockets"] else ""


def find_socket(name):
    """The hub (with its Pi port as "port") that has this socket, or None."""
    return next((dict(h, port=n) for n, h in usb_hubs().items() if name in h["sockets"]), None)


def socket_protected(name):
    why = protected(lambda part: on_socket(part, name))
    return why.replace("this port", "this socket")


def _set_switches(paths, on):
    want, ok = "0" if on else "1", True
    for p in paths:
        try:
            if read(p) != want:
                _write_switch(p, want)
            ok = ok and read(p) == want
        except OSError:
            ok = False
    return bool(paths) and ok


def apply_sockets_off():
    """As root: turn off again the hub sockets that were off. They come back on with a reboot, a
    power cycle, or when the hub is replugged."""
    hubs = usb_hubs()
    for e in load_sockets_off():
        name = socket_path(e, hubs)
        if not name:
            continue
        why = socket_protected(name)
        if why:
            print("socket %s left on: %s" % (name, why))
        elif not _set_switches(socket_switches(name), False):
            print("socket %s couldn't be turned off" % name)


def hub_own(h, saved):
    """The "has its own power supply" box for a hub. Until you've changed it, it's the hub's own word, which isn't always right."""
    mine = saved.get(h["id"])
    if isinstance(mine, dict) and isinstance(mine.get("own"), bool):
        return mine["own"]
    try:
        return bool(int(read(os.path.join(USB_DEVICES, h["name"], "bmAttributes")), 16) & 0x40)
    except ValueError:
        return False


def powered_hubs():
    """The Pi ports that have a hub with its own power supply, going by the box on the Status page."""
    saved = {}
    for path in (PAGE_SETTINGS, SETTINGS_FILE):         # the watchdog is root, without the page's own folder
        d = _load_json(path)
        if isinstance(d, dict) and isinstance(d.get("hubs"), dict):
            saved = d["hubs"]
            break
    return {n for n, h in usb_hubs().items() if hub_own(h, saved)}


def reset_plan(port, tries):
    """How the watchdog should reset a radio that dropped off this USB port: "power" (switch the Pi's USB
    power, which every radio feels), a list of switch files (reset only the socket it was in), or None
    (only a person can help). Without a hub that has its own supply it's always "power"."""
    powered = powered_hubs()
    if not powered:
        return "power"
    n = next((k for k, names in port_layout()["usb"].items() if port in names), None)
    hub = None if n else find_socket(port or "")
    if not n and not hub:                    # its hub has gone or moved: leave what still works alone
        return None
    paths = []
    if n and not port_devices(n):
        paths = port_switches(n)
    elif hub and not socket_devices(port) and ports_switchable() and hub_can_switch(port.rpartition(".")[0]):
        paths = socket_switches(port)
    if hub and hub["port"] in powered:       # the Pi can't cut this one's power, so switching it would only disturb the others
        return paths or None
    return paths if paths and not tries else "power"


def reset_sockets(c, plans):
    """As root: turn only these sockets off for a while and on again."""
    paths = [p for plan in plans for p in plan]

    def stop(*_):
        raise SystemExit("stopped")
    old = signal.signal(signal.SIGTERM, stop)           # so stopping the service still turns them back on
    off = max(5, min(wd_num(c, "POWER_OFF_SECONDS"), 60))
    try:
        ok = _set_switches(paths, False)
        time.sleep(off)
    finally:
        if not _set_switches(paths, True):
            time.sleep(3)
            _set_switches(paths, True)
        signal.signal(signal.SIGTERM, old)
    return "only its own USB socket off %d s" % off if ok else "its USB socket didn't take the reset"


def hubs_data(radios, cards, switch, ports_off=(), power=None):
    """For the status page: each hub with its sockets. A hub that's away because its power or its
    port's data is off is shown as it was, with "gone" set."""
    out, hubs = [], usb_hubs()
    off = {socket_path(e, hubs): e for e in load_sockets_off()}
    can = (_load_json(WATCHDOG_STATUS) or {}).get("hub_switch") or []
    saved = load_settings().get("hubs")
    saved = saved if isinstance(saved, dict) else {}
    for n, h in hubs.items():
        sockets = []
        for i, name in enumerate(h["sockets"], 1):
            devs, e = socket_devices(name), off.get(name)
            d = describe_devices(devs, radios)
            if e and not devs:
                d.update(name=e.get("name") or "Nothing found", pic=e.get("pic") or "Empty",
                         serial=(e.get("serials") or [""])[0], text="Data turned off from this page")
            elif e:
                d["text"] = socket_protected(name) or "Being turned off"
            else:
                radio_state(d, cards)
            chip = name.rpartition(".")[0]
            sockets.append({"n": i, "usb_port": name, "name": d["name"], "pic": d["pic"], "serial": d["serial"], "kind": d["kind"],
                            "text": d["text"], "id": devices_id(devs), "on": not e, "used": bool(devs),
                            "warn": d.get("warn", "").replace("this port", "this socket"),
                            "locked": "" if e or not switch else socket_protected(name),
                            "can": bool(switch and restart_ready() and _hub_model(chip) in can and socket_switches(name))})
        mine = saved.get(h["id"])
        mine = mine if isinstance(mine, dict) else {}
        out.append({"port": n, "id": h["id"], "usb": hub_usb(n), "sockets": sockets, "flip": mine.get("flip") is True, "gone": False,
                    "own": hub_own(h, saved)})
        _seen["hubs"][n] = out[-1]
    for n, h in list(_seen["hubs"].items()):
        if n in hubs:
            continue
        if not power and n not in ports_off:
            del _seen["hubs"][n]                    # it was unplugged
            continue
        out.append(dict(h, gone=True, sockets=[dict(x, kind="empty" if x["kind"] == "empty" else "bad", id="",
                                                    text="No power" if power else "Offline") for x in h["sockets"]]))
    return sorted(out, key=lambda h: h["port"])


def usb_place(usb_port, hubs):
    """Where a radio is in words, such as "Port 4" or "Hub, socket 3", or "" if this Pi isn't drawn."""
    n = port_of(usb_port)
    if not n:
        return ""
    if n in hubs:
        i = next((i for i, x in enumerate(hubs[n]["sockets"], 1) if on_socket(usb_port, x)), 0)
        if i:
            return "Hub%s, socket %d" % (" on port %d" % n if len(hubs) > 1 else "", i)
    return "Port %d" % n


def moved_hint(off, radios):
    """If every radio has gone and some Pi ports are off, the hub may have been moved to one of those."""
    serials = {d["serial"] for d in DONGLES}
    if not off or load_power() or not serials - off_serials() or serials & {u["eff"] for u in radios.values()}:
        return ""
    names = [str(n) for n in sorted(off)]
    return "No radios found. Did you move the hub or a stick? %s set to Data Off." % (
        "Port %s is" % names[0] if len(names) == 1 else "Ports %s and %s are" % (", ".join(names[:-1]), names[-1]))


def save_hub(hub, key, value):
    """The page's Flip button and "own power supply" box. Returns (http status, message)."""
    if key not in ("flip", "own") or not isinstance(value, bool) or hub not in {h["id"] for h in usb_hubs().values()}:
        return 400, "Unknown request"
    try:
        settings = load_settings()
        hubs = settings.get("hubs") if isinstance(settings.get("hubs"), dict) else {}
        hubs[hub] = dict(hubs[hub] if isinstance(hubs.get(hub), dict) else {}, **{key: value})
        settings["hubs"] = hubs
        save_settings(settings)
    except OSError:
        return 503, "Couldn't save the setting"
    return 200, "Saved"


def request_socket(name, on, shown=""):
    """Like request_port(), for a hub's socket such as 1-1.2.1.3."""
    if not find_socket(name):
        return 400, "Unknown socket"
    if not ports_switchable() or not socket_switches(name):
        return 503, "This hub can't turn single sockets off"
    if not restart_ready():
        return 503, "The port buttons aren't set up on this Pi yet"
    if not on and socket_protected(name):
        return 409, socket_protected(name)
    req = "skyharbor-socket.%s.%s" % (name, "on" if on else "off" + ("." + shown if shown else ""))
    if not SOCKET_RE.match(req):
        return 400, "Unknown request"
    if not on and newly_there(devices_id(socket_devices(name)), shown):
        return 409, "What's plugged into this socket has changed, so it was left on. Check it and try again."
    return _port_request(req, "Turning the socket's data %s..." % ("on" if on else "off"))


def switch_socket(name, on, shown=""):
    """Root helper: like switch_port(), for a hub's socket. Returns (ok, message)."""
    hub = find_socket(name)
    paths = socket_switches(name) if hub and ports_switchable() else []
    if not paths:
        return False, "That socket can't be turned off."
    if load_power():
        return False, "The Pi's USB power is off. Power it back on first."
    label = "Hub socket %d" % (hub["sockets"].index(name) + 1)
    off = load_sockets_off()
    mine = [e for e in off if socket_path(e) == name]
    rest = [e for e in off if e not in mine]
    if not on:
        if mine:
            return _set_switches(paths, False), "%s's data is off." % label
        why = socket_protected(name)
        if why:
            return False, why
        if not hub_can_switch(name.rpartition(".")[0]):
            return False, "This hub can't turn single sockets off."
        devs = socket_devices(name)
        d = describe_devices(devs, {u["usb_port"]: u for u in usb_list()})
        serials, here = set(d["serials"]), {u["eff"] for u in usb_list()}
        for s, last in ((_load_json(WATCHDOG_STATE) or {}).get("ports") or {}).items():
            if on_socket(last, name) and s not in here and not devs:         # it dropped off here earlier
                serials.add(s)
        if newly_there(devices_id(socket_devices(name)), shown):
            return False, "What's plugged into this socket has changed, so it was left on. Check it and try again."
        # Remember it first, so the watchdog never takes this for a dropped radio.
        save_sockets_off(rest + [{"hub": hub["id"], "at": name[len(hub["name"]):], "port": hub["port"], "since": time.time(),
                                  "name": d["name"], "pic": d["pic"], "serials": sorted(serials)}])
        ok = _set_switches(paths, False)
        time.sleep(2)
        if not ok or socket_devices(name):           # some hubs only say they can
            save_sockets_off(rest)
            _set_switches(paths, True)
            return False, "%s couldn't be turned off. This hub may not support it." % label
        wd_log("PORT OFF", "%s (%s): data turned off from the Status page" % (label, d["name"]), pi_health())
        return True, "%s's data is off." % label
    save_sockets_off(rest)
    if not _set_switches(paths, True):
        save_sockets_off(off)
        _set_switches(paths, not mine)
        return False, "%s couldn't be turned on." % label
    for _ in range(10):
        time.sleep(1)
        if socket_devices(name):
            time.sleep(2)
            break
    restarted = restart_radios(lambda u: on_socket(u["usb_port"], name))
    wd_log("PORT ON", "%s: data turned on from the Status page" % label, pi_health())
    if restarted:
        return True, "%s's data is on, and %s restarted." % (label, " and ".join(restarted))
    return True, "%s's data is on%s." % (label, "" if socket_devices(name) else ", but no device has connected")


def restart_radios(which):
    """As root: restart the programs of the plugged-in radios that which() picks. Returns their names."""
    done = []
    for u in usb_list():
        d = _job_for(u["eff"])
        if d and which(u) and d.get("service") and d["name"] not in done and _svc_enabled(d["service"]):
            if _restart(d["service"]) == "ok":
                done.append(d["name"])
    return done


# ---------------------------------------------------------------- USB power ----
# "Power off" on the Status page cuts the power to all four of a Pi 4's sockets (they share one
# switch), which is what a hung stick needs. A hub with its own supply keeps its sticks powered,
# so then the person switches the hub off as well while the Pi's side is off, and presses Done.
# USB must never stay off by accident, so three things turn it back on: Done, a systemd timer set
# before the power goes off, and the watchdog. It's also back on after a reboot. POWER_FILE says
# it's off; its times are seconds since boot, which setting the clock doesn't change.
POWER_FILE = "/run/skyharbor/usb-power.json"      # written by root only; gone after a reboot
POWER_RESULT = "power-result.json"
POWER_REQUEST = re.compile(r"skyharbor-usbpower\.(off|on|cycle)\Z")
POWER_LIMIT = 600                 # USB comes back on by itself after this many seconds
POWER_CYCLE_OFF = 30              # how long it's off when the Pi does it all by itself
POWER_TIMER = "skyharbor-usb-power-on"
_power = {"requested": 0.0}


def load_power():
    """{"until", "auto", "services", "serials"} while the Pi's USB power is off, else None."""
    data = _load_json(POWER_FILE)
    return data if isinstance(data, dict) and isinstance(data.get("until"), (int, float)) else None


def power_blocked():
    """Why the Pi's USB power can't be cut, or ""."""
    if not ports_supported() or not ports_switchable():
        return "SkyHarbor can only cut USB power on a Raspberry Pi 4 Model B."
    if not shutil.which("uhubctl"):
        return "This needs uhubctl. On the Pi, run: sudo apt install uhubctl"
    if usb_storage_in_use():
        return "This Pi runs from a USB drive, so its USB power stays on."
    for n in port_layout()["usb"]:
        if port_protected(n):
            return port_protected(n).replace("this port", "port %d" % n).replace("so it stays", "so USB power stays")
    return ""


def _power_result():
    r = _load_json(os.path.join(RUN_DIR, POWER_RESULT))
    return r if isinstance(r, dict) and time.time() - r.get("time", 0) < 600 else None


def _power_busy(result):
    asked = _power["requested"]
    return time.time() - asked < 150 and not (result and result.get("time", 0) >= asked)


def power_data():
    st, result, why = load_power(), _power_result(), power_blocked()
    return {"on": not st, "auto": bool(st and st.get("auto")), "left": max(0, round(st["until"] - time.monotonic())) if st else None,
            "can": not why and restart_ready(), "why": why, "busy": _power_busy(result), "result": result}


def request_power(action):
    """Returns (http status, message)."""
    if action not in ("off", "on", "cycle"):
        return 400, "Unknown request"
    if not restart_ready():
        return 503, "The power button isn't set up on this Pi yet"
    if action != "on":
        if load_power():
            return 409, "The Pi's USB power is already off"
        if power_blocked():
            return 409, power_blocked()
    with lock:
        if _power_busy(_power_result()):
            return 429, "Still switching USB power; try again in a moment"
        before, _power["requested"] = _power["requested"], time.time()
    try:
        open(os.path.join(RESTART_DIR, "skyharbor-usbpower." + action), "w").close()
    except OSError:
        _power["requested"] = before
        return 503, "Couldn't pass the request on"
    return 200, "Turning the Pi's USB power %s..." % ("on" if action == "on" else "off")


def _set_power_timer(on):
    """Set (or stop) the systemd timer that turns USB power back on. Returns True if it took."""
    subprocess.run(["systemctl", "stop", POWER_TIMER + ".timer"], capture_output=True, timeout=30)
    if not on:
        return True
    subprocess.run(["systemctl", "reset-failed", POWER_TIMER + ".service"], capture_output=True, timeout=30)
    r = subprocess.run(["systemd-run", "--quiet", "--collect", "--unit", POWER_TIMER, "--on-active=%d" % POWER_LIMIT,
                        "--timer-property=AccuracySec=5s", "/usr/bin/python3", INSTALLED_FILE, "--usb-power-on"],
                       capture_output=True, timeout=30)
    return r.returncode == 0


def _save_power(st):
    os.makedirs(os.path.dirname(POWER_FILE), mode=0o755, exist_ok=True)
    with open(POWER_FILE + ".new", "w") as f:
        json.dump(st, f)
    os.chmod(POWER_FILE + ".new", 0o644)
    os.replace(POWER_FILE + ".new", POWER_FILE)


def _switch_power(on):
    """uhubctl for all of the Pi's sockets. On: parents first, with a second try."""
    targets, _ = usb_targets(_model(), set())
    ok = bool(targets)
    for t in targets if on else reversed(targets):
        done = _uhubctl(t, "on" if on else "off")
        if not done and on:
            time.sleep(3)
            done = _uhubctl(t, "on")
        ok = ok and done
    if on:
        return ok or any(port_devices(n) for n in port_layout()["usb"])
    for _ in range(5):                   # what counts is that everything has gone
        time.sleep(1)
        if not any(port_devices(n) for n in port_layout()["usb"]):
            return ok
    return False


def power_off(auto=False):
    """As root: cut the Pi's USB power. Returns (ok, message)."""
    if load_power():
        return True, "The Pi's USB power is off."
    why = power_blocked()
    if why:
        return False, why
    here = {u["eff"] for u in usb_list()}
    jobs = [d for d in DONGLES if d["serial"] in here]
    if not _set_power_timer(True):       # without a way back on by itself, don't start
        return False, "Couldn't set the timer that turns USB power back on, so it was left on."
    _save_power({"until": time.monotonic() + POWER_LIMIT, "auto": auto, "serials": [d["serial"] for d in jobs],
                 "services": [d["service"] for d in jobs if d.get("service") and _svc_enabled(d["service"])]})
    for d in jobs:
        if d.get("service"):
            subprocess.run(["systemctl", "stop", d["service"]], capture_output=True, timeout=60)
    if not _switch_power(False):
        power_on("because it couldn't all be turned off")
        return False, "The Pi's USB power couldn't be cut, so it's back on."
    wd_log("USB POWER OFF", "The Pi's USB power was cut from the Status page", pi_health())
    return True, "The Pi's USB power is off."


def power_on(why=""):
    """As root: turn USB power back on, wait for the radios and restart their programs. Returns a result for the page."""
    st = load_power()
    if not st:
        return {"action": "on", "ok": True, "message": "The Pi's USB power is on.", "back": [], "missing": []}
    if not _switch_power(True):
        # The file stays, so the watchdog tries again within a minute.
        _save_power(dict(st, until=time.monotonic()))
        print("USB power couldn't be turned on")
        return {"action": "on", "ok": False, "back": [], "missing": [],
                "message": "USB power didn't come back on. SkyHarbor tries again every minute. A reboot also turns it on."}
    time.sleep(3)
    apply_ports_off()                    # turning the power on also connects the ports that were off
    want = set(st.get("serials") or []) - off_serials()
    for _ in range(25):
        if want <= {u["serial"] for u in usb_list()}:
            break
        time.sleep(1)
    apply_ports_off()                    # and again, now that a hub has had time to come back
    time.sleep(2)
    here = {u["serial"] for u in usb_list()}
    for d in DONGLES:
        if d.get("service") in (st.get("services") or []):
            _restart(d["service"])
    os.unlink(POWER_FILE)
    _set_power_timer(False)
    name = {d["serial"]: d["name"] for d in DONGLES}
    back, missing = ([name.get(s, s) for s in st.get("serials") or [] if s in want and (s in here) == x] for x in (True, False))
    wd_log("USB POWER ON", "The Pi's USB power is back on%s%s" % (
        " " + why if why else "", "; still missing: " + ", ".join(missing) if missing else ""), pi_health())
    return {"action": "on", "ok": not missing, "back": back, "missing": missing, "message": "The Pi's USB power is on."}


def power_cycle():
    """As root: the whole thing, for sticks that get their power only from the Pi."""
    ok, message = power_off(auto=True)
    if not ok:
        return {"action": "off", "ok": False, "message": message}
    try:
        time.sleep(POWER_CYCLE_OFF)
    finally:
        result = power_on()
    return result


def power_request(action):
    """Root helper: do what the page asked, and leave the result for it."""
    try:
        if action == "off":
            ok, message = power_off()
            result = {"action": "off", "ok": ok, "message": message}
        else:
            result = power_cycle() if action == "cycle" else power_on()
    except Exception as e:
        result = {"action": action, "ok": False, "message": "Couldn't switch USB power (%s)." % e.__class__.__name__}
    print("usb power:", result["message"])
    write_radio_result(result, POWER_RESULT)


def _model():
    return read("/proc/device-tree/model").rstrip("\x00")


def usb_storage_in_use():
    """True if anything mounted (or swap) lives on a USB drive: cutting USB power would then stop the Pi."""
    used = set()
    for mount in ("/", "/boot/firmware", "/boot"):       # the system itself, however it's named in /proc/mounts
        try:
            dev = os.stat(mount).st_dev
        except OSError:
            continue
        if "/usb" in os.path.realpath("/sys/dev/block/%d:%d" % (os.major(dev), os.minor(dev))):
            return True
    for line in (read("/proc/mounts") + "\n" + read("/proc/swaps")).splitlines():
        if line.startswith("/dev/"):
            used.add(os.path.basename(os.path.realpath(line.split()[0])))
    for blk in glob.glob("/sys/block/*"):
        if "/usb" not in os.path.realpath(blk):
            continue
        name = os.path.basename(blk)
        parts = {name} | {os.path.basename(p) for p in glob.glob(blk + "/" + name + "*")}
        if parts & used:
            return True
        # LVM, encrypted or RAID volumes sit on top of the drive; if there are any, assume they're in use.
        if any(os.listdir(h) for h in glob.glob(blk + "/holders") + glob.glob(blk + "/" + name + "*/holders")):
            return True
    return False


def usb_network_in_use():
    """True if a USB network adapter is turned on, connected or not: cutting USB power would drop it,
    and the Pi with it. The built-in network port of a Pi 2 or 3 is on USB too, but keeps its power."""
    model = _model()
    builtin = ("1-1.1.1" if "B Plus" in model else "1-1.1") if shared_ethernet(model) else ""
    for net in glob.glob("/sys/class/net/*"):
        parts = os.path.realpath(net).split("/")
        devs = [x for x in parts if re.fullmatch(r"[0-9]+-[0-9]+(\.[0-9]+)*", x)]
        if not devs or devs[-1] == builtin:
            continue
        try:
            if not int(read(net + "/flags"), 16) & 1:
                continue
        except ValueError:
            pass                                 # can't tell: assume it's in use
        return True
    return False


def shared_ethernet(model):
    """True for models whose wired network hangs off the same USB hub (1-1) as the sockets."""
    return bool(re.search(r"Pi (2|3|Model B)", model))


def usb_targets(model, ports):
    """The uhubctl hubs that cut power to the Pi's own USB sockets, parents first, as argument lists."""
    if any(m in model for m in ("Pi 4", "Pi 400", "Compute Module 4")):
        t = [["-l", "2"], ["-l", "1-1"]]             # power only goes off with both the USB 2 and 3 hubs off
    elif "Pi 5" in model or "Pi 500" in model:
        # All four sockets share one switch; which hub numbers they are varies, so switch them all.
        t = [["-l", os.path.basename(h)[3:]] for h in sorted(glob.glob("/sys/bus/usb/devices/usb*"))]
    elif shared_ethernet(model):
        t = [["-l", "1-1", "-p", "2"]]               # port 2 is all the sockets; port 1 is the wired network
    else:
        t = [["-l", "1-1"]]
    own = {x[1] for x in t} | {"1-1", "1-1.1"}
    # Radios on an extra hub: ask that hub too. Many can't switch power; then this does nothing.
    extra = {p.rsplit(".", 1)[0] for p in ports if "." in p} - own
    return t + [["-l", h] for h in sorted(extra)], extra


def _uhubctl(target, action):
    try:
        r = subprocess.run(["uhubctl"] + target + ["-a", action], capture_output=True, timeout=20)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def usb_power_cycle(c, ports):
    """Turn USB power off and on. Returns a short description of what was done, or None if
    there was nothing it could safely do."""
    off = max(5, min(wd_num(c, "POWER_OFF_SECONDS"), 60))
    model = _model()
    targets, extra = usb_targets(model, ports)
    if shutil.which("uhubctl"):
        def stop(*_):
            raise SystemExit("stopped")
        old = signal.signal(signal.SIGTERM, stop)              # so stopping the service still turns power back on
        try:
            for t in reversed(targets):
                _uhubctl(t, "off")
            time.sleep(off)
        finally:                                               # never leave the ports off
            for t in targets:
                if not _uhubctl(t, "on"):
                    time.sleep(3)                              # an extra hub may still be waking up
                    _uhubctl(t, "on")
            signal.signal(signal.SIGTERM, old)
        note = "; radios on a hub with its own power supply may have stayed powered" if extra else ""
        return "USB power off %d s%s" % (off, note)
    # No uhubctl: make the hub drop and re-find its devices. Not a true power cut.
    # Hub 1-1 also carries wired Ethernet on some models, so it's left alone there.
    done = []
    for h in sorted(extra if shared_ethernet(model) else {"1-1"} | extra):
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
    if not done:
        return None
    return "USB hub reset %s (uhubctl not installed, so no power cut)" % ", ".join(done)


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


def _page_status():
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/status.json" % PORT, timeout=5) as r:
            j = json.load(r)
            return j if isinstance(j, dict) else {}
    except (OSError, ValueError):
        return {}


def _page_cards():
    try:
        return {d["serial"]: d for d in _page_status().get("dongles", [])}
    except (KeyError, TypeError):
        return {}


def watch_shared(st, d, usb, need, warn):
    """Radios that share a job's serial look like one radio, so count them: warn once that they
    share it, and again if one goes. Only warns: nobody can tell which of them is which.
    st["shared"] is {serial: {"ports": [...], "checks": n}}; warn(event, title, text, urgent)."""
    s, shared = d["serial"], st.setdefault("shared", {})
    here = sorted(u["usb_port"] for u in usb if u["eff"] == s)
    if not here:
        return                                       # all gone: that's an ordinary drop
    taken, off = {u["usb_port"] for u in usb}, load_ports_off()
    before = shared.get(s)
    if before:
        # Not gone: one that has its own number now, or whose port was turned off.
        gone = [p for p in before["ports"] if p not in taken and port_of(p) not in off]
        if gone and len(here) < len(before["ports"]):
            before["checks"] += 1
            if before["checks"] < need:
                return
            warn("DROPPED", "%s radio dropped" % d.get("name", "radio"),
                 "One of the %d radios with serial %s (%s) is gone from USB (last seen on %s). Still there: %s"
                 % (len(before["ports"]), s, d.get("name", "radio"), ", ".join(gone), ", ".join(here)), True)
    elif len(here) > 1:
        warn("SAME SERIAL", "radios share a serial",
             "%d radios have serial %s (%s), on USB ports %s. The decoder could use the wrong one. "
             "Give each its own number in Radio setup" % (len(here), s, d.get("name", "radio"), ", ".join(here)), False)
    if len(here) > 1:
        shared[s] = {"ports": here, "checks": 0}
    else:
        shared.pop(s, None)


QUIET_KEYS = {"dump1090-fa": "1090", "ais-catcher": "AIS", "dump978-fa": "978", APRS_SERVICE: "APRS"}
STOPPED_CHECKS = 3                # checks (minutes) a radio's program must be down before the alert


CRASHES, CRASH_WINDOW = 3, 900     # this many crashes in this many seconds means a program won't stay up


def _boot_id():
    return read("/proc/sys/kernel/random/boot_id")


def _svc_restarts(unit):
    """How many times systemd has restarted a crashed program, or None. A restart by hand sets it to 0."""
    try:
        r = subprocess.run(["systemctl", "show", "-p", "NRestarts", "--value", unit], capture_output=True, text=True, timeout=15)
        return int(r.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def trouble_start(st):
    """Get the notes on each radio ready for this check. Their times are seconds since boot, which
    setting the clock doesn't change, so after a reboot they start again."""
    trouble, boot = st.setdefault("trouble", {}), _boot_id()
    if st.get("boot") != boot:
        st["boot"] = boot
        for m in trouble.values():
            radio_away(m)
    return trouble


def radio_away(m):
    """A radio is off, unplugged or not running: it can't hear, so its silence counts from when it's back."""
    m.update(since=time.monotonic(), mute=None, down=0, restarts=None, crashes=[])


def silent_for(st, s, age):
    """Seconds a radio has been there and heard nothing, or None if there's no telling. age is from
    the Status page: seconds since the last message, or None if there's been none since the page
    started. Then it counts from when that was first seen, if this radio has ever heard anything."""
    m, now = (st.get("trouble") or {}).get(s) or {}, time.monotonic()
    if age is None:
        if not (st.get("heard") or {}).get(s) or m.get("mute") is None:
            return None
        age = now - m["mute"]
    return age if m.get("since") is None else min(age, now - m["since"])


def watch_trouble(st, c, d, plugged, cards, warn, good):
    """Alert once if a plugged-in radio's program won't stay up, or it stopped hearing anything, and
    once more when that's over. Every radio gets this. A radio that has gone has its own alert, and
    one that has never heard anything isn't judged."""
    s, unit, trouble, now = d["serial"], d.get("service"), trouble_start(st), time.monotonic()
    if not unit or (s in plugged and not _svc_enabled(unit)):
        trouble.pop(s, None)
        return
    m, name = trouble.setdefault(s, {}), "%s %s" % (d.get("name", "radio"), d.get("band", ""))
    for k, v in (("down", 0), ("told", ""), ("since", None), ("mute", None), ("restarts", None), ("crashes", [])):
        m.setdefault(k, v)
    if s not in plugged or plugged[s]["pending"]:
        radio_away(m)
        return
    n, before = _svc_restarts(unit), m["restarts"]
    if n is not None:
        if before is not None:
            m["crashes"] += [now] * min(n - before if n >= before else n, CRASHES)
        m["restarts"] = n
    m["crashes"] = [t for t in m["crashes"] if now - t < CRASH_WINDOW]
    up = _svc_state(unit) == "active"
    m["down"] = 0 if up else m["down"] + 1
    if not up:
        m["since"], m["mute"] = now, None
    if m["down"] >= STOPPED_CHECKS or len(m["crashes"]) >= CRASHES:
        if m["told"] != "stopped":
            m["told"], m["at"] = "stopped", time.time()
            warn("STOPPED", "%s isn't running" % d.get("name", "radio"),
                 "%s is plugged in, but its program %s won't stay running" % (name, unit), True)
        return
    if not up or m["crashes"]:           # wait and see
        return
    age = (cards.get(s) or {}).get("last_age")
    if age is not None:
        st.setdefault("heard", {})[s], m["mute"] = True, None
    elif s in cards and m["mute"] is None:
        m["mute"] = now
    silent = silent_for(st, s, age)
    limit = wd_num(c, "QUIET_ALERT_MINUTES_" + QUIET_KEYS[unit]) * 60 if unit in QUIET_KEYS else 0
    if m["told"] == "stopped":
        m["told"] = ""
        good("%s is running again" % name)
    elif silent is not None and limit > 0 and silent >= limit and not m["told"]:
        m["told"], m["at"] = "quiet", time.time()
        warn("QUIET", "%s hears nothing" % d.get("name", "radio"),
             "%s has heard nothing for %d minutes. Check its antenna and cable" % (name, silent // 60), True)
    elif m["told"] == "quiet" and (limit <= 0 or (age is not None and age < limit)):
        m["told"] = ""
        good("%s is hearing traffic again" % name)


def drone_is_off():
    """True if the drone receiver's port, or the hub it's probably on, was turned off from the page."""
    return bool(load_power()) or any(p.get("pic") in ("Drones", "ESP32", "Hub") for p in list(load_ports_off().values()) + load_sockets_off())


def watch_drone(st, card, warn, good):
    """Alert once if a drone receiver that was listening has gone or stopped, and once more when it's
    back. Hearing no drones is normal, so that never counts."""
    if not card:
        st.pop("drone", None)
        return
    m = st.setdefault("drone", {"ok": False, "bad": 0, "told": ""})
    if os.path.exists(DRONE_PAUSE) or drone_is_off():
        m["bad"] = 0
    elif card.get("state") == "green":
        if m["told"]:
            good("The drone receiver is listening again")
        m.update(ok=True, bad=0, told="")
    elif m["ok"]:
        m["bad"] += 1
        if m["bad"] >= STOPPED_CHECKS and not m["told"]:
            m["told"], m["at"] = "bad", time.time()
            warn("DRONES", "drone receiver isn't working", "The drone receiver is plugged in, but isn't sending anything"
                 if card.get("boards") else "The drone receiver is gone from USB", True)


GPS_NO_FIX = 30               # checks (minutes) without a fix before the alert


def gps_is_off():
    """True if the GPS's port, or the hub it may be on, was turned off from the page."""
    return bool(load_power()) or any(p.get("pic") in ("GPS", "Hub") for p in list(load_ports_off().values()) + load_sockets_off())


def watch_gps(st, card, warn, good):
    """Alert once if a GPS that had a fix is gone, has stopped or has had no fix for half an hour, and once more when it's back."""
    if not card:
        st.pop("gps", None)
        return
    m = st.setdefault("gps", {"ok": False, "bad": 0, "nofix": 0, "told": ""})
    if gps_is_off():
        m.update(bad=0, nofix=0)
    elif card["state"] == "green":
        if m["told"]:
            good("The GPS has a fix again")
        m.update(ok=True, bad=0, nofix=0, told="")
    elif m["ok"]:
        no_fix = card["label"] == "NO FIX YET"
        m["bad"], m["nofix"] = 0 if no_fix else m["bad"] + 1, m["nofix"] + 1 if no_fix else 0
        if m["told"] or not (m["bad"] >= STOPPED_CHECKS or m["nofix"] >= GPS_NO_FIX):
            return
        m["told"], m["at"] = "bad", time.time()
        warn("GPS", "GPS isn't working", "The GPS has had no fix for %d minutes. Check its antenna and its view of the sky" % GPS_NO_FIX if no_fix
             else "The GPS is gone from USB" if card["state"] == "red" else "The GPS is plugged in, but isn't sending anything", True)


def watchdog():
    """One check (run once a minute as root by skyharbor-watchdog.timer)."""
    if os.geteuid() != 0:
        raise SystemExit("Run it as root.")
    held = radio_lock(wait=False)        # noqa: F841 (kept open until this check ends)
    if not held:
        print("a dongle is being set up; skipping this check")
        return
    power = load_power()
    if power and time.monotonic() < power["until"] + 60:      # off on purpose; the timer turns it on
        summary = _load_json(WATCHDOG_STATUS)
        if isinstance(summary, dict):
            _save_status(dict(summary, last_run=time.time(), paused=True))
        st = _load_json(WATCHDOG_STATE)
        if isinstance(st, dict):
            for m in trouble_start(st).values():
                radio_away(m)
            _save_state(st)
        return
    if power:
        print("usb power:", power_on("because it had been off too long")["message"])
        return
    c = wd_conf()
    os.makedirs(WATCHDOG_DIR, exist_ok=True)
    os.chmod(WATCHDOG_DIR, 0o755)
    try:
        with open(WATCHDOG_STATE) as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    # serial -> {"since": t, "checks": n, "alerted": bool, "cycles": tries, "gave_up": bool, "stuck": bool}
    st.setdefault("missing", {})
    st.setdefault("ports", {})        # serial -> last USB port seen
    st.setdefault("restarts", {})     # unit -> time of last restart
    st.setdefault("last_cycle", 0)
    # Up to 2.4.1 there was one count for all radios; a radio already down keeps it.
    cycles, gave_up = st.pop("cycles", 0), st.pop("gave_up", False)
    for m in st["missing"].values():
        m.setdefault("cycles", cycles if m.get("alerted") else 0)
        m.setdefault("gave_up", bool(gave_up and m.get("alerted")))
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

    def radios():
        """Plugged-in dongles by serial. A new serial counts before the dongle is replugged.
        Of dongles that share a serial, the one in use counts."""
        return {u["eff"]: u for u in sorted(usb_list(), key=lambda u: bool(u.get("in_use")))}

    try:                                 # first, so a port that's off never counts as a dropped radio
        apply_ports_off()
        connected = sorted(ports_connected()) if ports_supported() else []
        chips = switchable_hubs()
    except Exception as e:               # never let the port buttons stop the watchdog
        print("ports: %r" % e)
        connected, chips = [], []
    usb = radios()
    try:
        forget_moved(usb)
    except Exception as e:
        print("ports: %r" % e)
    off = off_serials()
    if enabled:
        for d in DONGLES:
            s = d["serial"]
            if s in off and s not in usb:
                st["missing"].pop(s, None)       # its port was turned off on purpose
            elif s in usb:
                st["ports"][s] = usb[s]["usb_port"]
                m = st["missing"].pop(s, None)
                if m and m.get("alerted"):
                    mins = max(1, round((now - m["since"]) / 60))
                    wd_log("BACK", "%s is back on %s after %d min" % (label(d), usb[s]["usb_port"], mins), hl())
                    wd_alert(c, "%s radio back" % d.get("name", "radio"),
                             "%s is back on USB port %s after %d min." % (label(d), usb[s]["usb_port"], mins))
            else:
                m = st["missing"].setdefault(s, {"since": now, "checks": 0, "alerted": False,
                                                 "cycles": 0, "gave_up": False})
                m["checks"] += 1

        need = max(1, wd_num(c, "MISSING_CHECKS"))

        def warn(event, title, text, urgent):
            wd_log(event, text, hl())
            wd_alert(c, title, text + ".", urgent=urgent)
        try:
            plugged = usb_list()
            for d in DONGLES:
                watch_shared(st, d, plugged, need, warn)
        except Exception as e:           # never let this stop the rest of the check
            print("shared serials: %r" % e)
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

        # Each radio has its own tries, counted until it's back, so one that comes and goes
        # can't earn a dead one any more power cycles.
        trying = [d for d in down if not st["missing"][d["serial"]]["gave_up"]] if c.get("POWER_CYCLE", "1") == "1" else []

        def plan(d):
            return reset_plan(st["ports"].get(d["serial"]), st["missing"][d["serial"]]["cycles"])

        # On a hub with its own supply the Pi can't cut a radio's power. Reset only that radio's socket,
        # if the hub can, and never the Pi's USB power: that would only disconnect the ones that work.
        plans = {d["serial"]: plan(d) for d in trying}
        for d in trying:
            m = st["missing"][d["serial"]]
            most = m["cycles"] >= wd_num(c, "MAX_CYCLES")
            if plans[d["serial"]] is None or (most and plans[d["serial"]] != "power"):
                m["gave_up"] = True
                tried = " after %d resets of its own socket" % m["cycles"] if m["cycles"] else ""
                wd_log("GAVE UP", "%s still gone%s; needs its hub's own power switched off and on" % (label(d), tried), hl())
                wd_alert(c, "%s radio needs a power cut" % d.get("name", "radio"),
                         "%s is still gone%s. It's on a hub with its own power supply, so the Pi can't cut its power. On the Status "
                         "page, press Power off under Pi USB power and follow the steps for the hub. Your other radios were left alone."
                         % (label(d), tried), urgent=True)
        single = [d for d in trying if isinstance(plans[d["serial"]], list) and not st["missing"][d["serial"]]["gave_up"]
                  and now - st["missing"][d["serial"]].get("tried", 0) >= wd_num(c, "CYCLE_GAP_MINUTES") * 60]
        if single:
            how = reset_sockets(c, [plans[d["serial"]] for d in single])
            time.sleep(15)
            usb = radios()
            for d in single:
                s, m = d["serial"], st["missing"][d["serial"]]
                m["tried"], m["cycles"] = now, m["cycles"] + 1
                wd_log("RESET", "try %d for %s: %s; %s" % (m["cycles"], d.get("name", s), how, "it's back" if s in usb else "still gone"), hl())
                if s in usb and d.get("service") and _svc_enabled(d["service"]):
                    st["restarts"][d["service"]] = time.time()
                    wd_log("RESTART", "%s after the reset: %s" % (d["service"], _restart(d["service"])), hl())

        trying = [d for d in trying if plans[d["serial"]] == "power"]
        if trying and usb_storage_in_use():
            for d in trying:
                st["missing"][d["serial"]]["gave_up"] = True
            wd_log("GAVE UP", "This Pi runs from a USB drive, so USB power is never switched; "
                   "%s needs a hands-on check" % ", ".join(label(d) for d in trying), hl())
        elif trying and usb_network_in_use():
            for d in trying:
                st["missing"][d["serial"]]["gave_up"] = True
            wd_log("GAVE UP", "This Pi has a USB network adapter, so the watchdog doesn't switch USB power; "
                   "%s needs a hands-on check" % ", ".join(label(d) for d in trying), hl())
        elif trying:
            for d in trying:
                m = st["missing"][d["serial"]]
                if m["cycles"] >= wd_num(c, "MAX_CYCLES"):
                    m["gave_up"] = True
                    wd_log("GAVE UP", "%s still gone after %d power cycles; needs a hands-on check "
                           "(stick, cable, connector, or USB power)" % (label(d), m["cycles"]), hl())
                    wd_alert(c, "%s radio still down" % d.get("name", "radio"),
                             "%s is still gone after %d USB power cycles. It needs a hands-on check."
                             % (label(d), m["cycles"]), urgent=True)
            trying = [d for d in trying if not st["missing"][d["serial"]]["gave_up"]
                      and now - st["missing"][d["serial"]].get("tried", 0) >= wd_num(c, "CYCLE_GAP_MINUTES") * 60]
            if trying and now - st["last_cycle"] >= wd_num(c, "CYCLE_GAP_MINUTES") * 60:
                ports = {st["ports"][d["serial"]] for d in trying if d["serial"] in st["ports"]}
                how = usb_power_cycle(c, ports)
                if how is None:
                    # Nothing was reset, so it isn't a try: they start once uhubctl is installed.
                    new = [d for d in trying if not st["missing"][d["serial"]].get("stuck")]
                    for d in new:
                        st["missing"][d["serial"]]["stuck"] = True
                    if new:
                        why = ("without uhubctl that could cut the wired network" if shared_ethernet(_model())
                               else "this Pi needs uhubctl for that")
                        text = ("%s: USB not reset, because %s. Install it with: sudo apt install uhubctl"
                                % (", ".join(label(d) for d in new), why))
                        wd_log("NOT RESET", text, hl())
                        wd_alert(c, "can't power-cycle USB", text, urgent=True)
                else:
                    st["last_cycle"] = now
                    apply_ports_off()            # the power cycle turned every port on
                    for d in trying:
                        st["missing"][d["serial"]]["cycles"] += 1
                    time.sleep(15)
                    usb = radios()
                    back = [d for d in trying if d["serial"] in usb]
                    wd_log("POWER CYCLE", "%s: %s; back: %s" % (
                        ", ".join("try %d for %s" % (st["missing"][d["serial"]]["cycles"], d.get("name", d["serial"]))
                                  for d in trying),
                        how, ", ".join(d.get("name", "") for d in back) or "none"), hl())
                    # Every radio lost power, so every decoder with a radio restarts.
                    for d in DONGLES:
                        if d["serial"] in usb and d.get("service") and _svc_enabled(d["service"]):
                            res = _restart(d["service"])
                            st["restarts"][d["service"]] = time.time()
                            wd_log("RESTART", "%s after the power cycle: %s" % (d["service"], res), hl())

        if c.get("RESTART_SERVICES", "1") == "1":
            cards = None
            for d in DONGLES:
                unit = d.get("service")
                if not unit or d["serial"] not in usb or usb[d["serial"]]["pending"] or not _svc_enabled(unit):
                    continue
                if now - st["restarts"].get(unit, 0) < WATCHDOG_RESTART_GAP:
                    continue
                state = _svc_state(unit)
                if state in ("inactive", "failed"):
                    res = _restart(unit)
                    st["restarts"][unit] = time.time()
                    wd_log("RESTART", "%s was %s with its radio plugged in: %s" % (unit, state, res), hl())
                    continue
                limit = wd_num(c, "NO_DATA_MINUTES_1090") * 60
                if unit == "dump1090-fa" and limit > 0 and state == "active":
                    if cards is None:
                        cards = _page_cards()
                    card = cards.get(d["serial"])
                    age = card.get("last_age") if card else None
                    age = silent_for(st, d["serial"], age) if age is not None else None
                    if age is not None and age >= limit and now - st["restarts"].get(unit + ":nodata", 0) >= WATCHDOG_NODATA_GAP:
                        res = _restart(unit)
                        st["restarts"][unit] = st["restarts"][unit + ":nodata"] = time.time()
                        wd_log("RESTART", "%s heard nothing for %d min with its radio plugged in: %s"
                               % (unit, age // 60, res), hl())

        try:
            cards = _page_cards()
            for d in DONGLES:
                def good(text, d=d):
                    wd_log("BACK", text, hl())
                    wd_alert(c, "%s is OK again" % d.get("name", "radio"), text + ".")
                watch_trouble(st, c, d, usb, cards, warn, good)
            page = _page_status() if drones_installed() else {}
            if "drones" in page:
                def drones_good(text):
                    wd_log("BACK", text, hl())
                    wd_alert(c, "drone receiver is OK again", text + ".")
                watch_drone(st, page["drones"], warn, drones_good)

            def gps_good(text):
                wd_log("BACK", text, hl())
                wd_alert(c, "GPS is OK again", text + ".")
            page = _page_status() if gps_installed() else {}
            if "gps" in page:
                watch_gps(st, page["gps"], warn, gps_good)
        except Exception as e:           # never let this stop the check from being saved
            print("alerts: %r" % e)

    _save_state(st)
    gone = [st["missing"][d["serial"]] for d in DONGLES if d["serial"] in st["missing"]]
    summary = {"enabled": enabled, "last_run": time.time(), "alerts": bool(c.get("NTFY_TOPIC")),
               "power_cycle": c.get("POWER_CYCLE", "1") == "1", "uhubctl": bool(shutil.which("uhubctl")),
               "shared_ethernet": shared_ethernet(_model()),
               "missing": sorted(s for s, m in st["missing"].items() if m.get("alerted")),
               "off": [d.get("name", d["serial"]) for d in DONGLES if d["serial"] in off and d["serial"] not in usb],
               "connected": connected, "hub_switch": chips,
               "quiet": {u: wd_num(c, "QUIET_ALERT_MINUTES_" + k) for u, k in QUIET_KEYS.items()},
               "trouble": {s: {"told": m["told"], "at": m.get("at")} for s, m in (st.get("trouble") or {}).items() if m.get("told")},
               "heard": sorted(st.get("heard") or {}), "drone": st.get("drone") or {}, "gps": st.get("gps") or {},
               "not_watched": [d["serial"] for d in DONGLES if d.get("service") and not _svc_enabled(d["service"])],
               "cycles": max((m["cycles"] for m in gone if m["gave_up"]), default=0),
               "gave_up": any(m["gave_up"] for m in gone)}
    _save_status(summary)


def _save_state(st):
    with open(WATCHDOG_STATE + ".new", "w") as f:
        json.dump(st, f)
    os.replace(WATCHDOG_STATE + ".new", WATCHDOG_STATE)


def _save_status(summary):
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
# /var/lib/sdr-status: SkyHarbor's settings (automatic updates, the site's name)
StateDirectory=sdr-status
""",
    # Watchdog: checks the radios once a minute (see watchdog() above).
    "/etc/systemd/system/skyharbor-watchdog.service": """[Unit]
Description=SkyHarbor watchdog (power-cycles USB and restarts decoders when a radio drops)
After=sdr-status.service

[Service]
Type=oneshot
TimeoutStartSec=600
ExecStart=/usr/bin/python3 /opt/sdr-status/sdr_status.py --watchdog
# It runs every minute: leave each start and finish out of the system log, but keep what it prints.
SyslogLevel=notice
LogLevelMax=notice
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
    # Ports turned off on the Status page: off again after a reboot (does nothing if there are none).
    "/etc/systemd/system/skyharbor-ports.service": """[Unit]
Description=Turn off the USB ports that were turned off on SkyHarbor's Status page
ConditionPathExists=|/var/lib/skyharbor-watchdog/ports-off.json
ConditionPathExists=|/var/lib/skyharbor-watchdog/sockets-off.json

[Service]
Type=oneshot
TimeoutStartSec=60
ExecStart=/usr/bin/python3 /opt/sdr-status/sdr_status.py --apply-ports

[Install]
WantedBy=multi-user.target
""",
    # Keep the system log across reboots, so what happened before a reboot can still be read.
    # setup() fills in the limit from journal_limit().
    JOURNAL_CONF: "[Journal]\nStorage=persistent\nSystemMaxUse=%dM\n",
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
    limit = journal_limit()
    files[JOURNAL_CONF] %= limit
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
    subprocess.run(["systemctl", "enable", "skyharbor-ports.service"], check=False)
    subprocess.run(["systemctl", "restart", "systemd-journald"], check=False)
    if limit < JOURNAL_MAX:              # start a new file, so a journal that's over the limit is trimmed now
        subprocess.run(["journalctl", "--rotate"], check=False)
    # uhubctl switches USB power; install it in the background so setup doesn't wait on apt.
    if not shutil.which("uhubctl"):
        subprocess.run(["systemd-run", "--no-block", "--unit", "skyharbor-uhubctl-install",
                        "/usr/bin/env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "-y", "install", "uhubctl"],
                       capture_output=True, check=False)
        print("installing uhubctl in the background")
    if drones_installed():               # an update may need a newer decoder
        try:
            drone_files()
        except (OSError, ValueError) as e:
            print("drone files not updated: %s" % e)
    if gps_installed():                  # and a newer GPS reader
        try:
            if gps_file():
                subprocess.run(["systemctl", "restart", GPS_SERVICE], check=False)
        except (OSError, ValueError) as e:
            print("GPS reader not updated: %s" % e)
    print("SkyHarbor setup done. Now run:  systemctl restart sdr-status")


# ---------------------------------------------------------------- updates ------
# SkyHarbor checks GitHub for a newer sdr_status.py twice a day (and on "Check now").
# Installing is done by the root helper above: it downloads the new file, checks it,
# keeps the old one as sdr_status.py.bak, restarts the page and puts the old file back
# if the new one doesn't come up. Only SkyHarbor's own page is updated, never the feeders.
RAW_BASE = "https://raw.githubusercontent.com/WA7JH/pi-skyharbor/"
LATEST_COMMIT = "https://api.github.com/repos/WA7JH/pi-skyharbor/commits/main"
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


# The site's name, such as Home, Work or a hilltop, goes in front of "Sky Harbor" in phone alerts and at the
# top of each page. The page saves it. The watchdog runs as root, without the page's STATE_DIRECTORY, so it
# has to be told where the page's settings are.
PAGE_SETTINGS = "/var/lib/sdr-status/settings.json"
SITE_MAX = 30


def clean_site(text):
    """A name that's safe in a title: one line, not too long, and without a "Sky Harbor" of its own."""
    text = " ".join("".join(c if c.isprintable() else " " for c in str(text or "")).split())
    return re.sub(r"(^|\s)sky\s?harbor$", "", text, flags=re.I)[:SITE_MAX].strip()


def site_name():
    for path in (PAGE_SETTINGS, SETTINGS_FILE):
        saved = _load_json(path)
        if isinstance(saved, dict):
            return clean_site(saved.get("site"))
    return ""


def full_name():
    return (site_name() + " Sky Harbor").strip()


def page_name():
    return full_name() if site_name() else "SkyHarbor"


def save_site(name):
    """Returns (http status, message)."""
    if not isinstance(name, str):
        return 400, "Unknown request"
    try:
        settings = load_settings()
        settings["site"] = clean_site(name)
        save_settings(settings)
    except OSError:
        return 503, "Couldn't save the name"
    return 200, "Saved"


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
    if load_power():
        return 409, "The Pi's USB power is off. Power it back on first."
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
    if load_power():                       # an older version put back couldn't turn it on again
        print("update: not while the Pi's USB power is off")
        return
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


# ---------------------------------------------------------------- radio setup --
# The Radio setup page labels a new dongle for a job by writing SkyHarbor's serial
# number to it. Like the Restart buttons, the page only leaves a request; the root
# helper checks it again and does the writing.
#
# New dongles often all carry the same factory serial (00000001). Dongles are therefore
# told apart by USB port, never by serial, and number_radios() can give each one that
# shares a serial its own number (SKY00001, SKY00002...). A dongle keeps reporting its old
# serial until it loses power, so what was written is remembered in PENDING_FILE.
DONGLES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dongles.json")
JOBS = [
    {"id": "1090", "title": "Aircraft · 1090 MHz", "entry": {
        "serial": "00001090", "name": "ADS-B", "band": "1090 MHz", "service": "dump1090-fa",
        "feed_port": 30003, "quiet_after": 30, "aircraft_json": "/run/dump1090-fa/aircraft.json"}},
    {"id": "978", "title": "UAT · 978 MHz", "entry": {
        "serial": "00000978", "name": "UAT", "band": "978 MHz", "service": "dump978-fa",
        "feed_port": 30978, "quiet_after": 120, "aircraft_json": "/run/skyaware978/aircraft.json"}},
    {"id": "ais", "title": "Ships · AIS 162 MHz", "entry": {
        "serial": "00000162", "name": "AIS", "band": "162 MHz marine VHF", "service": "ais-catcher",
        "feed_port": 10110, "quiet_after": 180, "aircraft_json": None}},
    {"id": "aprs", "title": "APRS · 144.39 MHz", "entry": {
        "serial": "00000144", "name": "APRS", "band": "144.39 MHz, receive only", "service": "skyharbor-aprs",
        "feed_port": None, "quiet_after": 1800, "aircraft_json": None}},
]
JOB_SHORT = {"1090": "Aircraft 1090", "978": "UAT 978", "ais": "Ships AIS", "aprs": "APRS"}


def jobs_offered():
    """APRS is only offered once its receiver software is installed (--setup-aprs)."""
    return [j for j in JOBS if j["id"] != "aprs" or aprs_installed()
            or any(d.get("service") == j["entry"]["service"] for d in DONGLES)]
LABEL_RE = re.compile(r"skyharbor-label\.(1090|978|ais|aprs)\.([0-9][0-9.-]{0,30})\.([0-9A-Za-z]{1,16}|none)$")
REBOOT_REQUEST = "skyharbor-reboot"
NUMBER_REQUEST = "skyharbor-number"
PENDING_FILE = "/run/skyharbor/radios.json"      # written by root only; gone after a reboot
RADIO_RESULT = "radio-result.json"
_radio = {"requested": 0.0}


def job_serial(job):
    """The serial this Pi uses for a job: from dongles.json if set there, else SkyHarbor's default."""
    for d in DONGLES:
        if d.get("service") == job["entry"]["service"]:
            return d["serial"]
    return job["entry"]["serial"]


def set_radios(job_ids):
    """Installer step, as root: list the aircraft and ship radios that were chosen.
    Radios added later on the Radio setup page (UAT, APRS) stay, and so do changed settings.
    One that's missing is put back if its dongle is plugged in: up to 2.9.3 the installer dropped them."""
    mine = {j["entry"]["service"]: j for j in JOBS if j["id"] in ("1090", "ais")}
    try:
        with open(DONGLES_FILE) as f:
            cfg = [d for d in json.load(f) if isinstance(d, dict) and d.get("service")]
    except (OSError, ValueError, TypeError):
        cfg = []
    out = []
    for d in cfg:
        job = mine.get(d["service"])
        if job is None:
            out.append(d)
        elif job["id"] in job_ids:          # the installer has just labelled its dongle with this serial
            out.append(dict(job["entry"], **dict(d, serial=job["entry"]["serial"])))
    have = {d["service"] for d in out}
    plugged = {u["eff"] for u in usb_list()}
    for j in JOBS:
        entry = j["entry"]
        wanted = j["id"] in job_ids if entry["service"] in mine else entry["serial"] in plugged
        if wanted and entry["service"] not in have:
            out.append(dict(entry))
    tmp = DONGLES_FILE + ".new"
    with open(tmp, "w") as f:
        json.dump(out, f, indent=2)
    os.chmod(tmp, 0o644)
    os.replace(tmp, DONGLES_FILE)
    return out


ADSBX_CONF = "/etc/default/adsbexchange"


def set_adsbx_location(lat, lon, alt_ft):
    """Installer step, as root: put a new location in the ADS-B Exchange feeder's settings.
    Returns True if anything changed. Its other settings aren't touched."""
    with open(ADSBX_CONF) as f:
        old = f.read()
    text = old
    for key, value in (("LATITUDE", lat), ("LONGITUDE", lon), ("ALTITUDE", alt_ft)):
        m = re.search(r'^%s="?([^"\n]*)"?[ \t]*$' % key, text, re.M)
        if not m:
            raise ValueError("no %s in %s" % (key, ADSBX_CONF))
        num = float(value)
        now = re.fullmatch(r"\s*(-?[0-9.]+)\s*(ft|m)?\s*", m.group(1))
        try:
            have = float(now.group(1)) if now else None
        except ValueError:
            have = None
        if key == "ALTITUDE":               # plain numbers are metres there
            if have is not None and now.group(2) != "ft":
                have /= 0.3048
            same, value = have is not None and abs(have - num) < 1, "%sft" % value
        else:
            same = have is not None and abs(have - num) < 1e-6
        if not same:
            text = text[:m.start()] + '%s="%s"' % (key, value) + text[m.end():]
    if text == old:
        return False
    shutil.copy2(ADSBX_CONF, ADSBX_CONF + ".bak")
    with open(ADSBX_CONF, "w") as f:
        f.write(text)
    return True


def load_pending():
    try:
        with open(PENDING_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def usb_list():
    """Every RTL-SDR on the USB bus, as a list (two can share a serial).
    "serial" is what it reports now, "pending" a serial written but waiting for a replug,
    and "eff" the one that counts: pending if there is one, else serial."""
    pend, out = load_pending(), []
    for dev in sorted(glob.glob("/sys/bus/usb/devices/*")):
        if (read(dev + "/idVendor"), read(dev + "/idProduct")) in RTL_IDS:
            port, node = os.path.basename(dev), "%s/%s" % (read(dev + "/busnum"), read(dev + "/devnum"))
            serial = read(dev + "/serial") or ""
            p = pend.get(port) or {}
            # Replugging gives a dongle a new device number, which ends the wait.
            pending = p.get("serial") if p.get("node") == node and p.get("serial") != serial else None
            try:
                in_use = os.path.basename(os.readlink("%s/%s:1.0/driver" % (dev, port))) == "usbfs"
            except OSError:
                in_use = False
            out.append({"serial": serial, "pending": pending, "eff": pending or serial, "usb_port": port,
                        "node": node, "in_use": in_use, "product": read(dev + "/product") or "RTL-SDR"})
    return out


def shared_serials(usb):
    """[{"serial", "ports"}] for every serial that more than one plugged-in radio has."""
    ports = collections.defaultdict(list)
    for u in usb:
        ports[u["eff"]].append(u["usb_port"])
    return [{"serial": s or "(none)", "ports": sorted(p)} for s, p in sorted(ports.items()) if len(p) > 1]


def spare_radios(usb):
    """Sticks that share a job's serial without doing the job, each as (stick, job, sure). The one the
    job's program is using has the job. If none is in use, nobody can tell, so "sure" is False."""
    out = []
    for j in JOBS:
        same = [u for u in usb if u["eff"] == job_serial(j)]
        if len(same) > 1:
            used = [u for u in same if u["in_use"]]
            holder = (used or [u for u in same if not u["pending"]] or same)[0]
            out += [(u, j, bool(used) and not u["in_use"]) for u in same if u is not holder]
    return out


def radio_result():
    try:
        with open(os.path.join(RUN_DIR, RADIO_RESULT)) as f:
            result = json.load(f)
        return result if time.time() - result.get("time", 0) <= 1800 else None
    except (OSError, ValueError):
        return None


def radio_busy(result):
    """A request is under way: asked for lately, and no result since."""
    asked = _radio["requested"]
    return time.time() - asked < 180 and not (result and result.get("time", 0) >= asked)


def radios_data():
    usb = usb_list()
    counts = collections.Counter(u["eff"] for u in usb)
    cards = {c["service"]: c for c in status()["dongles"]}
    jobs, job_serials = [], {job_serial(j) for j in JOBS}
    for j in jobs_offered():
        s = job_serial(j)
        configured = any(d.get("service") == j["entry"]["service"] for d in DONGLES)
        mine = [u for u in usb if u["serial"] == s and not u["pending"]]
        dev = next((u for u in mine if u["in_use"]), mine[0] if mine else None)   # of twins, the one at work
        wait = next((u for u in usb if u["pending"] == s), None)
        c = cards.get(j["entry"]["service"])
        jobs.append({"id": j["id"], "title": j["title"], "short": JOB_SHORT[j["id"]], "serial": s, "service": j["entry"]["service"],
                     "configured": configured, "usb_port": dev["usb_port"] if dev else None,
                     "waiting_port": wait["usb_port"] if wait and not dev else None,
                     "product": (dev or wait or {}).get("product"),
                     "state": c["state"] if c else ("amber" if dev else "red"),
                     "label": c["label"] if c else ("PLUGGED IN" if dev else "NOT PLUGGED IN")})
    new = [{"serial": u["eff"], "pending": bool(u["pending"]), "usb_port": u["usb_port"], "product": u["product"]}
           for u in usb if u["eff"] not in job_serials]
    spare = [{"serial": u["eff"], "pending": bool(u["pending"]), "usb_port": u["usb_port"], "product": u["product"],
              "of": JOB_SHORT[j["id"]], "sure": sure} for u, j, sure in spare_radios(usb)]
    missing = [j["id"] for j in jobs if j["configured"] and not j["usb_port"] and not j["waiting_port"]]
    result = radio_result()
    return {"jobs": jobs, "new": new, "spare": spare,
            "dupes": [{"serial": s or "(none)", "count": n} for s, n in sorted(counts.items()) if n > 1],
            "waiting": sum(1 for u in usb if u["pending"]),
            "suggest": missing[0] if len(new) == 1 and len(missing) == 1 else None,
            "can_label": restart_ready(), "busy": radio_busy(result),
            "result": result if result and result.get("kind") != "drone" else None}


def _radio_request(name):
    with lock:
        if radio_busy(radio_result()):
            return 429, "SkyHarbor is still writing to a dongle; try again in a moment"
        before, _radio["requested"] = _radio["requested"], time.time()
    try:
        open(os.path.join(RESTART_DIR, name), "w").close()
    except OSError:
        _radio["requested"] = before
        return 503, "Couldn't pass the request on"
    return 200, "Writing to the dongle"


def has_job(dev, usb):
    """Why this stick may not be given another job, or None if it may: it has no job,
    or it's an idle one that shares its serial with the radio doing the job."""
    if dev["eff"] not in {job_serial(j) for j in JOBS}:
        return None
    spare = next((sure for u, _, sure in spare_radios(usb) if u["usb_port"] == dev["usb_port"]), None)
    if spare:
        return None
    if spare is None:
        return "That dongle is already labelled for a job"
    return "SkyHarbor can't tell which of the dongles with serial %s is doing the job, because none is in use" % dev["eff"]


def request_label(job_id, port):
    if not restart_ready():
        return 503, "Radio setup isn't set up on this Pi yet"
    job = next((j for j in jobs_offered() if j["id"] == job_id), None)
    usb = usb_list()
    dev = next((u for u in usb if u["usb_port"] == port), None)
    if not job or not dev or not re.fullmatch(r"[0-9][0-9.-]{0,30}", port):
        return 400, "That dongle isn't plugged in any more"
    problem = has_job(dev, usb)
    if problem:
        return 409, problem
    if any(u["eff"] == job_serial(job) for u in usb):
        return 409, "%s already has a radio plugged in. Unplug it first." % job["title"]
    if not re.fullmatch(r"[0-9A-Za-z]{0,16}", dev["eff"]):
        return 409, "That dongle's serial has unusual characters; label it with the installer instead"
    return _radio_request("skyharbor-label.%s.%s.%s" % (job["id"], port, dev["eff"] or "none"))


def request_number():
    if not restart_ready():
        return 503, "Radio setup isn't set up on this Pi yet"
    if max(collections.Counter(u["eff"] for u in usb_list()).values(), default=0) < 2:
        return 409, "Every dongle already has its own serial"
    return _radio_request(NUMBER_REQUEST)


def request_reboot():
    if not restart_ready():
        return 503, "Radio setup isn't set up on this Pi yet"
    try:
        open(os.path.join(RESTART_DIR, REBOOT_REQUEST), "w").close()
    except OSError:
        return 503, "Couldn't pass the request on"
    return 200, "Rebooting. SkyHarbor is back in about two minutes."


def rtl_map_child():
    """Run in its own process: open each RTL-SDR by librtlsdr's number and print which USB
    device that really was, as {"bus/device": number}. Radios in use can't be opened."""
    lib = None
    for name in (ctypes.util.find_library("rtlsdr"), "librtlsdr.so.0", "librtlsdr.so.2"):
        try:
            lib = ctypes.CDLL(name) if name else None
        except OSError:
            continue
        if lib:
            break
    if not lib:
        raise SystemExit("librtlsdr isn't installed")
    lib.rtlsdr_open.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32]
    lib.rtlsdr_close.argtypes = [ctypes.c_void_p]
    lib.rtlsdr_get_device_count.restype = ctypes.c_uint32
    found = {}
    for i in range(lib.rtlsdr_get_device_count()):
        h = ctypes.c_void_p()
        if lib.rtlsdr_open(ctypes.byref(h), i) != 0:
            continue
        for fd in os.listdir("/proc/self/fd"):
            try:
                m = re.fullmatch(r"/dev/bus/usb/(\d+)/(\d+)", os.readlink("/proc/self/fd/" + fd))
            except OSError:
                continue
            if m:
                found["%d/%d" % (int(m.group(1)), int(m.group(2)))] = i
        lib.rtlsdr_close(h)
    print(json.dumps(found))


_rtl = {"nodes": None, "map": {}}


def _rtl_index(node):
    """rtl_eeprom's device number for the dongle at this USB bus/device, or None. Its serial
    isn't used, so dongles that share one can still be told apart."""
    nodes = [u["node"] for u in usb_list()]
    if _rtl["nodes"] != nodes or node not in _rtl["map"]:
        r = subprocess.run([sys.executable, os.path.abspath(__file__), "--rtl-map"],
                           capture_output=True, text=True, timeout=60)
        try:
            _rtl.update(nodes=nodes, map=json.loads(r.stdout.strip().splitlines()[-1]))
        except (ValueError, IndexError):
            _rtl.update(nodes=None, map={})
        if [u["node"] for u in usb_list()] != nodes:      # something was plugged or unplugged meanwhile
            _rtl.update(nodes=None, map={})
    return _rtl["map"].get(node)


def write_serial(port, old, new):
    """As root: write a serial to the dongle on a USB port. Returns (ok, message)."""
    usb = usb_list()
    dev = next((u for u in usb if u["usb_port"] == port), None)
    if not dev or dev["eff"] != old:
        return False, "The dongle on USB port %s changed or was unplugged; nothing was written." % port
    if any(u["eff"] == new for u in usb):
        return False, "Another dongle already has serial %s; nothing was written." % new
    if dev["in_use"]:
        return False, "The dongle on USB port %s is in use by another program; nothing was written." % port
    idx = _rtl_index(dev["node"])
    if idx is None:
        return False, "Couldn't open the dongle on USB port %s; nothing was written." % port
    r = subprocess.run(["rtl_eeprom", "-d", str(idx), "-s", new], input="y\n", capture_output=True, text=True, timeout=60)
    out = r.stdout + r.stderr
    if r.returncode != 0 or "successfully written" not in out:
        return False, "Couldn't write to the dongle on USB port %s: %s" % (
            port, (out.strip().splitlines() or ["no output"])[-1])
    # Read it back from the dongle's memory.
    r = subprocess.run(["rtl_eeprom", "-d", str(idx)], input="", capture_output=True, text=True, timeout=60)
    m = re.search(r"^Serial number:[ \t]*(\S*)", r.stdout + r.stderr, re.M)
    if not m or m.group(1) != new:
        return False, "The dongle on USB port %s didn't keep its new serial. Unplug it, plug it back in and try again." % port
    pend = {u["usb_port"]: {"node": u["node"], "serial": u["pending"]} for u in usb if u["pending"]}
    pend[port] = {"node": dev["node"], "serial": new}
    os.makedirs(os.path.dirname(PENDING_FILE), mode=0o755, exist_ok=True)
    with open(PENDING_FILE + ".tmp", "w") as f:
        json.dump(pend, f)
    os.chmod(PENDING_FILE + ".tmp", 0o644)
    os.replace(PENDING_FILE + ".tmp", PENDING_FILE)
    return True, "Serial %s written to the dongle on USB port %s." % (new, port)


def number_radios():
    """As root: give every dongle that shares a serial its own number. If the shared serial
    belongs to a job, the dongle that job's program is using keeps it."""
    usb = usb_list()
    job_serials = {j["entry"]["serial"] for j in JOBS} | {job_serial(j) for j in JOBS}
    counts = collections.Counter(u["eff"] for u in usb)
    taken, kept, done, failed = {u["eff"] for u in usb}, set(), [], []
    todo = []
    for u in usb:
        if counts[u["eff"]] < 2:
            continue
        if u["in_use"] and u["eff"] in job_serials and u["eff"] not in kept:
            kept.add(u["eff"])
            continue
        todo.append(u)
    for u in todo:
        # Letters matter: programs can take a plain 00000002 to mean "the second radio".
        new = next(s for s in ("SKY%05d" % n for n in range(1, 100000)) if s not in taken)
        ok, message = write_serial(u["usb_port"], u["eff"], new)
        print("number:", message)
        if ok:
            taken.add(new)
            done.append({"port": u["usb_port"], "serial": new})
        else:
            failed.append(message)
    text = []
    if done:
        text.append("%d dongle%s now %s own number: %s." % (len(done), "" if len(done) == 1 else "s",
                    "has its" if len(done) == 1 else "have their", ", ".join(d["serial"] for d in done)))
    text += failed
    return {"time": time.time(), "kind": "number", "ok": not failed, "changed": bool(done), "numbered": done,
            "message": " ".join(text) or "Every dongle already has its own serial."}


def start_at_boot(svc):
    """As root: turn on a job's programs, now and at every boot. Returns those that couldn't be.
    The watchdog only looks after programs that are turned on."""
    failed = []
    for unit in RESTARTABLE[svc][0]:
        try:
            if subprocess.run(["systemctl", "enable", unit], capture_output=True, timeout=60).returncode:
                failed.append(unit)
            else:
                # Its dongle may still need a replug, so don't wait for it to start.
                subprocess.run(["systemctl", "start", "--no-block", unit], capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            failed.append(unit)
    return failed


def label_dongle(job_id, port, old_serial):
    """Root helper: write a job's serial to the dongle on a USB port."""
    old = "" if old_serial == "none" else old_serial
    job = next(j for j in JOBS if j["id"] == job_id)
    new, svc = job_serial(job), job["entry"]["service"]
    res = {"kind": "label", "job": job_id, "title": job["title"], "port": port, "serial": new, "ok": False}
    usb = usb_list()                                # things may have changed since the page asked
    dev = next((u for u in usb if u["usb_port"] == port), None)
    problem = has_job(dev, usb) if dev else None
    if problem:
        res["message"] = problem + "; nothing was written."
        print("label:", res["message"])
        write_radio_result(res)
        return
    subprocess.run(["systemctl", "stop", svc], capture_output=True, timeout=60)
    try:
        res["ok"], res["message"] = write_serial(port, old, new)
        if res["ok"]:
            res["message"] = "Labelled as %s (serial %s)." % (job["title"], new)
    except (OSError, subprocess.SubprocessError) as e:
        res["message"] = "Couldn't write the label (%s)." % e.__class__.__name__
    finally:
        subprocess.run(["systemctl", "start", svc], capture_output=True, timeout=60)
    if res["ok"]:                                   # it may have been turned off while it had no radio
        failed = start_at_boot(svc)
        if failed:
            res["message"] += " But %s couldn't be set to start by itself. Is it installed?" % " and ".join(failed)
    print("label:", res["message"])
    added = False
    if res["ok"]:                                   # give the job a status card if it hasn't got one
        try:
            with open(DONGLES_FILE) as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            cfg = [dict(d) for d in DONGLES]
        if not any(d.get("service") == job["entry"]["service"] for d in cfg):
            cfg.append(dict(job["entry"]))
            with open(DONGLES_FILE, "w") as f:
                json.dump(cfg, f, indent=2)
            added = True
    if added:
        subprocess.run(["systemctl", "restart", "sdr-status"], timeout=60)
        time.sleep(4)
    write_radio_result(res)


def write_radio_result(res, name=RADIO_RESULT):
    res["time"] = time.time()
    # /run/sdr-status belongs to the page's unprivileged user, so never follow a link there.
    try:
        dfd = os.open("/run/sdr-status", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                os.unlink(name, dir_fd=dfd)
            except FileNotFoundError:
                pass
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=dfd)
            with os.fdopen(fd, "w") as f:
                json.dump(res, f)
        finally:
            os.close(dfd)
    except OSError:
        pass


def need_root(option):
    if os.geteuid() != 0:
        raise SystemExit("Run it as root:  sudo python3 /opt/sdr-status/sdr_status.py " + option)


def _identify(what, usb):
    """Ask which of these dongles is the one for a job. Returns its USB port, or None to ask again."""
    a = input("  UNPLUG just your %s dongle (leave the rest), then press Enter.\n"
              "  Or type its number from the list: " % what).strip()
    if a:
        if a.isdigit() and 1 <= int(a) <= len(usb):
            return usb[int(a) - 1]["usb_port"]
        print("  That isn't a number on the list.")
        return None
    time.sleep(2)
    left = {u["node"] for u in usb_list()}
    gone = [u for u in usb if u["node"] not in left]
    if len(gone) != 1:
        print("  Expected exactly one dongle to be unplugged, but %d were. Plug everything back in." % len(gone))
        input("  Press Enter when they're all back in. ")
        time.sleep(3)
        return None
    print("  Got it: that was the one on USB port %s." % gone[0]["usb_port"])
    while True:
        input("  Plug it back in, then press Enter. ")
        time.sleep(3)
        back = [u for u in usb_list() if u["node"] not in left]
        if len(back) == 1:
            return back[0]["usb_port"]
        print("  Expected one dongle to come back, but found %d." % len(back))


def assign_radios(job_ids):
    """Installer step, as root: with every dongle plugged in at once, give each its own serial,
    then ask which one does each job. Returns 0 when every job has its dongle."""
    jobs = [j for j in JOBS if j["id"] in job_ids]
    all_jobs = {j["entry"]["serial"] for j in JOBS}

    def missing():
        have = {u["eff"] for u in usb_list()}
        return [j for j in jobs if j["entry"]["serial"] not in have]

    def shared():
        return max(collections.Counter(u["eff"] for u in usb_list()).values(), default=0) > 1

    if not missing() and not shared():
        print("  Dongles already labelled - skipping.")
        return 0
    print("  Plug in ALL your SDR dongles now. A powered USB hub is fine, and it doesn't\n"
          "  matter if they all came with the same serial number.")
    while True:
        input("  Press Enter when they're all plugged in. ")
        time.sleep(3)
        free = [u for u in usb_list() if u["eff"] not in all_jobs or shared()]
        if len(free) >= len(missing()):
            break
        print("  Found %d unlabelled dongle(s), but %d needed (%s). Check the USB cables and the hub's power."
              % (len(free), len(missing()), ", ".join(JOB_SHORT[j["id"]] for j in missing())))
    if shared():
        print("  Some dongles share a serial number. Giving each its own...")
        res = number_radios()
        if not res["ok"]:
            print("  " + res["message"])
            return 1
    while missing():
        job = missing()[0]
        what = JOB_SHORT[job["id"]]
        usb = [u for u in usb_list() if u["eff"] not in all_jobs]
        if not usb:
            print("  There's no unlabelled dongle left for %s." % what)
            return 1
        print("\n  Unlabelled dongles:")
        for n, u in enumerate(usb, 1):
            print("    %d. %-9s  USB port %-8s %s" % (n, u["eff"] or "(none)", u["usb_port"], u["product"]))
        port = usb[0]["usb_port"] if len(usb) == 1 else _identify(what, usb)
        dev = next((u for u in usb_list() if u["usb_port"] == port), None)
        if not dev:
            continue
        ok, message = write_serial(port, dev["eff"], job["entry"]["serial"])
        print("  %s: %s" % (what, message))
        if not ok and input("  Press Enter to try again, or type stop: ").strip().lower() == "stop":
            return 1
    print("\n  The new numbers take effect once the dongles have lost power.")
    while any(u["pending"] for u in usb_list()):
        a = input("  Unplug ALL the dongles for 5 seconds, then plug them back in (any ports). With a\n"
                  "  powered hub, unplug the hub from the Pi AND from its own power instead.\n"
                  "  Press Enter when they're back in, or type skip to do it later: ").strip().lower()
        if a == "skip":
            return 0
        time.sleep(4)
        if any(u["pending"] for u in usb_list()):
            print("  Some dongles haven't lost power yet.")
        elif missing():
            print("  Not found: %s. Check that dongle's USB connection."
                  % ", ".join(JOB_SHORT[j["id"]] for j in missing()))
            if input("  Press Enter to look again, or type stop: ").strip().lower() == "stop":
                return 1
            time.sleep(2)
            if missing():
                return 1
    print()
    names = {j["entry"]["serial"]: JOB_SHORT[j["id"]] for j in JOBS}
    for u in usb_list():
        print("  %-9s %s" % (u["eff"] or "(none)", names.get(u["eff"], "spare: give it a job later on the Radio setup page")))
    return 0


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
    now = time.monotonic()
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
<title>__SITE__ status</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<style>
:root{--bg:#14181d;--card:#1f252c;--txt:#e8ecf0;--dim:#93a0ad;--link:#7cc4ff;
--green:#2fb35a;--amber:#e0a020;--red:#d9443a}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);
font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
__BAR_CSS__
h2{font-size:13px;text-transform:uppercase;letter-spacing:1px;color:var(--dim);margin:22px 16px 8px;font-weight:600}
#space div{margin:12px;padding:12px 16px;border:1px solid var(--amber);border-radius:10px;background:#2a2616}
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
.row>span:last-child{text-align:right}
.row .sw .sub{color:var(--dim);font-size:13px}.row .sw>span{color:var(--txt)}
.mono{font-family:ui-monospace,Consolas,monospace}
.acts{display:flex;align-items:center;gap:12px;padding-top:12px;border-top:1px solid #2c343d}
.rs{background:#283038;color:var(--txt);border:1px solid #3a4654;border-radius:8px;padding:0 16px;min-height:40px;
font:600 14px system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;cursor:pointer}
.rs:hover{border-color:var(--link)}
.rs:disabled{opacity:.5;cursor:default}
.rsmsg{color:var(--dim);font-size:13px}
/* Lost contact: the cards say how things were, not how they are. */
.lost .card{border-color:#3a4654;filter:grayscale(1);opacity:.6}
.lost .card .state{background:#3a4654;color:var(--txt)}
.lost .card .state::before{content:"Was: "}
.pulse{animation:p 1s ease-out}
@keyframes p{from{background:#3a4a3a}to{background:transparent}}
#others{padding:10px 16px 0;color:var(--amber)}
#ports{margin:0 12px;background:var(--card);border-radius:12px;padding:18px 20px}
#ports .wide{overflow-x:auto}
#ports .stage{position:relative;margin:0 auto}
#ports .stage>*{position:absolute}
#ports .pair,#ports .hubcase{background:#b9bfc6;border-radius:6px;padding:8px;display:flex;flex-direction:column;gap:6px}
#ports .hubcase{border-radius:8px;padding:10px;flex-flow:row wrap}
#ports .sock{width:100px;height:116px;background:#0c0f12;border:4px solid;border-radius:5px;padding:5px 6px 6px;text-align:center;font-size:13px;overflow:hidden}
#ports .tab{height:8px;border-radius:2px;margin-bottom:4px;background:#4a525b}
#ports .tab.blue{background:#2f9be8}
#ports .num{line-height:15px;color:#a3afbb}
#ports .nm{font-size:17px;line-height:20px;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#ports .how{line-height:16px;font-weight:600;white-space:nowrap}
.data{margin-top:4px;width:100%;height:26px;padding:0;border:0;border-radius:5px;font:600 13px system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--green);color:#06210f;cursor:pointer}
.data.off{background:#c93a30;color:#fff}
.data:disabled{opacity:.5;cursor:default}
#ports .net{background:#b9bfc6;border-radius:6px;padding:14px 10px}
#ports .net div{height:100%;background:#0c0f12;border-radius:3px;display:flex;align-items:center;justify-content:center;color:#c3ccd5;font-size:15px;font-weight:600}
#ports .power{border:2px solid;border-radius:8px;padding:7px 8px 8px;text-align:center;font-size:14px;font-weight:600;line-height:18px}
#ports .power b{display:block;font-size:18px;line-height:24px}
#ports .power .rs{width:100%;padding:0;margin-top:4px;min-height:44px}
#ports .hubhead{display:flex;align-items:center;gap:12px}
#ports .hubhead h3{margin:0;font-size:20px}
#ports .sub{color:#a3afbb;font-size:14px}
#ports .own{display:flex;align-items:flex-start;gap:12px;margin-top:14px;cursor:pointer;font-size:15px}
#ports .own input{width:20px;height:20px;margin:1px 0 0;accent-color:#2fc4a8;flex:none}
#ports .note{margin-top:10px;font-size:14px;color:#c3ccd5}
.ask{display:flex;flex-wrap:wrap;align-items:center;gap:12px;background:var(--bg);border:1px solid #3a4654;border-radius:8px;padding:14px 16px;margin-top:14px;line-height:1.45}
.ask>div{flex:1 1 360px;min-width:0}
.ask b{font-size:17px}.ask ol{margin:6px 0;padding-left:22px}
.ask .rs{min-height:44px}
.ask.amber{background:#2a2616;border-color:var(--amber)}.ask.green{background:#16261c;border-color:var(--green)}.ask.red{background:#2c1716;border-color:var(--red)}
.rs.danger{background:#c93a30;border-color:#c93a30;color:#fff}
#ports button:focus-visible,#ports input:focus-visible{outline:3px solid var(--link);outline-offset:2px}
#alerts .who{flex:0 0 80px;font-weight:700}
#alerts .item{align-items:baseline}
#alerts .item:first-child{align-items:center}
#alerts .t{font-size:17px}
#alerts .rs,#site .rs{min-height:44px}
#site{margin-top:10px}#site label{font-weight:700}#site .item{align-items:center}
#site input{flex:1 1 180px;min-width:0;min-height:44px;border-radius:8px;border:1px solid #3a4654;background:#14181d;color:var(--txt);padding:0 12px;font:16px system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
#site input:focus-visible,#site button:focus-visible{outline:3px solid var(--link);outline-offset:2px}
#site .sub{flex-basis:100%}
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
<div id="err" role="status"></div>
<div id="space" role="status"></div>
<h2 style="display:flex;justify-content:space-between;align-items:baseline;gap:12px">Radios <a href="/radios" style="text-transform:none;letter-spacing:0;font-size:14px;color:var(--link);text-decoration:none">Radio setup &rsaquo;</a></h2>
<main id="cards"></main>
<div id="others"></div>
<div id="portsec" hidden>
<h2 id="portsh">USB ports</h2>
<section id="ports"></section>
<p class="help" id="porthelp"></p>
</div>
<h2 id="watchdog">Watchdog</h2>
<div class="list" id="wd"></div>
<h2 id="alertsh">Alerts</h2>
<div class="list" id="alerts"></div>
<form class="list" id="site"><div class="item"><label for="sitename">Site name</label>
<input id="sitename" maxlength="30" autocomplete="off" placeholder="Home, Work or the site's name" aria-describedby="sitemsg">
<button class="rs" disabled>Save</button><div class="sub" id="sitemsg" role="status"></div></div></form>
<p class="help">You get one alert when something goes wrong, and another when it's working again. Data Off and Pi USB power don't send alerts, because someone did those on purpose.</p>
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
const DIRS = ['N','NE','E','SE','S','SW','W','NW'];
function far(r){ return r ? `<b>${r.nm < 10 ? r.nm.toFixed(1) : Math.round(r.nm)} nm ${DIRS[Math.round(r.brg/45)%8]}</b> · ${esc(r.name)}` : '-' }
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
 const sp = (j.space || []).map(x => `<div>${esc(x)}</div>`).join(''), sb = document.getElementById('space'); if (sb._h !== sp) { sb._h = sp; sb.innerHTML = sp; }
 document.getElementById('cards').innerHTML = j.dongles.map(d=>{
  let extra='';
  if(d.uplinks_per_min!==undefined) extra+=`<div class="row"><span>Ground stations (last min)</span><span>${d.uplinks_per_min} msgs</span></div><div class="row"><span>Aircraft msgs (last min)</span><span>${d.downlinks_per_min} msgs</span></div>`;
  if(d.aircraft!==undefined) extra+=`<div class="row"><span>Aircraft (with position)</span><span>${d.aircraft} (${d.with_pos})</span></div>`;
  if(d.not_updating) extra+=`<div class="row"><span>Aircraft list</span><span>${d.data_age===null ? 'missing' : 'last updated ' + ago(d.data_age)}</span></div>`;
  if(d.stations!==undefined) extra+=`<div class="row"><span>Stations heard (last hour)</span><span>${d.stations}</span></div>`;
  if(d.range){
   const what = d.service==='ais-catcher' ? 'ship' : 'aircraft';
   extra += d.range.located ? [['now',`Farthest ${what} now`],['hour','Farthest, last hour'],['today','Farthest today']].map(([k,l]) =>
     `<div class="row"><span>${l}</span><span>${far(d.range[k])}</span></div>`).join('')
    : `<div class="row"><span>Farthest ${what}</span><span>needs your station's location</span></div>`;
  }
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
    <div class="row"><span>USB</span><span title="${esc(d.usb_port || '')}">${esc(d.usb_place || d.usb_port || '-')}</span></div>
    <div class="row"><span>Service</span><span>${esc(d.service)}: ${esc(d.service_state)}</span></div>
    ${btn ? `<div class="acts">${btn}</div>` : ''}
   </div></section>`}).join('') + droneCard(j.drones) + gpsCard(j.gps);
 j.dongles.forEach(d=>prev[d.serial]=d.per_min);
 document.getElementById('others').innerHTML = j.shared.map(x => `<div style="color:#f0b040;margin-bottom:6px"><b>${x.ports.length} SDRs share serial <span class="mono">${esc(x.serial)}</span></b> (USB ${esc(x.ports.join(', '))}), so SkyHarbor can't tell them apart. <a href="/radios" style="color:var(--link)">Give each its own number in Radio setup</a></div>`).join('') + (j.others.length ? 'Other SDRs detected: ' + j.others.map(x=>`<span class="mono">${esc(x.serial)}</span> on USB ${esc(x.usb_port)}`).join(', ') + ' · <a href="/radios" style="color:var(--link)">Set it up in Radio setup</a>' : '');
 if(!scrolled && location.hash){ scrolled = true; const el = document.getElementById(location.hash.slice(1)); if(el) el.scrollIntoView(); }
}
const CLOCK = {net:'internet time', gps:'the GPS', local:'its own clock', none:'not set yet'};
function gpsCard(d){
 if(!d) return '';
 return `<section class="card ${d.state}" id="r-gps"><div class="state">${esc(d.label)}</div><div class="body">
  <div class="title">GPS</div><div class="band">Position, satellites and time</div>
  <div class="big">${d.in_use} <span class="unit">of ${d.in_view} satellites in use</span></div>
  ${d.name ? `<div class="row"><span>Receiver</span><span>${esc(d.name)}</span></div>` : ''}
  ${d.detail ? `<div class="row"><span>Problem</span><span>${esc(d.detail)}</span></div>` : ''}
  <div class="row"><span>Pi's clock goes by</span><span>${CLOCK[d.source] || ''}</span></div>
  <div class="row"><span>Time server</span><span>${d.serving ? d.clients + (d.clients === 1 ? ' device' : ' devices') + ' today' : 'Off'}</span></div>
  <div class="acts"><a class="rs" style="display:inline-flex;align-items:center;text-decoration:none" href="/gps">Sky view and time server</a></div></div></section>`;
}
let droneMsg = '';
function droneCard(d){
 if(!d) return '';
 const note = droneMsg || (d.result ? d.result.message : '');
 return `<section class="card ${d.state}" id="r-drones"><div class="state">${esc(d.label)}</div><div class="body">
  <div class="title">Drones</div><div class="band">FAA Remote ID, Wi-Fi and Bluetooth, receive only</div>
  <div class="big">${d.count} <span class="unit">heard in the last minute</span></div>
  <div class="row"><span>Last position</span><span>${ago(d.last_age)}</span></div>
  <div class="row"><span>USB</span><span title="${esc(d.boards.join(', '))}">${esc((d.places || d.boards).join(', ') || '-')}</span></div>
  ${d.detail ? `<div class="row"><span>Receiver</span><span>${esc(d.detail)}</span></div>` : ''}
  <div class="row"><label class="sw"><input type="checkbox" id="dronepilots"${d.pilots ? ' checked' : ''}><span>Show pilot positions<div class="sub">Off by default. Anyone who can open this page will see them.</div></span></label></div>
  ${d.can_flash ? `<div class="acts"><button type="button" class="rs primary" data-flash="${esc(d.boards[0])}">Set up as drone receiver</button></div>` : ''}
  ${note ? `<div class="rsmsg" style="padding-top:10px">${esc(note)}</div>` : ''}</div></section>`;
}
async function dronePost(body){
 try{ const r = await fetch('/drones', {method:'POST', headers:{'Content-Type':'application/json','X-SkyHarbor':'restart'}, body:JSON.stringify(body)});
  droneMsg = (await r.json()).message; }catch(err){ droneMsg = 'Could not reach the Pi'; }
 tick(); setTimeout(() => { droneMsg = ''; }, 20000);
}
document.addEventListener('change', e => { if(e.target.id === 'dronepilots') dronePost({action:'pilots', on:e.target.checked}); });
document.addEventListener('click', e => {
 const b = e.target.closest('button[data-flash]'); if(!b) return;
 if(confirm('Set up the ESP32-S3 on USB port ' + b.dataset.flash + ' as the drone receiver?\n\nThis erases whatever program is on that board now. If you use it for something else, such as a mesh radio, press Cancel.\n\nIt takes about a minute. Don\'t unplug it until it says it\'s done.')) dronePost({action:'flash', port:b.dataset.flash});
});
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
const opened = performance.now();
let got = null, busy = false;
function contact(){
 const since = Math.round((performance.now() - (got ?? opened)) / 1000), lost = since > SH_LOST, el = document.getElementById('err');
 document.body.classList.toggle('lost', lost);
 el.style.display = lost ? 'block' : 'none';
 if(lost) el.textContent = got === null ? "Can't reach the Pi - retrying..." : 'Lost contact with the Pi. This is how things were ' + ago(since) + '.';
}
async function tick(){
 if(busy) return;
 busy = true;
 try{S = await shGet('/status.json'); got = performance.now();
  if(loadedV === null) loadedV = S.version; else if(S.version !== loadedV) { location.reload(); return; }
  renderStatus()}
 catch(e){}
 busy = false; contact();
}
async function tickHome(){
 try{const r=await fetch('/home.json',{cache:'no-store'}); H = await r.json(); renderHome();}catch(e){}
}
let P = null, portAsk = null, portMsg = null, portHtml = '', powerAsk = false, seenResult = 0, sending = false;
// The network port is on the right of a Pi 4 and on the left of a Pi 2, 3 and 5.
const PORT_AT = {right:{near:122, far:0, net:244}, left:{near:122, far:244, net:0}};
const PORT_COLOR = {ok:'#4cce78', bad:'#f0b040', empty:'#a3afbb', other:'#7cc4ff'};
const PER_ROW = 7;
const all = j => j.ports.map(p => ({...p, key:'p' + p.n, what:'Pi port ' + p.n, can:j.can && !p.locked}))
 .concat(...j.hubs.map(h => h.sockets.map(x => ({...x, key:'s' + x.usb_port, what:`Hub on port ${h.port}, socket ${x.n}`, blue:h.usb === 3, hub:h, can:x.can && !x.locked}))));
function how(p, j){                       // a few words that fit in the socket
 if(j.power && !j.power.on) return 'No power';
 if(p.pic === 'Empty') return 'No device';
 if(!p.on || (p.hub && p.hub.gone)) return 'Offline';
 if(p.pic === 'Hub'){ const h = j.hubs.find(h => h.port === p.n), n = h && !p.hub ? h.sockets.filter(x => x.used).length : 0; return n ? n + ' in use' : 'Connected'; }
 return {'Receiving':'Receiving', 'No signal':'No signal', 'Waiting for a replug':'Replug it', "Its decoder isn't running":'Not running', 'Set it up in Radio setup':'No job yet'}[p.text]
  || (p.pic === 'Unknown' ? 'No answer' : 'Connected');
}
function sock(p, j){
 const off = !p.on, noPower = j.power && !j.power.on, away = noPower || (p.hub && p.hub.gone), empty = p.pic === 'Empty';
 const color = off || (away && !empty) ? '#ff8a80' : PORT_COLOR[p.kind], busy = j.busy || sending || away || (j.power && j.power.busy);
 const btn = p.can ? `<button type="button" class="data${off ? ' off' : ''}" data-key="${esc(p.key)}" data-do="toggle" aria-label="${esc(p.what)}, ${esc(empty ? 'empty' : p.name)}: data ${off ? 'off. Turn it on' : 'on. Turn it off'}"${busy ? ' disabled' : ''}>Data ${off ? 'Off' : 'On'}</button>` : '';
 return `<div class="sock" style="border-color:${color}${off || (away && !empty) ? ';border-style:dashed' : ''}" title="${esc(p.what + ': ' + p.name + (p.serial ? ', serial ' + p.serial : '') + ', ' + p.text)}">
  <div class="tab${p.blue ? ' blue' : ''}"></div><div class="num">${p.n}</div><div class="nm"${empty ? ' style="color:#a3afbb"' : ''}>${esc(p.pic)}</div>
  <div class="how" style="color:${color}">${how(p, j)}</div>${btn}</div>`;
}
function portPic(j, items){
 const at = PORT_AT[j.lan], TOP = 14, col = (x, ns) => `<div class="pair" style="left:${x}px;top:${TOP}px">${ns.map(n => sock(items.find(p => p.key === 'p' + n), j)).join('')}</div>`;
 const pw = j.power, on = !pw || pw.on, rows = h => Math.ceil(h.sockets.length / PER_ROW);
 let y = 0, right = '', wires = '';
 j.hubs.forEach((h, i) => {
  const height = 20 + rows(h) * 122 - 6, mid = y + 118 + TOP + height / 2, low = h.port % 2 === 0, x = (h.port < 3 ? at.near : at.far) + 58, lane = 388 - i * 9;
  const dead = !on || h.gone, list = items.filter(p => p.hub === h);
  if(h.flip) list.reverse();
  wires += `<path d="M${x} ${low ? TOP + 246 : TOP + 6}V${low ? 278 + TOP + i * 9 : 5 + i * 4}H${lane}V${mid}H406" fill="none" stroke="${dead ? '#ff8a80' : '#7cc4ff'}" stroke-width="6" stroke-linejoin="round"/>`;
  right += `<div class="hubhead" style="left:404px;top:${y + TOP}px;width:756px;height:106px"><div style="flex:1"><h3>USB ${h.usb} hub on port ${h.port}</h3>
    <div class="sub">${h.sockets.length} sockets · ${h.sockets.filter(x => x.used).length} in use${h.own ? ' · has its own power' : ''}</div></div>
    <button type="button" class="rs" data-key="flip${h.port}" data-hub="${esc(h.id)}" data-do="flip" data-value="${!h.flip}">Flip</button></div>
   <div class="hubcase" style="left:404px;top:${y + 118 + TOP}px;width:756px">${list.map(p => sock(p, j)).join('')}</div>`;
  y += 118 + height + 40;
 });
 const h = Math.max(296 + j.hubs.length * 9, y + TOP), w = j.hubs.length ? 1160 : 360;
 const box = pw ? `<div class="power" style="left:${at.net}px;top:${TOP}px;width:116px;height:112px;border-color:${on ? '#4cce78' : '#ff8a80'}">Pi USB power<b style="color:${on ? '#4cce78' : '#ff8a80'}">${on ? 'On' : 'Off'}</b>
   <button type="button" class="rs" data-key="power" data-do="${on ? 'askpower' : 'poweron'}"${pw.busy || sending || (on && !pw.can) || pw.auto ? ' disabled' : ''}>${on ? 'Power off' : 'Power on'}</button></div>` : '';
 return `<div class="wide"><div class="stage" style="width:${w}px;height:${h}px"><div style="left:0;top:${TOP + 254}px;width:360px;height:12px;border-radius:4px;background:#2c8f4e"></div>
  ${col(at.near, [1, 2])}${col(at.far, [3, 4])}<div class="net" style="left:${at.net}px;top:${TOP + 120}px;width:116px;height:134px"><div>Network</div></div>${box}
  <svg aria-hidden="true" width="410" height="${h}" style="left:0;top:0;pointer-events:none">${wires}</svg>${right}</div></div>`;
}
const list = xs => xs.length < 2 ? xs.join('') : xs.slice(0, -1).join(', ') + ' and ' + xs[xs.length - 1];
function powerPanel(j, items){
 const pw = j.power; if(!pw) return '';
 const own = j.hubs.some(h => h.own), off = pw.busy || sending ? ' disabled' : '';
 const b = (what, text, cls) => `<button type="button" class="rs ${cls}" data-key="panel-${what}" data-do="${what}"${off}>${text}</button>`;
 if(!pw.on){
  if(pw.auto) return `<div class="ask amber" role="status"><div><b>The Pi's USB power is off.</b><br>It comes back on by itself in about 30 seconds. There's nothing else to do.</div></div>`;
  const m = Math.ceil((pw.left || 0) / 60);
  return `<div class="ask amber" role="status"><div><b>The Pi's USB power is off. Now do the hub:</b><ol><li>Switch the hub's own power off.</li><li>Wait 30 seconds.</li><li>Switch it back on, then press Done.</li></ol>
   <span class="sub">If you forget, USB comes back on by itself in ${m > 1 ? m + ' minutes' : 'about a minute'}.</span></div>${b('poweron', pw.busy || sending ? 'Working...' : 'Done, power USB back on', 'primary')}</div>`;
 }
 if(pw.busy || sending === 'power') return '<div class="ask" role="status"><div><b>Working...</b><br>This can take a minute.</div></div>';
 if(powerAsk){
  const names = [...new Set(items.filter(p => p.serial).map(p => p.pic))], more = own ? "You'll need to reach the hub's power switch." : 'The Pi does it all by itself.';
  return `<div class="ask"><div><b>Cut the Pi's USB power?</b><br>${esc(names.length ? list(names) + (names.length > 1 ? ' stop' : ' stops') : 'Everything on USB stops')} for a minute or two. ${more}</div>${b('poweroff', 'Power off USB', 'danger')}${b('cancelpower', 'Cancel', '')}</div>`;
 }
 const r = pw.result;
 if(!r || r.time <= seenResult || (r.action === 'off' && r.ok)) return '';
 const back = r.back || [], missing = r.missing || [];
 const text = missing.length ? [`${list(missing)} didn't come back.`, (back.length ? list(back) + (back.length > 1 ? ' are' : ' is') + ' fine. ' : '') + "Give it a minute. If it's still missing, check the stick and its cable."]
  : r.ok && r.action !== 'off' ? [back.length ? (back.length > 1 ? 'All ' + back.length + ' radios are back.' : back[0] + ' is back.') : 'USB power is back on.', back.length ? list(back) + ' had their programs restarted.'.replace('their programs', back.length > 1 ? 'their programs' : 'its program') : '']
  : ["That didn't work.", r.message];
 return `<div class="ask ${r.ok && !missing.length ? 'green' : 'red'}" role="status"><div><b>${esc(text[0])}</b><br>${esc(text[1])}</div>${b('closepower', 'Close', '')}</div>`;
}
function renderPorts(){
 const j = P; document.getElementById('portsec').hidden = !j.show; if(!j.show) return;
 const items = all(j), asked = portAsk && items.find(p => p.key === portAsk.key && p.on);
 document.getElementById('portsh').textContent = 'USB ports · ' + j.model + (j.hubs.length ? ' and hub' + (j.hubs.length > 1 ? 's' : '') : '');
 const notes = [];
 if(j.hint) notes.push(j.hint);
 items.forEach(p => { if(p.locked) notes.push(p.what + ': ' + p.locked); else if(p.pic === 'Unknown') notes.push(p.what + ': ' + p.name + '. ' + p.text + '.'); });
 if(j.power && j.power.why) notes.push('Pi USB power: ' + j.power.why);
 if(portMsg) notes.push(portMsg); else if(j.result) notes.push(j.result.message);
 const html = portPic(j, items)
  + (asked ? `<div class="ask"><div><b>Turn off data for ${esc(asked.what.replace(/^H/, 'h'))}?</b><br>${esc(portAsk.warn)}</div><button type="button" class="rs danger" data-key="${esc(asked.key)}-yes" data-do="yes"${j.busy ? ' disabled' : ''}>Turn off data</button><button type="button" class="rs" data-key="${esc(asked.key)}-no" data-do="no">Cancel</button></div>` : '')
  + powerPanel(j, items) + notes.map(n => `<div class="note" role="status">${esc(n)}</div>`).join('')
  + (j.power ? j.hubs.map(h => `<label class="own"><input type="checkbox" data-key="own${h.port}" data-hub="${esc(h.id)}"${h.own ? ' checked' : ''}${j.power.on ? '' : ' disabled'}><span>${j.hubs.length > 1 ? 'The hub on port ' + h.port : 'This hub'} has its own power supply
     <div class="sub">The Pi can't tell for sure. With its own supply, the sticks only lose power when the Pi's USB and the hub's switch are both off.</div></span></label>`).join('') : '');
 if(html === portHtml) return;              // leave the buttons alone while nothing has changed
 portHtml = html;
 const box = document.getElementById('ports'), had = box.contains(document.activeElement) ? document.activeElement.dataset.key : null, was = box.querySelector('.wide'), left = was ? was.scrollLeft : 0;
 box.innerHTML = html;
 box.querySelector('.wide').scrollLeft = left;
 if(had){ const q = k => [...box.querySelectorAll('[data-key]:not(:disabled)')].find(b => b.dataset.key === k), b = q(had + '-no') || q(had === 'power' ? 'panel-cancelpower' : had) || q(had.replace(/-(yes|no)$/, '')); if(b) b.focus({preventScroll:true}); }
 document.getElementById('porthelp').textContent = (j.can
  ? "The ports are as you look into them with the board flat. Data Off disconnects a stick from the Pi, but it usually stays powered. It stays off after a reboot, and the watchdog leaves it alone. Pi USB power cuts the power to all four of the Pi's ports at once."
  : !j.switch ? 'The ports are as you look into them with the board flat. SkyHarbor can only turn ports off on a Raspberry Pi 4 Model B.'
  : 'The Data buttons need the one-time setup (sudo python3 /opt/sdr-status/sdr_status.py --setup) and a current Raspberry Pi OS.')
  + (j.hubs.length ? ' If the sockets run the other way on your hub, press Flip.' : '');
}
async function tickPorts(){ try{ P = await (await fetch('/ports.json', {cache:'no-store'})).json(); renderPorts(); }catch(e){} }
async function portPost(body){
 try{ const r = await fetch('/ports', {method:'POST', headers:{'Content-Type':'application/json','X-SkyHarbor':'restart'}, body:JSON.stringify(body)});
  return [r.ok, (await r.json()).message]; }catch(e){ return [false, 'Could not reach the Pi']; }
}
let msgTimer = 0;
function say(text){ portMsg = text; clearTimeout(msgTimer); if(text) msgTimer = setTimeout(() => { portMsg = null; renderPorts(); }, 20000); }
async function follow(body, busy, tries){       // ask the Pi, then keep looking until it's done
 sending = body.power ? 'power' : 'port'; renderPorts();
 const [ok, msg] = await portPost(body);
 say(ok && body.power ? null : msg);
 for(let i = 0; ok && i < tries; i++){ await new Promise(done => setTimeout(done, 1000)); await tickPorts(); if(!busy()) break; }
 sending = false;
 if(ok) say(busy() ? 'No answer from the Pi yet' : null);
 await tickPorts(); renderPorts(); tick(); tickWd();
}
function toggle(p, id){
 const how = {on:!p.on, id};
 follow(p.key[0] === 'p' ? {port:p.n, ...how} : {socket:p.usb_port, ...how}, () => P.busy, 45);
}
document.addEventListener('click', e => {
 const b = e.target.closest('#ports button[data-do]'); if(!b || sending) return;
 const what = b.dataset.do, item = k => all(P).find(p => p.key === k);
 if(what === 'toggle'){
  const p = item(b.dataset.key); if(!p) return;
  powerAsk = false;
  if(p.on && p.warn){ portAsk = {key:p.key, id:p.id, warn:p.warn}; renderPorts(); } else { portAsk = null; toggle(p, p.id); }
 } else if(what === 'yes'){
  const a = portAsk, p = a && item(a.key); portAsk = null;
  if(p && p.on) toggle(p, a.id); else renderPorts();     // a.id: what was there when it asked, not what's there now
 } else if(what === 'no'){ portAsk = null; renderPorts(); }
 else if(what === 'flip') portPost({hub:b.dataset.hub, key:'flip', value:b.dataset.value === 'true'}).then(([ok, msg]) => { if(!ok) say(msg); tickPorts(); });
 else if(what === 'askpower'){ powerAsk = true; portAsk = null; if(P.power.result) seenResult = P.power.result.time; renderPorts(); }
 else if(what === 'cancelpower'){ powerAsk = false; renderPorts(); }
 else if(what === 'closepower'){ seenResult = P.power.result.time; renderPorts(); }
 else if(what === 'poweroff'){ powerAsk = false; follow({power:P.hubs.some(h => h.own) ? 'off' : 'cycle'}, () => P.power.busy, 150); }
 else if(what === 'poweron') follow({power:'on'}, () => P.power.busy, 150);
});
document.addEventListener('change', e => {
 const b = e.target.closest('#ports input[data-hub]'); if(!b) return;
 portPost({hub:b.dataset.hub, key:'own', value:b.checked}).then(([ok, msg]) => { if(!ok) say(msg); portHtml = ''; tickPorts(); });
});
const WD_DOT = {'DROPPED':' down', 'GAVE UP':' down', 'NOT RESET':' down', 'SAME SERIAL':' amber', 'POWER CYCLE':' amber', 'RESTART':' amber', 'PORT OFF':' amber', 'PORT ON':'', 'BACK':'', 'STOPPED':' down', 'DRONES':' down', 'QUIET':' amber', 'USB POWER OFF':' amber', 'USB POWER ON':''};
function renderWd(w){
 const el = document.getElementById('wd');
 if(!w.installed){ el.innerHTML = `<div class="item"><span class="dot amber"></span><div class="grow">Not set up yet
   <div class="sub">In a terminal run <code>sudo python3 /opt/sdr-status/sdr_status.py --setup</code></div></div></div>`; return; }
 const fresh = w.last_ago < 180, on = w.enabled && fresh && !w.paused;
 const bits = [w.enabled ? 'Checks the radios every minute' : 'Turned off in /etc/skyharbor-watchdog.conf',
  'last check ' + ago(w.last_ago), w.alerts ? 'phone alerts on' : 'phone alerts off (set NTFY_TOPIC)'];
 if(w.enabled && !w.uhubctl) bits.push(w.shared_ethernet
  ? 'uhubctl not installed yet, so it leaves the USB sockets alone (resetting them could cut the wired network)'
  : 'uhubctl not installed yet, so it can only reset USB, not switch its power');
 const offs = w.off || [];
 if(offs.length) bits.push('leaving ' + offs.join(' and ') + ' alone: USB data turned off');
 if(w.gave_up) bits.push((w.cycles ? 'gave up after ' + w.cycles + (w.cycles === 1 ? ' try' : ' tries') : 'not switching USB power') + ': a radio needs a hands-on check');
 let h = `<div class="item"><span class="dot${on ? (w.missing.length ? ' down' : '') : ' amber'}"></span>
   <div class="grow">${on ? (w.missing.length ? 'A radio is missing' : offs.length ? 'All other radios present' : 'All radios present') : (w.paused && fresh ? 'Paused while USB power is off' : w.enabled ? 'Not running' : 'Off')}
   <div class="sub">${esc(bits.join(' · '))}</div></div></div>`;
 h += w.events.length ? w.events.map(e => `<div class="item"><span class="dot${WD_DOT[e.event] ?? ''}"></span>
   <div class="grow">${esc(e.event)}: ${esc(e.text)}<div class="sub">${esc(e.time)} · ${esc(e.health)}</div></div></div>`).join('')
  : '<div class="item"><div class="grow sub">No events yet. Drops, power cycles and restarts will be listed here.</div></div>';
 el.innerHTML = h;
}
async function tickWd(){ try{ renderWd(await (await fetch('/watchdog.json', {cache:'no-store'})).json()); }catch(e){} }
let A = null, testing = false, testMsg = '';
const span = m => m < 60 ? m + ' minutes' : m === 60 ? '1 hour' : m % 60 ? (m / 60).toFixed(1) + ' hours' : m / 60 + ' hours';
function when(t){
 const d = new Date(t * 1000), day = d.toDateString() === new Date().toDateString() ? 'today' : d.toLocaleDateString([], {month:'short', day:'numeric'});
 return day + ', ' + d.toLocaleTimeString([], {hour:'numeric', minute:'2-digit'});
}
function renderAlerts(){
 const a = A; if(!a) return;
 const l = a.last, good = a.on && a.running && !(l && !l.ok), busy = testing || a.busy;
 const last = !l ? 'No alerts sent yet' : `Last alert: ${l.title}, ${when(l.time)}. ` + (l.ok ? 'ntfy accepted it' + (l.test ? ', so check your phone.' : '.') : `It wasn't sent: ${l.why}.`);
 const title = !a.on ? 'Phone alerts are off' : a.running ? 'Phone alerts are on' : "Phone alerts are set up, but the watchdog isn't running";
 const color = {ok:'#4cce78', bad:'#ff8a80', wait:'#f0b040', off:'#93a0ad'};
 document.getElementById('alerts').innerHTML = `<div class="item"><span class="dot${good ? '' : ' amber'}"></span>
   <div class="grow"><div class="t">${esc(title)}</div><div class="sub" role="status"${a.on && l ? ` style="color:${l.ok ? color.ok : color.bad}"` : ''}>${a.on ? esc(busy ? 'Sending a test...' : testMsg || last)
     : 'To set them up with a QR code, run this on the Pi: <code>sudo python3 /opt/sdr-status/sdr_status.py --add-phone</code>'}</div></div>
   ${a.on ? `<button type="button" class="rs" id="testalert"${busy || !a.can_test ? ' disabled' : ''}>${busy ? 'Sending...' : 'Send test alert'}</button>` : ''}</div>`
  + (a.on ? a.radios.map(r => `<div class="item"><div class="who">${esc(r.name)}</div><div class="grow">Drops off USB · ${r.kind === 'gps' ? 'stops sending · no fix for 30 minutes' : r.kind === 'drones' ? 'stops sending' : 'program stops' + (r.quiet ? ' · silent for ' + span(r.quiet) : '')}
    <div class="sub" style="color:${color[r.state]}">${esc(r.text)}${r.at ? ', alert sent ' + esc(when(r.at)) : ''}</div></div></div>`).join('') : '');
}
async function tickAlerts(){ try{ A = await (await fetch('/alerts.json', {cache:'no-store'})).json(); renderAlerts(); renderSite(); }catch(e){} }
const siteBox = document.getElementById('sitename'), siteBtn = document.querySelector('#site button'), siteSays = document.getElementById('sitemsg');
let siteWas = null, siteBusy = false, siteErr = '';
function renderSite(){
 if(A && A.site !== undefined && !siteBusy){                     // don't touch what someone is typing
  if(siteWas === null || siteBox.value === siteWas) siteBox.value = A.site;
  siteWas = A.site;
  const b = document.getElementById('brand');
  if(b.textContent !== A.page_name){ b.textContent = A.page_name; document.title = A.page_name + ' status'; }
 }
 const typed = siteBox.value.trim().replace(/\s+/g, ' ').replace(/(^|\s)sky\s?harbor$/i, '').trim();
 siteBtn.disabled = siteBusy || siteWas === null || siteBox.value === siteWas;
 siteBtn.textContent = siteBusy ? 'Saving...' : 'Save';
 siteSays.style.color = siteErr ? '#ff8a80' : '';
 siteSays.textContent = siteErr || `Alerts ${siteBox.value === siteWas ? 'start' : 'will start'} with "${(typed + ' Sky Harbor').trim()}:"`;
}
siteBox.addEventListener('input', () => { siteErr = ''; renderSite(); });
document.getElementById('site').addEventListener('submit', async e => {
 e.preventDefault(); if(siteBtn.disabled) return;
 siteBusy = true; siteErr = ''; renderSite();
 try{
  const r = await fetch('/alerts', {method:'POST', headers:{'Content-Type':'application/json','X-SkyHarbor':'restart'}, body:JSON.stringify({action:'name', name:siteBox.value})}), j = await r.json();
  if(r.ok) siteWas = null; else siteErr = j.message;
 }catch(err){ siteErr = 'Could not reach the Pi'; }
 siteBusy = false; await tickAlerts(); renderSite();
});
document.addEventListener('click', async e => {
 if(!e.target.closest('#testalert') || testing) return;
 testing = true; testMsg = ''; renderAlerts();
 try{
  const r = await fetch('/alerts', {method:'POST', headers:{'Content-Type':'application/json','X-SkyHarbor':'restart'}, body:'{}'}), j = await r.json();
  if(!r.ok) testMsg = j.message;
  for(let i = 0; r.ok && i < 45; i++){ await new Promise(ok => setTimeout(ok, 1000)); await tickAlerts(); if(!A.busy) break; }
  if(r.ok && A.busy) testMsg = 'No answer from the Pi yet';
 }catch(err){ testMsg = 'Could not reach the Pi'; }
 testing = false; await tickAlerts(); renderAlerts();
 const b = document.getElementById('testalert'); if(b) b.focus({preventScroll:true});
 if(testMsg) setTimeout(() => { testMsg = ''; renderAlerts(); }, 15000);
});
tickAlerts(); setInterval(tickAlerts, 15000);
tick(); setInterval(tick,2000); setInterval(contact,1000); document.addEventListener('visibilitychange', () => { if(!document.hidden) tick(); }); tickHome(); setInterval(tickHome,10000); tickUpd(); setInterval(tickUpd,15000); tickWd(); setInterval(tickWd,15000); tickPorts(); setInterval(tickPorts,5000);
</script></body></html>"""


MAP_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__SITE__ map</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="stylesheet" href="lib/leaflet.css">
<link rel="stylesheet" href="lib/mapdraw.css?v=__VERSION__">
<script src="lib/leaflet.js"></script>
<style>
:root{--bg:#14181d;--card:#1f252c;--txt:#e8ecf0;--dim:#93a0ad;
--adsb:#4ea3ff;--uat:#e0a020;--ship:#2fc4a8;--fixed:#b48cff;--aprs:#ff6fb5;--drone:#c6e94c;--red:#d9443a;
--muted:var(--dim);--mono:ui-monospace,Consolas,monospace;--body:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;--display:var(--body)}
*{box-sizing:border-box}
html,body{height:100%;margin:0;background:var(--bg);color:var(--txt);
font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
body{display:flex;flex-direction:column}
__BAR_CSS__
#mapBox{flex:1;background:#0e1114}
#mapBox.nolabels .lab{display:none}
#mapBox.still *{animation:none!important}
.symbols .sw{display:none}
.leaflet-tile-pane{filter:invert(1) hue-rotate(180deg) brightness(.85) contrast(.9) saturate(.5)}
#legend{position:absolute;z-index:1000;right:10px;bottom:24px;background:rgba(31,37,44,.94);
border-radius:12px;padding:10px 14px;font-size:14px;min-width:190px;box-shadow:0 2px 10px rgba(0,0,0,.5)}
#legend label{display:flex;align-items:center;gap:8px;padding:4px 0;cursor:pointer}
#legend .n{margin-left:auto;font-variant-numeric:tabular-nums;color:var(--dim)}
.sw{width:12px;height:12px;border-radius:3px;display:inline-block}
#err{display:none;position:absolute;z-index:1001;left:60px;right:10px;width:fit-content;padding:10px 14px;border-radius:8px;background:var(--red);color:#fff;font-weight:700}
#err.part{background:#8a5a00}
/* Lost contact: what's on the map is where things were, not where they are. */
#mapBox.old .leaflet-marker-pane{opacity:.4;filter:grayscale(1)}
#mapBox.old *{animation:none!important}
#ages .bad{color:#ffb84d;font-weight:700}
.leaflet-popup-content-wrapper,.leaflet-popup-tip{background:var(--card);color:var(--txt)}
.leaflet-popup-content{margin:10px 14px;font-size:14px;line-height:1.45}
.pt{font-size:16px;font-weight:700}.pd{color:var(--dim)}
.tag{display:inline-block;font-size:11px;font-weight:700;border-radius:4px;padding:1px 5px;margin-left:6px;color:#111}
.ico{background:none;border:none}
.lbl{position:absolute;left:22px;top:3px;white-space:nowrap;font-size:11px;font-weight:600;
color:var(--txt);text-shadow:0 0 3px #000,0 0 3px #000}
.uatlbl{color:var(--uat)}
#emerg{display:flex;flex-direction:column;background:#5a1414;border-bottom:2px solid var(--red)}
#emerg:empty{display:none}
#emerg div{display:flex;align-items:center;flex-wrap:wrap;gap:6px 14px;padding:8px 16px;font-size:16px;font-weight:600}
#emerg b{background:var(--red);color:#fff;border-radius:6px;padding:2px 10px}
#emerg button{margin-left:auto;min-height:36px;padding:0 14px;border-radius:8px;border:1px solid #ffb4b4;background:none;color:#fff;font:600 14px inherit;font-family:inherit;cursor:pointer}
.lbl.emlbl{left:34px;top:6px;font-size:13px;font-weight:700;color:#fff;background:var(--red);border-radius:4px;padding:1px 6px;text-shadow:none}
.emring{position:absolute;left:-10px;top:-10px;width:56px;height:56px;border:3px solid #ff5a4d;border-radius:50%;animation:emring 1s ease-in-out infinite alternate}
@keyframes emring{from{opacity:1}to{opacity:.35}}
@media (prefers-reduced-motion:reduce){.emring{animation:none}}
.emtxt{color:#ff8a80;font-weight:700}
.cachel{color:var(--dim);font-size:12px;padding-top:6px;border-top:1px solid #2c343d;margin-top:4px}
.leaflet-container a{color:#7cc4ff}
</style></head><body>
__BAR__
<div id="emerg" role="alert"></div>
<div id="mapBox"></div>
<div id="err" role="status"></div>
<div id="legend">
 <label><input type="checkbox" id="t1090" checked><span class="sw" style="background:var(--adsb)"></span>Aircraft 1090<span class="n" id="n1090">0</span></label>
 <label><input type="checkbox" id="tuat" checked><span class="sw" style="background:var(--uat)"></span>Aircraft UAT 978<span class="n" id="nuat">0</span></label>
 <label><input type="checkbox" id="tship" checked><span class="sw" style="background:var(--ship)"></span>Ships<span class="n" id="nship">0</span></label>
 <label><input type="checkbox" id="tfixed"><span class="sw" style="background:var(--fixed)"></span>Buoys &amp; base stations<span class="n" id="nfixed">0</span></label>
 <label id="laprs" hidden><input type="checkbox" id="taprs" checked><span class="sw" style="background:var(--aprs)"></span>APRS stations<span class="n" id="naprs">0</span></label>
 <label id="ldrone" hidden><input type="checkbox" id="tdrone" checked><span class="sw" style="background:var(--drone)"></span>Drones<span class="n" id="ndrone">0</span></label>
 <label><input type="checkbox" id="tlbl" checked>Labels</label>
 <label id="llight" hidden><input type="checkbox" id="tlight" checked>Lights and motion</label>
 <div id="ages" class="cachel"></div>
 <div id="cache" class="cachel"></div>
</div>
<script>
// What CommsUnit's drawing code (symbols/mapdraw.js, GPL v3) expects to find on the page.
const UNITS = 'mi', TOKEN = '__VERSION__', HL = new Set(), ACS = new Map(), DEMO = {};
const TACT = {of: () => null, label: e => e.label};
const CONTROLS = {'#mapNightLights':{checked:true}, '#mapAtonFlash':{checked:true}, '#mapLightBr':{value:70}, '#mapWxLab':{checked:false}};
const $ = s => CONTROLS[s] || null;
</script>
<script src="lib/mapdraw.js?v=__VERSION__"></script>
<script src="lib/aircraft.js?v=__VERSION__"></script>
<script>
// Without the symbols (not downloaded yet), the map uses the simple shapes below.
const SYM = (() => { try { return !!MAPDRAW && !!acSymbol; } catch(e) { return false; } })();
// One zoom level for each notch of the mouse wheel. Leaflet adds up how far the wheel says it turned and rounds up, which
// made one notch 2 to 4 levels. With a level this far off, it always rounds up to 1. It waits 100 ms so that a wheel that
// scrolls smoothly, sending many small turns for a notch, counts once too.
const map = L.map('mapBox', {zoomControl:true, worldCopyJump:true, wheelPxPerZoomLevel:10000, wheelDebounceTime:100}).setView(__CENTER__);
// OpenStreetMap's standard map (no key needed) through the Pi's tile cache,
// darkened in CSS to match SkyHarbor
L.tileLayer('tiles/{z}/{x}/{y}.png', {
  maxZoom: 19,
  attribution:'&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'}).addTo(map);
let last = null;             // the newest map.json, to draw again after zooming
let em = [];                 // the aircraft in it that send an emergency, on the map or not
const layers = {a1090:L.layerGroup().addTo(map), uat:L.layerGroup().addTo(map),
  ship:L.layerGroup().addTo(map), fixed:L.layerGroup(), aprs:L.layerGroup().addTo(map), drone:L.layerGroup().addTo(map)};
const toggles = {t1090:'a1090', tuat:'uat', tship:'ship', tfixed:'fixed', taprs:'aprs', tdrone:'drone'};
for (const [id, k] of Object.entries(toggles)) {
  const el = document.getElementById(id);
  try { const v = localStorage.getItem('sh_'+id); if (v !== null) el.checked = v === '1'; } catch(e) {}
  const apply = () => { el.checked ? layers[k].addTo(map) : map.removeLayer(layers[k]);
    try { localStorage.setItem('sh_'+id, el.checked ? '1' : '0'); } catch(e) {} };
  el.addEventListener('change', () => { apply(); banner(); }); apply();
}
const mapBox = document.getElementById('mapBox'), lblBox = document.getElementById('tlbl');
lblBox.addEventListener('change', () => { mapBox.classList.toggle('nolbl', !lblBox.checked); mapBox.classList.toggle('nolabels', !lblBox.checked); });
if (SYM) {
  MAPDRAW.follow = null;
  MAPDRAW.sz = () => Math.round(Math.min(44, Math.max(18, 26 + (map.getZoom() - 10) * 2)));   // bigger as you zoom in
  document.body.classList.add('symbols');
  document.getElementById('llight').hidden = false;
  const box = document.getElementById('tlight');
  try { box.checked = localStorage.getItem('sh_tlight') !== '0'; } catch(e) {}
  const set = () => { for (const c of ['aclights', 'acnav', 'shnav', 'contrails']) mapBox.classList.toggle(c, box.checked);
    mapBox.classList.toggle('still', !box.checked); CONTROLS['#mapAtonFlash'].checked = box.checked; };
  box.addEventListener('change', () => { set(); try { localStorage.setItem('sh_tlight', box.checked ? '1' : '0'); } catch(e) {} });
  set(); map.on('zoomend', () => { if (last) render(last); });
} else setInterval(async () => {      // they may have arrived since
  try { if ((await Promise.all(['mapdraw.js', 'aircraft.js'].map(n => fetch('lib/' + n)))).every(r => r.ok)) location.reload(); } catch(e) {}
}, 60000);
document.head.insertAdjacentHTML('beforeend','<style>.nolbl .lbl:not(.emlbl){display:none}</style>');

function esc(s){return String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
// CommsUnit's icon for something on the map. ents keeps what its code remembers between updates, such as a ship's last heading.
const ents = {};
function symIcon(key, e) { return MAPDRAW.icon(ents[key] = Object.assign(ents[key] || {}, e, {key})); }
function acIcon(key, a, name) {
  const ic = symIcon(key, Object.assign(acSymbol(a), {ac:true, hex:a.hex, label:name, lat:a.lat, lon:a.lon, sq:a.squawk, em:EM_SENT.has(a.emergency) ? a.emergency : '', vr:a.vr, speed:a.gs, course:a.track,
    alt:a.alt === 'ground' ? 0 : typeof a.alt === 'number' ? Math.round(a.alt) : null, gnd:a.alt === 'ground'}));
  const t = emText(a);         // say what it means, instead of CommsUnit's code or EMERG
  if (t) ic.options.html = ic.options.html.replace(/(<span class="band sq"[^>]*>)[^<]*/, (_, tag) => tag + t);
  return ic;
}
function shipIcon(key, s) {
  return symIcon(key, {ship:true, mmsi:s.mmsi, label:s.name || String(s.mmsi), name:s.name, type:s.type, status:s.nav, len:s.len, sog:s.sog, cog:s.cog, hdg:s.heading, lat:s.lat, lon:s.lon});
}
function buoyIcon(key, s) {
  const a = s.aid || {}, v = / \[V\]$/;       // AIS-catcher marks a virtual one, which isn't really there, with [V]
  return symIcon(key, {aton:true, mmsi:s.mmsi, label:(s.name || '').replace(v, ''), atype:a.atype, off:!!a.off, virt:!!a.virt || v.test(s.name || '')});
}
// Not called aprsIcon: CommsUnit's code has a function of that name, and this one would replace it.
function stationIcon(key, p) {
  return symIcon(key, {label:p.call, obj:!!p.src && p.src !== p.call, rf:true, symT:(p.symbol || '')[0] || '/', symC:(p.symbol || '')[1] || '.', speed:p.speed, course:p.course, lat:p.lat, lon:p.lon});
}
const PLANE = c => `<path d="M12 2 L13.6 9 L21 13 L21 14.6 L13.6 12.6 L13.2 18.4 L15.6 20.2 L15.6 21.6 L12 20.6 L8.4 21.6 L8.4 20.2 L10.8 18.4 L10.4 12.6 L3 14.6 L3 13 L10.4 9 Z" fill="${c}" stroke="#000" stroke-width=".8"/>`;
const BOAT = c => `<path d="M12 2 L17 17 L12 14.5 L7 17 Z" fill="${c}" stroke="#000" stroke-width=".8"/>`;
const STILL = c => `<circle cx="12" cy="12" r="5" fill="${c}" stroke="#000" stroke-width=".8"/>`;
const FIXED = c => `<path d="M12 6 L18 12 L12 18 L6 12 Z" fill="${c}" stroke="#000" stroke-width=".8"/>`;
const APRSMOV = c => `<path d="M12 3 L18 19 L12 15.5 L6 19 Z" fill="${c}" stroke="#000" stroke-width=".8"/>`;
const APRSFIX = c => `<circle cx="12" cy="12" r="6.5" fill="none" stroke="${c}" stroke-width="2.4"/><circle cx="12" cy="12" r="2.6" fill="${c}"/>`;
const DRONE = c => `<g fill="none" stroke="#000" stroke-width="4"><path d="M7 7 L17 17 M17 7 L7 17"/></g><g fill="none" stroke="${c}" stroke-width="2"><path d="M7 7 L17 17 M17 7 L7 17"/><circle cx="6" cy="6" r="3.4"/><circle cx="18" cy="6" r="3.4"/><circle cx="6" cy="18" r="3.4"/><circle cx="18" cy="18" r="3.4"/></g>`;
const PILOT = c => `<circle cx="12" cy="8" r="3.6" fill="${c}" stroke="#000" stroke-width=".8"/><path d="M5.5 20 a6.5 6.5 0 0 1 13 0 Z" fill="${c}" stroke="#000" stroke-width=".8"/>`;
function icon(shape, color, rot, label, lblClass) {
  const svg = `<svg width="24" height="24" viewBox="0 0 24 24" style="transform:rotate(${rot||0}deg)">${shape(color)}</svg>`;
  const lbl = label ? `<span class="lbl ${lblClass||''}">${esc(label)}</span>` : '';
  return L.divIcon({className:'ico', html:`<div style="position:relative">${svg}${lbl}</div>`, iconSize:[24,24], iconAnchor:[12,12], popupAnchor:[0,-10]});
}
// The three squawk codes that mean trouble.
const EMERG = {'7500':'Hijacking', '7600':'Radio failure', '7700':'Emergency'};
// An aircraft can also send an emergency without squawking one of them. Anything else in the field, such as none or reserved, isn't one.
const EM_SENT = new Map([['general','Emergency'], ['unlawful','Hijacking'], ['nordo','Radio failure'],
  ['lifeguard','Medical emergency'], ['minfuel','Minimum fuel'], ['downed','Downed aircraft']]);
// What to call an aircraft's emergency, or '' if it has none. An emergency squawk decides.
const emText = a => EMERG[a.squawk] ? a.squawk + ' ' + EMERG[a.squawk] : EM_SENT.get(a.emergency) || '';
function emIcon(a, name) {
  const svg = `<svg width="36" height="36" viewBox="0 0 24 24" style="transform:rotate(${a.track||0}deg)">${PLANE('#ff5a4d')}</svg>`;
  return L.divIcon({className:'ico', html:`<div style="position:relative"><span class="emring"></span>${svg}<span class="lbl emlbl">${esc(name)} · ${emText(a)}</span></div>`,
    iconSize:[36,36], iconAnchor:[18,18], popupAnchor:[0,-16]});
}
// The banner: one line for each aircraft, even if both receivers hear it (an emergency squawk on either
// decides). Like the map, it leaves out a layer that's turned off. Rewritten only when it changes.
let emHtml = '';
function banner() {
  const by = new Map();
  for (const e of em) if (map.hasLayer(e.layer) && (!by.has(e.a.hex) || EMERG[e.a.squawk] && !EMERG[by.get(e.a.hex).a.squawk])) by.set(e.a.hex, e);
  const one = [...by.values()];
  const html = one.slice(0, 3).map(e => `<div><b>${emText(e.a)}</b><span>${esc(e.name)}</span><small aria-live="off" data-seen="${e.a.seen_s}"></small><button type="button" data-em="${esc(e.key)}">Show on map</button></div>`).join('')
    + (one.length > 3 ? `<div>and ${one.length - 3} more</div>` : '');
  if (html.replace(/data-seen="[^"]*"/g, '') === emHtml.replace(/data-seen="[^"]*"/g, '')) {     // only the ages have changed
    document.querySelectorAll('#emerg small').forEach((el, i) => { el.dataset.seen = one[i].a.seen_s; });
    return;
  }
  document.getElementById('emerg').innerHTML = emHtml = html; map.invalidateSize();
}
document.getElementById('emerg').addEventListener('click', e => {
  const b = e.target.closest('button[data-em]'), m = b && markers[b.dataset.em]; if (!m) return;
  map.setView(m.getLatLng(), Math.max(map.getZoom(), 10)); m.openPopup();
});
const fmt = (v, u) => v === null || v === undefined ? '-' : (typeof v === 'number' ? Math.round(v).toLocaleString() : esc(v)) + (u||'');
function acPopup(a) {
  const tag = a.src === 'UAT' ? '<span class="tag" style="background:var(--uat)">UAT</span>' : '<span class="tag" style="background:var(--adsb)">1090</span>';
  return `<div class="pt">${esc(a.flight || a.hex.toUpperCase())}${tag}</div>
   <div class="pd">ICAO ${esc(a.hex.toUpperCase())}${emText(a) && !EMERG[a.squawk] ? ` · <span class="emtxt">${emText(a)}</span>` : (a.squawk?' · squawk '+esc(a.squawk):'') + (EMERG[a.squawk]?` <span class="emtxt">${EMERG[a.squawk]}</span>`:'')}</div>
   ${a.t ? 'Type '+esc(a.t)+'<br>' : ''}Altitude ${a.alt==='ground'?'on ground':fmt(a.alt,' ft')}<br>Speed ${fmt(a.gs,' kt')} · Track ${fmt(a.track,'°')}<br>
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
function aprsPopup(p) {
  const moving = p.speed !== null && p.speed >= 2;
  const ago = p.age < 60 ? p.age + ' s' : p.age < 3600 ? Math.round(p.age/60) + ' min' : (p.age/3600).toFixed(1) + ' h';
  return `<div class="pt">${esc(p.call)}<span class="tag" style="background:var(--aprs)">APRS</span></div>
   ${p.src && p.src !== p.call ? `<div class="pd">Object from ${esc(p.src)}</div>` : ''}
   ${moving ? `Speed ${fmt(p.speed,' kt')} · Course ${fmt(p.course,'°')}<br>` : ''}${p.alt_ft != null ? `Altitude ${fmt(p.alt_ft,' ft')}<br>` : ''}
   ${p.comment ? esc(p.comment) + '<br>' : ''}${p.status ? esc(p.status) + '<br>' : ''}
   <span class="pd">Heard ${ago} ago${p.via && p.via !== p.src ? ' via ' + esc(p.via) : ''}</span><br>
   <a href="https://aprs.fi/#!call=a%2F${encodeURIComponent(p.src || p.call)}" target="_blank" rel="noopener">aprs.fi</a>`;
}
const PWHAT = {live:'Pilot', takeoff:'Takeoff point', fixed:'Pilot (fixed position)'};
function dronePopup(d) {
  const st = {ground:'On the ground', airborne:'Airborne', emergency:'Reports an emergency', 'rid-failure':'Reports a Remote ID fault'}[d.status] || '';
  return `<div class="pt">${esc(droneName(d))}<span class="tag" style="background:var(--drone)">DRONE</span></div>
   <div class="pd">${esc([d.ua, d.idt ? d.idt + ' ' + d.id : 'sends no ID'].filter(Boolean).join(' · '))}</div>
   ${st ? esc(st) + '<br>' : ''}Altitude ${fmt(d.alt,' ft')} (GPS)${d.hgt != null ? ` · ${fmt(d.hgt,' ft')} above ${d.hgtRef === 'ground' ? 'ground' : 'takeoff'}` : ''}<br>
   Speed ${fmt(d.spd,' kt')} · Track ${fmt(d.trk,'°')}<br>${d.desc ? esc(d.desc) + '<br>' : ''}${d.op ? 'Operator ' + esc(d.op) + '<br>' : ''}
   <span class="pd">Heard ${d.age} s ago · Remote ID isn't verified</span>`;
}
const droneName = d => d.idt ? '…' + d.id.slice(-6) : 'Drone';
// Keep one marker per object and move it, so open popups stay open.
const markers = {};
// An icon that hasn't changed is left alone, so its lights and rotors don't start over.
const look = ic => ic.options.className + ic.options.html.replace(/animation-delay:[^;"]*|\bid="[^"]*"|url\(#[^)]*\)/g, '');
function upsert(key, layer, ll, ic, popup) {
  let m = markers[key];
  if (!m) { m = markers[key] = L.marker(ll, {icon: ic}).bindPopup(popup); m._layer = layer; layer.addLayer(m); }
  else {
    if (m._layer !== layer) { m._layer.removeLayer(m); layer.addLayer(m); m._layer = layer; }
    m.setLatLng(ll); m.setPopupContent(popup);
    if (look(ic) !== m._look) m.setIcon(ic);
  }
  m._look = look(ic); m._seen = true;
  if (ic._lamp) LAMPS.add(m.getElement() && m.getElement().querySelector('.lamp'), ic._lamp, key);
}
const SHIP_FADE = 600;         // seconds without a message before a ship fades. AIS-catcher drops it after 30 minutes.
let centred = __CENTRED__, home = null;
function render(j) {
  last = j;
  if (j.station && !home) {
    home = L.circleMarker([j.station.lat, j.station.lon], {radius:6, color:'#fff', weight:2, fillColor:'#d9443a', fillOpacity:1})
      .bindPopup('<div class="pt">SkyHarbor station</div>').addTo(map);
    if (!centred) { map.setView([j.station.lat, j.station.lon], 9); centred = true; }
  }
  for (const k in markers) markers[k]._seen = false;
  let n1090 = 0, nuat = 0, nship = 0, nfixed = 0;
  em = [];
  for (const a of j.aircraft) {
    const uat = a.src === 'UAT';
    uat ? nuat++ : n1090++;
    const name = a.flight || a.hex.toUpperCase(), label = name + (uat ? ' UAT' : ''), key = 'a' + a.src + a.hex, layer = uat ? layers.uat : layers.a1090;
    if (emText(a)) {
      a.seen_s = Number(a.seen) || 0;
      em.push({a, name, key, layer});
      upsert(key, layer, [a.lat, a.lon], SYM ? acIcon(key, a, name) : emIcon(a, name), acPopup(a)); markers[key].setZIndexOffset(10000);
      continue;
    }
    upsert(key, layer, [a.lat, a.lon],
      SYM ? acIcon(key, a, label) : icon(PLANE, uat ? '#e0a020' : '#4ea3ff', a.track, label, uat ? 'uatlbl' : ''), acPopup(a)); markers[key].setZIndexOffset(0);
  }
  for (const s of j.ships) {
    s.fixed = s.kind === 'Base station' || s.kind === 'Aid to navigation';
    s.fixed ? nfixed++ : nship++;
    const moving = s.sog !== null && s.sog >= 0.5;
    const shape = s.fixed ? FIXED : (moving ? BOAT : STILL);
    const rot = moving ? (s.cog ?? s.heading ?? 0) : 0;
    upsert('s' + s.mmsi, s.fixed ? layers.fixed : layers.ship, [s.lat, s.lon],
      SYM && s.kind !== 'Base station' ? (s.fixed ? buoyIcon : shipIcon)('s' + s.mmsi, s) : icon(shape, s.fixed ? '#b48cff' : '#2fc4a8', rot, s.name || (s.fixed ? '' : String(s.mmsi))), shipPopup(s));
    markers['s' + s.mmsi].setOpacity(!s.fixed && s.age > SHIP_FADE ? .45 : 1);
  }
  document.getElementById('laprs').hidden = !j.aprs_on;
  let naprs = 0;
  for (const p of (j.aprs || [])) {
    naprs++;
    const moving = p.speed !== null && p.speed >= 2;
    upsert('p' + p.call, layers.aprs, [p.lat, p.lon],
      SYM ? stationIcon('p' + p.call, p) : icon(moving ? APRSMOV : APRSFIX, '#ff6fb5', moving ? (p.course || 0) : 0, p.call), aprsPopup(p));
  }
  document.getElementById('naprs').textContent = naprs;
  document.getElementById('ldrone').hidden = !j.drones_on;
  for (const d of (j.drones || [])) {
    upsert('d' + d.id, layers.drone, [d.lat, d.lon], SYM ? symIcon('d' + d.id, {drone:true, label:droneName(d), status:d.status, lost:d.age > 15}) : icon(DRONE, d.status === 'emergency' ? '#ff5a4d' : '#c6e94c', 0, droneName(d)), dronePopup(d));
    markers['d' + d.id].setOpacity(d.age > 15 && !SYM ? .5 : 1);
    if (d.pilot) upsert('o' + d.id, layers.drone, [d.pilot.lat, d.pilot.lon], icon(PILOT, SYM ? '#b07cf7' : '#c6e94c', 0, PWHAT[d.pilot.kind]),
      `<div class="pt">${esc(PWHAT[d.pilot.kind])}</div><div class="pd">of drone ${esc(droneName(d))}, as the drone reports it</div>`);
  }
  document.getElementById('ndrone').textContent = (j.drones || []).length;
  for (const k in markers) if (!markers[k]._seen) { markers[k]._layer.removeLayer(markers[k]); delete markers[k]; delete ents[k]; }
  banner();
  document.getElementById('n1090').textContent = n1090;
  document.getElementById('nuat').textContent = nuat;
  document.getElementById('nship').textContent = nship;
  document.getElementById('nfixed').textContent = nfixed;
  const c = j.cache;
  document.getElementById('cache').textContent = !c ? '' : c.saving
    ? `Map saved on Pi: ${c.tiles.toLocaleString()} tiles, ${c.mb} MB`
    : 'Map not saved on Pi (cache folder not writable)';
}
// How old the data is. Counted here every second, so it keeps growing when nothing arrives.
const SRC = {'1090':['Aircraft 1090', 'decoder'], UAT:['Aircraft UAT 978', 'decoder'], AIS:['Ships', 'AIS-catcher']};
const opened = performance.now();
let got = null, busy = false, saidErr = '';
const span = s => s < 90 ? Math.round(s) + ' s' : s < 5400 ? Math.round(s / 60) + ' min' : s < 172800 ? Math.round(s / 3600) + ' h' : Math.round(s / 86400) + ' days';
// For ships, how long since the last message: AIS-catcher answers even when its radio hears nothing.
const dataAge = (s, since) => { const a = s.ok && s.heard !== undefined ? s.heard : s.age;
  return a !== null ? span(a + since) : s.ok && s.heard !== undefined ? 'nothing heard yet' : 'none'; };
function ages() {
  const since = (performance.now() - (got ?? opened)) / 1000, lost = since > SH_LOST, src = last && last.sources || [];
  const lines = lost ? [got === null ? "Can't reach the Pi - retrying..." : `Lost contact with the Pi. This is where things were ${span(since)} ago.`]
    : src.filter(s => !s.ok).map(s => `${SRC[s.src][0]}: ${SRC[s.src][1]} not updating` + (s.age === null ? '' : ` (last data ${span(s.age + since)} ago)`));
  const box = document.getElementById('err'), text = lines.join('\n');
  if (text !== saidErr) { box.innerHTML = lines.map(l => `<div>${esc(l)}</div>`).join(''); saidErr = text; }
  box.style.top = mapBox.offsetTop + 12 + 'px';       // below the bar, which is taller on a phone
  box.style.display = lines.length ? 'block' : 'none'; box.className = lost ? '' : 'part';
  mapBox.classList.toggle('old', lost && got !== null);
  for (const el of document.querySelectorAll('#emerg small')) el.textContent = lost ? `No contact now. Heard ${span(Number(el.dataset.seen) + since)} ago.` : '';
  document.getElementById('ages').innerHTML = src.length ? 'Data age: ' + src.map(s =>
    `<span class="${s.ok && !lost ? '' : 'bad'}">${s.src === 'UAT' ? '978' : esc(s.src)} ${dataAge(s, since)}</span>`).join(' · ') : '';
}
async function tick() {
  if (busy) return;
  busy = true;
  try { const j = await shGet('map.json'); got = performance.now(); render(j); }
  catch(e) {}
  busy = false; ages();
}
tick(); setInterval(tick, 2000); setInterval(ages, 1000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) tick(); });
</script>
__BAR_JS__
</body></html>"""


RADIOS_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__SITE__ radio setup</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<style>
:root{--bg:#14181d;--card:#1f252c;--txt:#e8ecf0;--dim:#93a0ad;--link:#7cc4ff;--green:#2fb35a;--amber:#e0a020;--red:#d9443a;--teal:#2fc4a8}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
__BAR_CSS__
main{padding:20px 24px 28px;display:flex;flex-direction:column;gap:16px;max-width:1280px}
.back{color:var(--link);text-decoration:none;font-size:14px}
h1{margin:6px 0 4px;font-size:28px}
.lead{margin:0;color:var(--dim);font-size:15px}
.box{display:flex;align-items:flex-start;gap:12px;border-radius:10px;padding:12px 16px;font-size:15px;line-height:1.45}
.box.amber{background:#2a2616;border:1px solid var(--amber)}
.box.red{background:#2c1716;border:1px solid var(--red)}
.box.green{background:#16261c;border:1px solid var(--green);flex-direction:column;gap:8px}
.dot{width:10px;height:10px;border-radius:50%;flex:none;margin-top:6px}
.dot.green{background:var(--green)}.dot.amber{background:var(--amber)}.dot.red{background:var(--red)}
.tbl{background:var(--card);border-radius:12px;padding:4px 6px;overflow-x:auto}
.r{display:grid;grid-template-columns:22px minmax(200px,1.3fr) 100px 80px minmax(110px,.8fr) 130px minmax(250px,1.6fr);
align-items:center;gap:12px;padding:14px 16px;border-top:1px solid #2c343d;min-width:980px}
.r.head{border-top:none;padding:10px 16px;font-size:12px;font-weight:700;letter-spacing:1px;text-transform:uppercase;color:var(--dim)}
.r.new{background:#2a2616;border:2px solid var(--amber);border-radius:10px;margin:6px 0}
.r .dot{margin-top:0}
.job{font-size:16px;font-weight:700}.sub{font-size:13px;color:var(--dim)}
.mono{font-family:ui-monospace,Consolas,monospace;font-size:14px}
.st{font-size:14px;font-weight:600}
.st.green{color:var(--green)}.st.amber{color:var(--amber)}.st.red{color:var(--red)}
.acts{display:flex;gap:8px;flex-wrap:wrap;justify-content:flex-end;align-items:center}
.btn{min-height:40px;padding:0 14px;border-radius:8px;font:600 14px system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
border:1px solid #3a4654;background:#283038;color:var(--txt);cursor:pointer}
.btn:hover{border-color:var(--link)}
.btn.pri{background:var(--teal);border-color:var(--teal);color:#06210f;font-weight:700}
.btn:disabled{opacity:.45;cursor:default}
.steps{display:flex;gap:12px;flex-wrap:wrap}
.step{flex:1 1 220px;background:var(--card);border-radius:10px;padding:14px 16px;font-size:14px;line-height:1.45}
.step b{display:block;font-size:13px;color:var(--teal);margin-bottom:4px}
#top{display:flex;flex-direction:column;gap:10px}
#top:empty{display:none}
.tip{margin:0;font-size:13px;color:var(--dim)}
.tip code{color:var(--txt)}
.chk{display:flex;align-items:center;gap:10px}
dialog{background:var(--card);color:var(--txt);border:1px solid #3a4654;border-radius:14px;padding:24px 26px;max-width:600px;width:calc(100% - 32px)}
dialog::backdrop{background:rgba(8,10,13,.65)}
dialog h2{margin:0 0 10px;font-size:22px}
dialog .note{font-size:14px;color:var(--dim);background:#171c22;border-radius:8px;padding:10px 12px;margin-top:12px}
dialog .row{display:flex;justify-content:flex-end;gap:10px;margin-top:18px}
#dlgbody{font-size:15px;line-height:1.6}
</style></head><body>
__BAR__
<main>
<div><a class="back" href="/status">&lsaquo; Status</a>
<h1>Radio setup</h1>
<p class="lead">Each radio carries a SkyHarbor serial number so the right program always uses it. Every dongle that's plugged in is listed here.</p></div>
<div id="top"></div>
<div class="tbl" id="tbl"></div>
<div class="steps">
<div class="step"><b>STEP 1</b>Plug the new dongle in, on the antenna for its job. Several at once is fine.</div>
<div class="step"><b>STEP 2</b>Choose its job. SkyHarbor pauses that program and writes the serial number.</div>
<div class="step"><b>STEP 3</b>Unplug it for 5 seconds and plug it back in. Its card turns green.</div>
</div>
<p class="tip">Not sure which stick is which? Unplug one and its row disappears or turns red within a few seconds. SkyHarbor only writes to a dongle that isn't doing a job, and asks before it does.</p>
<p class="tip" id="help" hidden>Radio setup needs the one-time setup on the Pi. In a terminal run
<code>sudo python3 /opt/sdr-status/sdr_status.py --setup</code> then <code>sudo systemctl restart sdr-status</code>.</p>
</main>
<dialog id="dlg" aria-labelledby="dlgt"><h2 id="dlgt"></h2><div id="dlgbody"></div>
<div class="row"><button type="button" class="btn" id="dlgno">Cancel</button><button type="button" class="btn pri" id="dlgyes"></button></div></dialog>
__BAR_JS__
<script>
const WRITING = 'Writing to the dongle. Don\'t unplug anything yet...';
let D = null, msg = '', rebooting = false, wentDown = false, onYes = null, asked = 0;
function esc(s){return String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
const CK = '<svg width="18" height="18" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7.5" fill="none" stroke="#2fb35a" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const nice = l => ({'RECEIVING':'Receiving','PLUGGED IN - no signal':'Plugged in, quiet'}[l] || (l.startsWith('PLUGGED IN - service') ? 'Program not running' : l.charAt(0) + l.slice(1).toLowerCase()));
function render(){
 const d = D; if(!d) return;
 document.getElementById('help').hidden = d.can_label;
 const job = id => d.jobs.find(j => j.id === id);
 let top = '';
 const r = d.result;
 if (r && r.ok) {
  const done = !d.waiting;
  top += `<div class="box green"><div style="font-size:19px;font-weight:700">${esc(r.message)}</div>
   ${done ? `<div class="chk">${CK}<span>Replugged: the new serial is in use</span></div>` : ''}</div>`;
 } else if (r) {
  top += `<div class="box red"><span class="dot red"></span><span><b>${r.changed ? 'Not every dongle could be changed.' : 'Nothing was changed.'}</b> ${esc(r.message)}</span></div>`;
 }
 if (d.waiting) top += `<div class="box amber"><span class="dot amber"></span><div><b>${d.waiting === 1 ? '1 dongle has' : d.waiting + ' dongles have'} a new serial waiting.</b> Choose the rest of your jobs first if you like; one replug covers them all. Then unplug ${d.waiting === 1 ? 'it' : 'them'} for 5 seconds and plug back in. On a powered hub, unplug the hub from the Pi and from its own power.
   <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-top:8px"><span class="sub">Can't reach it? A reboot can work for dongles plugged straight into the Pi, but not for ones on a powered hub, which stay powered.</span><button type="button" class="btn" data-reboot="1"${d.can_label?'':' disabled'}>Reboot the Pi instead</button></div></div></div>`;
 if (msg) top += `<div class="box amber"><span class="dot amber"></span><span>${esc(msg)}</span></div>`;
 d.dupes.forEach(x => { top += `<div class="box red"><span class="dot red"></span><div><b>${x.count} dongles share serial ${esc(x.serial)}.</b> New ones often come that way. Give each its own number so they can be told apart.${d.spare.some(n => n.sure && n.serial === x.serial) ? ' Or choose a job for the idle one below.' : ''}
   <div style="margin-top:8px"><button type="button" class="btn pri" data-number="1"${d.busy || !d.can_label ? ' disabled' : ''}>Give each its own number</button></div></div></div>`; });
 const fresh = d.new;
 if (fresh.length > 1) top += `<div class="box amber"><span class="dot amber"></span><span><b>${fresh.length} dongles without a job.</b> Choose a job for each below.</span></div>`;
 else fresh.forEach(n => {
  const s = d.suggest && job(d.suggest);
  top += `<div class="box amber"><span class="dot amber"></span><span><b>New dongle found on USB port ${esc(n.usb_port)}.</b>${s ? ` ${esc(s.title)} has no radio plugged in, so this is probably its replacement.` : ' Choose its job below.'}</span></div>`;
 });
 document.getElementById('top').innerHTML = top;
 const busy = d.busy || !d.can_label;
 const jobBtns = (n, why) => `<div class="acts"><span class="sub">Make it:</span>${d.jobs.map(j => {
   const no = why || (j.usb_port || j.waiting_port ? j.title + ' already has a radio plugged in' : '');
   return `<button type="button" class="btn${!n.of && d.suggest === j.id ? ' pri' : ''}" data-port="${esc(n.usb_port)}" data-job="${esc(j.id)}"${busy || no ? ' disabled' : ''}${no ? ` title="${esc(no)}"` : ''}>${esc(j.short)}</button>`; }).join('')}</div>`;
 const rowNew = n => `<div class="r new"><span class="dot amber"></span><div><div class="job">New dongle</div><div class="sub">${n.pending ? 'Numbered, replug to finish' : 'No job yet'}</div></div>
  <span class="mono">${esc(n.serial || '(none)')}</span><span class="mono">${esc(n.usb_port)}</span><span class="sub">${esc(n.product)}</span>
  <span class="st amber">Not in use</span>${jobBtns(n)}</div>`;
 const rowSpare = n => `<div class="r new"><span class="dot amber"></span><div><div class="job">${n.sure ? 'Idle dongle' : 'Same serial'}</div><div class="sub">Shares ${esc(n.serial)} with ${esc(n.of)}</div></div>
  <span class="mono">${esc(n.serial)}</span><span class="mono">${esc(n.usb_port)}</span><span class="sub">${esc(n.product)}</span>
  <span class="st amber">${n.sure ? 'Idle' : 'Can\'t tell which is in use'}</span>${jobBtns(n, n.sure ? '' : 'None of the dongles with this serial is in use, so SkyHarbor can\'t tell which one has the job')}</div>`;
 const rowJob = j => {
  const waiting = !!j.waiting_port;
  const st = j.usb_port ? j.state : waiting ? 'amber' : 'red';
  const txt = j.usb_port ? nice(j.label) : waiting ? 'Replug to start' : 'Not plugged in';
  return `<div class="r"><span class="dot ${st}"></span><div><div class="job">${esc(j.title)}</div><div class="sub">${esc(j.service)}</div></div>
   <span class="mono">${esc(j.serial)}</span><span class="mono">${esc(j.usb_port || j.waiting_port || '–')}</span><span class="sub">${esc(j.product || '–')}</span>
   <span class="st ${st}">${esc(txt)}</span><span></span></div>`;
 };
 document.getElementById('tbl').innerHTML = `<div class="r head"><span></span><span>Job</span><span>Serial</span><span>USB port</span><span>Dongle</span><span>State</span><span></span></div>`
  + fresh.map(rowNew).join('') + d.spare.map(rowSpare).join('') + d.jobs.filter(j => j.configured || j.usb_port || j.waiting_port).map(rowJob).join('');
}
function ask(title, body, yes, fn){
 document.getElementById('dlgt').textContent = title;
 document.getElementById('dlgbody').innerHTML = body;
 document.getElementById('dlgyes').textContent = yes;
 onYes = fn; document.getElementById('dlg').showModal();
}
document.getElementById('dlgno').onclick = () => document.getElementById('dlg').close();
document.getElementById('dlgyes').onclick = async () => { document.getElementById('dlg').close(); if (onYes) await onYes(); };
async function post(body){
 try{ const r = await fetch('/radio', {method:'POST', headers:{'Content-Type':'application/json','X-SkyHarbor':'restart'}, body:JSON.stringify(body)});
  const j = await r.json(); return [r.ok, j.message]; }catch(e){ return [false, 'Could not reach the Pi']; }
}
document.addEventListener('click', e => {
 const b = e.target.closest('button[data-job]');
 if (b) {
  const j = D.jobs.find(x => x.id === b.dataset.job), n = [...D.new, ...D.spare].find(x => x.usb_port === b.dataset.port);
  ask(`Make this dongle the ${j.title.replace(' · ', ' ')} radio?`,
   `<div class="sub" style="font-size:15px">Dongle on USB port <b style="color:var(--txt)">${esc(n.usb_port)}</b>, serial now <span class="mono" style="color:var(--txt)">${esc(n.serial || '(none)')}</span></div>
    <div style="margin-top:10px">SkyHarbor will:<br>1. Pause <b>${esc(j.service)}</b> for a moment<br>2. Write serial <span class="mono">${esc(j.serial)}</span> to this dongle<br>3. Start ${esc(j.service)}, now and whenever the Pi boots, ready for when you replug it</div>
    <div class="note">Only this dongle changes. Your other radios keep running, and so do your feeds.</div>`,
   'Label it ' + j.short,
   async () => { asked = Date.now() / 1000; msg = WRITING; render(); const [ok, m] = await post({action:'label', job:j.id, port:n.usb_port}); msg = ok ? WRITING : m; tick(); });
  return;
 }
 if (e.target.closest('button[data-number]')) {
  ask('Give each dongle its own number?',
   `SkyHarbor writes a number (<span class="mono">SKY00001</span>, <span class="mono">SKY00002</span> and so on) to each dongle that shares a serial. A radio that's already doing its job keeps its serial and keeps running.
    <div class="note">It takes a few seconds per dongle. Don't unplug anything until it says it's done.</div>`,
   'Number them',
   async () => { asked = Date.now() / 1000; msg = WRITING; render(); const [ok, m] = await post({action:'number'}); msg = ok ? WRITING : m; tick(); });
  return;
 }
 if (e.target.closest('button[data-reboot]')) {
  ask('Reboot the Pi?', 'SkyHarbor and all your feeds stop while it restarts, and are back in about two minutes. The new label takes effect after the reboot.',
   'Reboot now', async () => { const [ok, m] = await post({action:'reboot'}); msg = m; if (ok) rebooting = true; render(); });
 }
});
async function tick(){
 try{ const r = await fetch('/radios.json', {cache:'no-store'}); D = await r.json();
  if (rebooting && wentDown) { location.reload(); return; }
  if (rebooting) msg = 'Rebooting... this page reloads when SkyHarbor is back.';
  else if (msg === WRITING && ((D.result && D.result.time >= asked - 2) || !D.busy)) msg = '';
  render(); }
 catch(e){ if (rebooting) { wentDown = true; msg = 'Rebooting... this page reloads when SkyHarbor is back.'; render(); } }
}
tick(); setInterval(tick, 2000);
</script></body></html>"""


GPS_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__SITE__ GPS</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<style>
:root{--bg:#14181d;--card:#1f252c;--txt:#e8ecf0;--dim:#93a0ad;--line:#2c343d;--link:#7cc4ff;--green:#69be28;--display:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font:15px/1.45 var(--display)}
__BAR_CSS__
main{padding:16px 20px 28px;display:grid;gap:14px;max-width:1500px;margin:0 auto}
.box{background:var(--card);border-radius:12px;padding:14px 16px}
h2{margin:0 0 10px;font-size:16px}
.dim{color:var(--dim)}
#msg{border:1px solid #e0a020;background:#2a2616}
.sky{display:grid;grid-template-columns:minmax(0,1fr) 300px;gap:14px}
.view{background:#060d18;border:1px solid var(--line);border-radius:12px;overflow:hidden;align-self:start}
.pic{position:relative}
.pic canvas{display:block;width:100%;height:clamp(340px,58vh,620px);touch-action:pan-y;cursor:grab}
.pic canvas.drag{cursor:grabbing}
.pic canvas:focus-visible{outline:2px solid var(--green);outline-offset:-3px}
#skyViews{position:absolute;left:12px;top:12px;display:flex;background:#1f252c;border:1px solid #3a4654;border-radius:8px;overflow:hidden}
#skyViews button{border:0;background:none;min-height:40px;padding:0 13px;color:var(--dim);font:inherit;cursor:pointer}
#skyViews button[aria-pressed=true]{background:var(--green);color:#0b1a04;font-weight:600}
.fix{position:absolute;right:14px;top:12px;text-align:right;pointer-events:none;font-size:13px;color:var(--dim)}
.fix b{display:block;font-size:20px;color:var(--txt)}
.zoom{position:absolute;right:12px;bottom:12px;display:grid;gap:4px}
.zoom button{width:40px;height:40px;border-radius:8px;border:1px solid #3a4654;background:#1f252c;color:var(--txt);font-size:18px;cursor:pointer}
.ctl{display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding:10px 12px;border-top:1px solid var(--line);background:var(--card)}
#skySys{display:contents}
.btn{min-height:40px;padding:0 14px;border-radius:8px;border:1px solid #3a4654;background:#283038;color:var(--txt);font:600 14px var(--display);cursor:pointer}
.btn:disabled{opacity:.45;cursor:default}
.btn[aria-pressed=true]{border-color:var(--green);box-shadow:inset 0 0 0 1px var(--green)}
.btn i{display:inline-block;width:11px;height:11px;border-radius:50%;margin-right:7px;vertical-align:-1px}
.when{flex:1 1 220px;display:flex;gap:10px;align-items:center;color:var(--dim);font-size:14px}
.when input{flex:1;min-width:0;height:32px;accent-color:var(--green)}
.when output{min-width:100px}
#skyNote{margin:0;padding:10px 12px;border-top:1px solid var(--line);background:var(--card);color:var(--dim);font-size:13px}
.side{display:grid;grid-template-rows:auto minmax(0,1fr);gap:14px;min-height:0}
#skyWho{display:flex;align-items:center;gap:10px;font-size:20px;font-weight:700;margin-bottom:10px}
#skyWho i{width:14px;height:14px;border-radius:50%}
dl{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:9px 12px;margin:0}
dt{font-size:13px;color:var(--dim)}dd{margin:0;font-weight:600}
.sigs{contain:size;min-height:240px;overflow:auto}
#skyBars{display:grid;gap:1px}
#skyBars button{display:grid;grid-template-columns:40px minmax(0,1fr) 24px;gap:8px;align-items:center;min-height:27px;border:0;background:none;color:inherit;border-radius:4px;padding:0 6px;text-align:left;font:13px var(--display);cursor:pointer}
#skyBars button:hover,#skyBars .on{background:#283038}
#skyBars i{display:block;height:9px;border-radius:2px;border:1px solid}
.two{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
.kv{display:flex;justify-content:space-between;gap:16px;padding:7px 0;border-top:1px solid var(--line)}
.kv:first-child{border-top:0}
.kv span:first-child{color:var(--dim)}.kv span:last-child{text-align:right;font-weight:600;font-variant-numeric:tabular-nums}
.sw{display:flex;gap:12px;align-items:flex-start;cursor:pointer;padding:4px 0 10px}
.sw input{width:20px;height:20px;margin:1px 0 0;accent-color:var(--green)}
#said{color:#f0b040}
.old .sky,.old .two{filter:grayscale(1);opacity:.5}
@media(max-width:1000px){.sky,.two{grid-template-columns:minmax(0,1fr)}.sigs{contain:none}}
@media(max-width:600px){main{padding:12px}.fix{top:60px}#skyBars button{min-height:40px}}
</style></head><body>
__BAR__
<main id="all">
 <div class="box" id="msg" role="status" hidden></div>
 <div class="sky" id="skyBox">
  <section class="view" aria-label="Sky view">
   <div class="pic"><canvas id="skyCv" tabindex="0" role="img" aria-label="Satellites above the station, in 3D. Arrow keys turn the view, plus and minus zoom. The list beside it has every satellite."></canvas>
    <div id="skyViews" role="group" aria-label="View"><button type="button" data-v="dome">Sky dome</button><button type="button" data-v="space">From space</button><button type="button" data-v="flat">Flat</button></div>
    <div class="fix"><b id="skyFix"></b><span id="skyUse"></span></div>
    <div class="zoom"><button type="button" id="skyIn" aria-label="Zoom in">+</button><button type="button" id="skyOut" aria-label="Zoom out">&minus;</button></div></div>
   <div class="ctl"><button class="btn" type="button" id="skyPlay">Replay</button><label class="when"><input type="range" id="skyTm" min="-180" max="0" value="0" step="1" aria-label="Time"><output id="skyTo">Now</output></label></div>
   <div class="ctl"><span id="skySys"></span><button class="btn" type="button" id="skyPaths">Paths</button><button class="btn" type="button" id="skyBlock">Blocked sky</button><button class="btn" type="button" id="skySpin">Turn slowly</button><button class="btn" type="button" id="skyReset">Reset view</button></div>
   <p id="skyNote" hidden></p>
  </section>
  <aside class="side"><div class="box"><div id="skyWho"></div><dl id="skyKv"></dl></div><div class="box sigs"><h2>Signal strength</h2><div id="skyBars"></div></div></aside>
 </div>
 <div class="two">
  <section class="box"><h2>Receiver</h2><div id="rx"></div></section>
  <section class="box"><h2>Time server</h2>
   <label class="sw"><input type="checkbox" id="serve"><span><b>Give the time to my network (NTP)</b><br><span class="dim" id="how"></span></span></label>
   <div id="said" role="status"></div><div id="clock"></div>
   <h2 style="margin-top:16px">Devices that asked in the last day</h2><div id="clients"></div></section>
 </div>
</main>
<script>
// What CommsUnit's sky view (symbols/gps-sky.js, GPL v3) expects to find on the page.
const UNITS = 'mi', MY = {lat:null, lon:null}, QUIET = () => {};
const $ = (s, e = document) => e.querySelector(s), $$ = (s, e = document) => [...e.querySelectorAll(s)];
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const compass = d => ['N','NNE','NE','ENE','E','ESE','SE','SSE','S','SSW','SW','WSW','W','WNW','NW','NNW'][Math.round(d / 22.5) % 16];
const GPSF = {SYS:{G:['GPS', '#69BE28'], R:['GLONASS', '#F0B03C'], E:['Galileo', '#62C6D3'], C:['BeiDou', '#C39BFF'], J:['QZSS', '#FF8FB1'], S:['SBAS', '#A3B5CE']}, mini(){}};
const api = () => shGet('/gps-sky.json');
</script>
<script src="lib/gps-sky.js?v=__VERSION__"></script>
<script>
const VIEW = (() => { try { return SKY; } catch (e) { return null; } })();      // null until the Pi has downloaded it
const grid = (la, lo) => { la += 90; lo += 180; const A = i => String.fromCharCode(65 + i); return A(Math.floor(lo / 20)) + A(Math.floor(la / 10)) + Math.floor(lo % 20 / 2) + Math.floor(la % 10) + A(Math.floor(lo % 2 * 12)).toLowerCase() + A(Math.floor(la % 1 * 24)).toLowerCase(); };
const kv = rows => rows.filter(Boolean).map(([k, v]) => `<div class="kv"><span>${k}</span><span>${v}</span></div>`).join('');
const put = (id, h) => { const e = document.getElementById(id); if (e._h !== h) { e._h = h; e.innerHTML = h; } };
const size = s => { s = Math.abs(s); return s < .001 ? 'under 1 ms' : s < 1 ? Math.round(s * 1000) + ' ms' : s.toFixed(1) + ' s'; };
const ago = s => s < 90 ? s + ' s ago' : s < 5400 ? Math.round(s / 60) + ' min ago' : Math.round(s / 3600) + ' h ago';
const WHY = {lost:'The GPS is unplugged. It starts again by itself when you plug it in.', stopped:"The GPS reader isn't running. Restart it from the Status page.", starting:'Looking for the GPS...'};
let heard = performance.now(), asked = null, busy = false;
function show(d){
 const c = d.clock || {}, src = c.source, fixed = d.lat != null;
 const why = WHY[d.state] || (d.state !== 'ok' ? 'The GPS is plugged in but not working: ' + (d.detail || d.state) + '.' : !d.fix ? 'No fix yet. It can take a few minutes, with a clear view of the sky.' : '');
 const note = [why, VIEW ? '' : 'The sky view is still downloading. This page reloads when the Pi has it.'].filter(Boolean).join(' ');
 $('#msg').hidden = !note; $('#msg').textContent = note;
 put('rx', kv([['Receiver', esc(d.name || 'None found')], ['Type', 'USB, without PPS. Approximate time'], ['Fix', d.fix ? (d.mode === 3 ? '3D' : '2D') + ', ' + d.inUse + ' satellites' : 'None'],
  fixed && ['Position' + (d.fix ? '' : ' (last good)'), d.lat.toFixed(5) + ', ' + d.lon.toFixed(5)], fixed && ['Grid square', grid(d.lat, d.lon)],
  d.alt != null && ['Height above sea level', Math.round(d.alt * 3.28084).toLocaleString('en-US') + ' ft'], d.hdop != null && ['Precision (HDOP)', d.hdop.toFixed(1) + (d.hdop <= 2 ? ', good' : d.hdop <= 5 ? ', fair' : ', poor')],
  d.utc && ['GPS time', new Date(d.utc * 1000).toISOString().slice(11, 19) + ' UTC']]));
 const box = $('#serve'); if (asked === d.serving) { asked = null; $('#said').textContent = ''; }
 if (asked === null) box.checked = d.serving; box.disabled = !d.can_switch || asked !== null;
 $('#how').textContent = d.serving ? 'Set the NTP server on your devices to ' + (d.address || "this Pi's address") + '. Only your local network can use it.' : "Off. Devices on your network can't get the time from this Pi.";
 put('clock', kv([["Pi's clock goes by", !c.running ? "chrony isn't running" : src === 'net' ? 'Internet time' : src === 'gps' ? 'The GPS' : src === 'local' ? 'Its own clock' : 'Not set yet'],
  c.running && c.err != null && ['Right to within', size(c.err)], c.stratum && ['Stratum given to devices', c.stratum],
  ['GPS as backup', d.feeding ? (src === 'gps' ? 'In use now' : 'Ready if the internet goes') : 'Not ready'],
  ["The GPS's delay", d.late != null ? size(d.late) + ', measured and taken out' : 'Not measured yet, taken as 100 ms']]));
 put('clients', d.clients && d.clients.length ? kv(d.clients.map(x => [esc(x.ip), ago(x.last)])) : '<span class="dim">None yet.</span>');
 if (VIEW) { MY.lat = d.lat; MY.lon = d.lon; VIEW.live(d); const p = $('#skyPlay'); p.title = p.title.replace('CommsUnit', 'SkyHarbor'); }
}
async function tick(){
 if (busy || document.hidden) return; busy = true;
 try { show(await shGet('/gps.json')); heard = performance.now(); } catch (e) {} busy = false;
 const lost = (performance.now() - heard) / 1000 > SH_LOST; $('#all').classList.toggle('old', lost);
 if (lost) { $('#msg').hidden = false; $('#msg').textContent = "No contact with the Pi. This is what it said last."; }
}
$('#serve').onchange = async e => {
 const on = e.target.checked; asked = on; e.target.disabled = true; let j = {ok:false, message:'Could not reach the Pi'};
 try { j = await (await fetch('/gps', {method:'POST', headers:{'Content-Type':'application/json', 'X-SkyHarbor':'restart'}, body:JSON.stringify({serve:on})})).json(); } catch (err) {}
 $('#said').textContent = j.message; if (!j.ok) { asked = null; return; }
 setTimeout(() => { if (asked !== null) { asked = null; $('#said').textContent = "That didn't work. Try again."; } }, 20000);
};
$('#skyBox').hidden = !VIEW;
document.addEventListener('visibilitychange', () => { if (!document.hidden) { heard = performance.now(); tick(); } });
if (!VIEW) setInterval(async () => { try { if ((await fetch('lib/gps-sky.js')).ok) location.reload(); } catch (e) {} }, 15000);
tick(); setInterval(tick, 1000);
</script>
__BAR_JS__
</body></html>"""


# What the QR code from --add-phone opens. It gets the topic only in exchange for the code.
PHONE_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>Phone alerts · SkyHarbor</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<style>
*{box-sizing:border-box}
[hidden]{display:none!important}
body{margin:0;background:#14181d;color:#e8ecf0;font:16px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:460px;margin:0 auto;padding:20px 16px 32px;display:flex;flex-direction:column;gap:12px}
.top{font-weight:700;color:#a3afbb}
h1{margin:0;font-size:26px;line-height:1.15}
section{background:#1f252c;border-radius:14px;padding:16px;display:flex;flex-direction:column;gap:10px}
h2{margin:0;font-size:18px;display:flex;align-items:center;gap:10px}
h2 span{flex:none;width:30px;height:30px;border-radius:50%;background:#2c343d;display:flex;align-items:center;justify-content:center}
.dim{font-size:15px;color:#a3afbb}.dim b{color:#e8ecf0}
.btn{display:flex;align-items:center;justify-content:center;width:100%;min-height:48px;border-radius:10px;border:0;background:#2fc4a8;color:#06210f;font:700 16px system-ui,-apple-system,sans-serif;text-decoration:none;cursor:pointer}
.btn:disabled{opacity:.5}
.btn:focus-visible,input:focus-visible,a:focus-visible{outline:3px solid #7cc4ff;outline-offset:2px}
input{width:100%;min-height:48px;border-radius:8px;border:1px solid #3a4654;background:#14181d;color:#e8ecf0;padding:0 12px;text-align:center;font:16px ui-monospace,Consolas,monospace}
#code{font-size:22px;letter-spacing:4px;text-transform:uppercase}
.link{background:none;border:0;padding:8px 0;color:#7cc4ff;font:15px system-ui,-apple-system,sans-serif;text-decoration:underline;cursor:pointer;align-self:flex-start}
.good{color:#4cce78}.bad{color:#ff8a80}
</style></head><body><main>
<div class="top">SkyHarbor</div>
<h1>Get alerts on this phone</h1>
<form id="ask" hidden><section>
<label for="code">Enter the code from the Pi's screen</label>
<input id="code" autocomplete="off" autocapitalize="characters" spellcheck="false" maxlength="8" aria-describedby="askmsg">
<button class="btn">Continue</button>
<div id="askmsg" class="bad" role="status"></div></section></form>
<div id="steps" hidden style="display:flex;flex-direction:column;gap:12px">
<section><h2><span>1</span>Get the ntfy app</h2><div class="dim">It's free, and you don't need an account.</div><a class="btn" id="store" rel="noopener"></a></section>
<section id="android"><h2><span>2</span>Add your alerts</h2><div class="dim">This opens ntfy and adds SkyHarbor for you.</div><a class="btn" id="add">Add SkyHarbor to ntfy</a></section>
<section id="iphone"><h2><span>2</span>Add your alerts</h2><div class="dim">Copy this, then in ntfy tap <b>+</b>, paste it as the topic name, and tap Subscribe.</div>
<input id="topic" readonly aria-label="Topic name"><button type="button" class="btn" id="copy">Copy the topic</button></section>
<div class="dim" id="server" hidden></div>
<section><h2><span>3</span>Try it</h2><div class="dim">You should get a message within a few seconds.</div><button type="button" class="btn" id="test">Send test alert</button><div id="testmsg" role="status"></div></section>
<button type="button" class="link" id="other"></button>
<div class="dim">Keep the topic private. Anyone who has it can read your alerts.</div>
</div></main>
<script>
const $ = id => document.getElementById(id), sleep = ms => new Promise(ok => setTimeout(ok, ms));
let code = new URLSearchParams(location.search).get('code') || '', info = null, android = !/iPhone|iPad|iPod|Macintosh/.test(navigator.userAgent);
history.replaceState(null, '', '/phone');              // keep the code out of the address bar and its history
async function post(action){
 try{ const r = await fetch('/phone', {method:'POST', headers:{'Content-Type':'application/json','X-SkyHarbor':'restart'}, body:JSON.stringify({code, action})}); return await r.json(); }
 catch(e){ return {ok:false, message:"Can't reach the Pi. Is this phone on your home Wi-Fi?"}; }
}
function show(){
 $('store').textContent = android ? 'Open Google Play' : 'Open the App Store';
 $('store').href = android ? 'https://play.google.com/store/apps/details?id=io.heckel.ntfy' : 'https://apps.apple.com/us/app/ntfy/id1625396347';
 $('android').hidden = !android; $('iphone').hidden = android;
 $('other').textContent = android ? 'Using an iPhone, or that button does nothing?' : 'Using an Android phone?';
 const u = new URL(info.server), own = u.host !== 'ntfy.sh';
 $('add').href = 'ntfy://' + u.host + '/' + encodeURIComponent(info.topic) + '?display=' + encodeURIComponent(info.name || 'SkyHarbor') + (u.protocol === 'http:' ? '&secure=false' : '');
 $('topic').value = info.topic;
 $('server').hidden = !own && !info.sign_in;
 $('server').textContent = (own ? 'Your alerts use their own ntfy server. In ntfy, choose to use another server and enter ' + info.server + '. ' : '') + (info.sign_in ? 'It may ask you to sign in.' : '');
}
async function open(){
 const r = await post('open');
 $('ask').hidden = r.ok; $('steps').hidden = !r.ok; $('steps').style.display = r.ok ? 'flex' : 'none';
 if(r.ok){ info = r; show(); } else { $('askmsg').textContent = r.message; $('code').focus(); }
}
$('ask').onsubmit = e => { e.preventDefault(); code = $('code').value.trim(); if(!code){ $('askmsg').textContent = 'Enter the code first.'; return; } open(); };
$('other').onclick = () => { android = !android; show(); };
$('copy').onclick = async () => {
 let ok = false;
 try{ await navigator.clipboard.writeText(info.topic); ok = true; }        // needs https, which a Pi at home doesn't have
 catch(e){ $('topic').focus(); $('topic').setSelectionRange(0, 99); try{ ok = document.execCommand('copy'); }catch(e2){} }
 $('copy').textContent = ok ? 'Copied' : 'Press and hold the topic to copy it';
};
$('test').onclick = async () => {
 const b = $('test'), m = $('testmsg'); b.disabled = true; m.className = ''; m.textContent = 'Sending...';
 let r = await post('test'), bad = r.ok ? '' : r.message;
 if(r.ok){
  for(let i = 0; i < 45; i++){ await sleep(1000); r = await post('result'); if(!r.ok || !r.busy) break; }
  bad = !r.ok ? r.message : r.busy ? 'No answer from the Pi yet.' : r.last && r.last.ok ? '' : "It wasn't sent: " + (r.last ? r.last.why : 'no reason given') + '.';
 }
 m.className = bad ? 'bad' : 'good';
 m.textContent = bad || "Sent. If it doesn't arrive, check step 2 and that ntfy is allowed to show notifications.";
 b.disabled = false; b.textContent = 'Send it again';
};
if(code) open(); else { $('ask').hidden = false; $('steps').style.display = 'none'; }
</script></body></html>"""


# Other programs' pages (SkyAware, Flightradar24, AIS-catcher) shown inside SkyHarbor,
# under the same header bar. Their own files are never changed.
FRAME_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__ · __SITE__</title>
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


# Which names the pages answer to. A web site can point its own name at the Pi's address
# ("DNS rebinding") and then use the pages through a visitor's browser. The browser still
# sends that site's name, so only names that belong to a home network are accepted.
HOSTS_FILE = "/etc/skyharbor/hosts"          # more names, one per line (for example behind a proxy)
LOCAL_NAMES = (".local", ".lan", ".home", ".internal", ".home.arpa", ".localdomain", ".localhost", ".ts.net")


def host_allowed(header):
    """True if a request's Host header is an address, a local name or one listed in HOSTS_FILE."""
    if not header:                           # browsers always send one
        return True
    host = header.strip().lower()
    if host.startswith("["):
        host = host[1:].split("]")[0]
    else:
        host = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    host = host.rstrip(".")
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if "." not in host or host.endswith(LOCAL_NAMES):
        return True
    # The Pi's own name in the domain the router hands out, such as raspberrypi.fritz.box
    for line in read("/etc/resolv.conf").splitlines():
        word = line.lower().split()
        if word[:1] in (["search"], ["domain"]) and \
                host in ["%s.%s" % (socket.gethostname().lower(), d.strip(".")) for d in word[1:] if d.strip(".")]:
            return True
    return host in [x.split("#")[0].strip().lower() for x in read(HOSTS_FILE).splitlines()]


GZIP_MIN = 1000               # smaller replies aren't worth compressing


@functools.lru_cache(maxsize=16)
def gzip_kept(body):
    """Scripts and styles stay the same, so each is only compressed once."""
    return gzip.compress(body, 9, mtime=0)


def accepts_gzip(header):
    """True if an Accept-Encoding header allows gzip ("gzip;q=0" says no)."""
    for part in (header or "").lower().split(","):
        name, _, q = part.partition(";")
        if name.strip() in ("gzip", "x-gzip"):
            return not re.fullmatch(r"\s*q\s*=\s*0(\.0*)?\s*", q)
    return False


class Handler(BaseHTTPRequestHandler):
    def reply(self, body, ctype, cache="no-store", code=200):
        """Send a whole reply, compressed if the browser or app says it can read that."""
        packed = False
        if ctype != "image/png" and len(body) >= GZIP_MIN:
            if accepts_gzip(self.headers.get("Accept-Encoding")):
                # Live data changes every time, so compress it lightly: quick, and nearly as small.
                body, packed = gzip_kept(body) if cache != "no-store" else gzip.compress(body, 4, mtime=0), True
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        if ctype != "image/png":
            self.send_header("Vary", "Accept-Encoding")
        if packed:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except ConnectionError:         # the browser gave up waiting; nothing is wrong here
            self.close_connection = True

    def refused(self):
        if host_allowed(self.headers.get("Host")):
            return False
        self.send_error(403, "Unknown name for this Pi",
                        "Open SkyHarbor by the Pi's IP address instead. To allow this name, add it on a line "
                        "of its own to %s on the Pi." % HOSTS_FILE)
        return True

    def do_GET(self):
        if self.refused():
            return
        if self.path.startswith("/status.json"):
            body = json.dumps(status()).encode()
            ctype = "application/json"
        elif self.path.startswith("/map.json"):
            body = json.dumps(map_data()).encode()
            ctype = "application/json"
        elif self.path.startswith("/home.json"):
            body = json.dumps(home_data()).encode()
            ctype = "application/json"
        elif self.path.split("?")[0] == "/radios.json":
            body = json.dumps(radios_data()).encode()
            ctype = "application/json"
        elif self.path.split("?")[0] in ("/radios", "/radios/"):
            body = page(RADIOS_PAGE, "status").encode()
            ctype = "text/html; charset=utf-8"
        elif self.path.split("?")[0] in ("/gps", "/gps/") and gps_installed():
            body = page(GPS_PAGE, "gps").encode()
            ctype = "text/html; charset=utf-8"
        elif self.path.split("?")[0] in ("/gps.json", "/gps-sky.json") and gps_installed():
            body = json.dumps(gps_info() if self.path.startswith("/gps.json") else gps_sky()).encode()
            ctype = "application/json"
        elif self.path.split("?")[0] == "/ports.json":
            body = json.dumps(ports_data()).encode()
            ctype = "application/json"
        elif self.path.split("?")[0] == "/alerts.json":
            body = json.dumps(alerts_data()).encode()
            ctype = "application/json"
        elif self.path.split("?")[0] in ("/phone", "/phone/"):
            body = PHONE_PAGE.encode()
            ctype = "text/html; charset=utf-8"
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
            self.reply(body, "image/svg+xml", "max-age=86400")
            return
        elif self.path.startswith("/tiles/"):
            self.send_tile()
            return
        elif self.path.split("?")[0] in ("/lib/leaflet.js", "/lib/leaflet.css") \
                or os.path.basename(self.path.split("?")[0]) in SYMBOLS:   # CommsUnit's code asks for /sym0.png
            name = os.path.basename(self.path.split("?")[0])
            body, ctype = (_symbols.get(name), SYMBOLS[name][1]) if name in SYMBOLS else get_lib(name)
            if body is None:
                self.send_error(503, "Map software not cached yet and the Pi can't reach the internet")
                return
            self.reply(body, ctype, "max-age=86400")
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
        self.reply(body, ctype)

    def do_POST(self):
        if self.refused():
            return
        route = self.path.split("?")[0]
        if route not in ("/restart", "/update", "/radio", "/drones", "/ports", "/alerts", "/phone", "/gps"):
            self.send_error(404)
            return
        # Only SkyHarbor's own page can ask: other sites can't send this header without the
        # Pi's permission (which it never gives), and their Origin wouldn't match.
        origin = self.headers.get("Origin")
        if self.headers.get("X-SkyHarbor") != "restart" or (
                origin and origin.split("://", 1)[-1] != self.headers.get("Host", "")):
            code, msg = 403, "Not allowed"
        elif route == "/phone":
            try:
                req = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1000)) or b"{}")
            except ValueError:
                req = {}
            code, reply = phone_request(req if isinstance(req, dict) else {})
            self.reply(json.dumps(dict(reply, ok=code == 200)).encode(), "application/json", code=code)
            return
        else:
            try:
                n = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(min(n, 1000)) or b"{}")
                if not isinstance(req, dict):
                    raise ValueError
            except ValueError:
                req = {}
            if route == "/alerts":
                code, msg = save_site(req.get("name")) if req.get("action") == "name" else request_test()
            elif route == "/restart":
                code, msg = request_restart(req.get("service"))
            elif route == "/ports":
                if isinstance(req.get("power"), str):
                    code, msg = request_power(req["power"])
                elif isinstance(req.get("hub"), str):
                    code, msg = save_hub(req["hub"], req.get("key"), req.get("value"))
                elif isinstance(req.get("socket"), str) and isinstance(req.get("on"), bool):
                    code, msg = request_socket(req["socket"], req["on"], str(req.get("id") or ""))
                elif isinstance(req.get("port"), int) and isinstance(req.get("on"), bool):
                    code, msg = request_port(req["port"], req["on"], str(req.get("id") or ""))
                else:
                    code, msg = 400, "Unknown request"
            elif route == "/gps":
                code, msg = request_time(req["serve"]) if isinstance(req.get("serve"), bool) else (400, "Unknown request")
            elif route == "/drones":
                if req.get("action") == "flash":
                    code, msg = request_drone_flash(str(req.get("port")))
                    msg = "Setting up the receiver. Don't unplug it..." if code == 200 else msg
                elif req.get("action") == "pilots":
                    try:
                        settings = load_settings()
                        settings["drone_pilots"] = req.get("on") is True
                        save_settings(settings)
                        code, msg = 200, "Pilot positions are " + ("shown" if settings["drone_pilots"] else "hidden")
                    except OSError:
                        code, msg = 503, "Couldn't save the setting"
                else:
                    code, msg = 400, "Unknown request"
            elif route == "/radio":
                if req.get("action") == "label":
                    code, msg = request_label(str(req.get("job")), str(req.get("port")))
                elif req.get("action") == "number":
                    code, msg = request_number()
                elif req.get("action") == "reboot":
                    code, msg = request_reboot()
                else:
                    code, msg = 400, "Unknown request"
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
        self.reply(body, "application/json", code=code)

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
        self.reply(data, "image/png", "max-age=604800")

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    if "--rtl-map" in sys.argv:
        rtl_map_child()
        sys.exit(0)
    if "--number-radios" in sys.argv:
        need_root("--number-radios")
        held = radio_lock(wait=True)
        print(number_radios()["message"])
        sys.exit(0)
    if "--assign-radios" in sys.argv:
        need_root("--assign-radios")
        held = radio_lock(wait=True)
        try:
            sys.exit(assign_radios(sys.argv[sys.argv.index("--assign-radios") + 1:]))
        except (EOFError, KeyboardInterrupt):
            sys.exit("\nStopped.")
    if "--set-radios" in sys.argv:
        need_root("--set-radios")
        print("radios:", ", ".join(d["service"] for d in set_radios(sys.argv[sys.argv.index("--set-radios") + 1:])))
        sys.exit(0)
    if "--set-adsbx-location" in sys.argv:       # 0: already right, 3: changed, anything else: failed
        need_root("--set-adsbx-location")
        try:
            sys.exit(3 if set_adsbx_location(*sys.argv[sys.argv.index("--set-adsbx-location") + 1:][:3]) else 0)
        except (OSError, ValueError, TypeError) as e:
            sys.exit("ADS-B Exchange location not set: %s" % e)
    if "--setup" in sys.argv:
        setup()
        sys.exit(0)
    if "--setup-aprs" in sys.argv:
        setup_aprs()
        sys.exit(0)
    if "--add-phone" in sys.argv:
        try:
            add_phone()
        except KeyboardInterrupt:
            print()
        sys.exit(0)
    if "--setup-drones" in sys.argv:
        setup_drones()
        sys.exit(0)
    if "--setup-gps" in sys.argv:
        setup_gps((sys.argv[sys.argv.index("--setup-gps") + 1:] or [""])[0])
        sys.exit(0)
    if "--remove-gps" in sys.argv:
        remove_gps()
        sys.exit(0)
    if "--restart-helper" in sys.argv:
        restart_helper()
        sys.exit(0)
    if "--apply-ports" in sys.argv:
        need_root("--apply-ports")
        held = radio_lock(wait=True)
        apply_ports_off()
        sys.exit(0)
    if "--usb-power-on" in sys.argv:            # the timer that power_off() sets
        need_root("--usb-power-on")
        held = radio_lock(wait=True)
        if load_power():
            write_radio_result(power_on("by itself, after %d minutes" % (POWER_LIMIT // 60)), POWER_RESULT)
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
    threading.Thread(target=range_loop, daemon=True).start()
    threading.Thread(target=symbols_loop, daemon=True).start()
    drones_start()
    for d in DONGLES:
        threading.Thread(target=aprs_listen if d["service"] == APRS_SERVICE else listen, args=(d,), daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
