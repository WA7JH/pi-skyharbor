"""Tests of the pages in a real browser. Run: python3 -m unittest discover tests

They need Chrome and Playwright (pip install playwright) and are skipped without them, except on
GitHub, where SKYHARBOR_NEED_BROWSER is set. The radios are pretend, and so is the map software,
except in the mouse wheel test, which downloads the real one.
"""
import base64
import hashlib
import io
import os
import sys
import tarfile
import threading
import unittest
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sdr_status as s  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None
NEEDED = bool(os.environ.get("SKYHARBOR_NEED_BROWSER"))

# Stands in for Leaflet: every property, call and "new" gives itself back, except an icon.
LEAFLET = """window.L = new Proxy(function(){}, {get:(t, k) => k === 'divIcon' ? o => ({options:o}) : k === Symbol.toPrimitive ? () => '' : k === Symbol.iterator ? undefined : L,
 apply:() => L, construct:() => L, set:() => true});"""
# The real one, the same version as in sdr_status.LIBS, and the checksum npm publishes for it.
LEAFLET_NPM = "https://registry.npmjs.org/leaflet/-/leaflet-1.9.4.tgz"
LEAFLET_SHA512 = "nxS1ynzJOmOlHp+iL3FyWqK89GtNL8U8rvlMOsQdTTssxZwCXh8N2NB3GDQOL+YR3XnWyZAxwQixURb+FA74PA=="


def real_leaflet():
    with urllib.request.urlopen(LEAFLET_NPM, timeout=30) as r:
        data = r.read()
    if base64.b64encode(hashlib.sha512(data).digest()).decode() != LEAFLET_SHA512:
        raise ValueError("Leaflet's download doesn't match its checksum")
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        return t.extractfile("package/dist/leaflet.js").read().decode()


CARD = {"name": "ADS-B", "band": "1090 MHz", "serial": "00001090", "state": "green", "label": "RECEIVING", "service": "dump1090-fa",
        "service_state": "active", "usb_port": "1-1.1", "per_min": 200, "per_10s": 30, "last_age": 0, "port_off": False,
        "data_age": 1, "not_updating": False, "aircraft": 5, "with_pos": 4}
STATUS = {"host": "testpi", "time": "12:00:00", "version": s.VERSION, "dongles": [CARD], "others": [], "shared": [], "drones": None,
          "can_restart": False, "restartable": {}, "update": None}
PLANE = {"hex": "a1b2c3", "flight": "TEST1", "lat": 47.6, "lon": -122.6, "alt": 5000, "gs": 200, "track": 90, "squawk": "7700",
         "emergency": "general", "seen": 3.2, "src": "1090", "t": "", "desc": "", "cat": "", "vr": 0}
MAP = {"time": "12:00:00", "host": "testpi", "station": None, "aircraft": [PLANE], "ships": [], "aprs": [], "aprs_on": False,
       "drones": [], "drones_on": False, "cache": None, "ts": 0,
       "sources": [{"src": "1090", "ok": True, "age": 1}, {"src": "AIS", "ok": True, "age": 1, "heard": 600}]}


@unittest.skipUnless(sync_playwright or NEEDED, "needs Playwright and Chrome")
class Pages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.play = sync_playwright().start()
        cls.addClassCleanup(cls.play.stop)
        try:
            cls.browser = cls.play.chromium.launch(channel="chrome", args=["--no-sandbox"])
        except Exception:
            if NEEDED:
                raise
            raise unittest.SkipTest("needs Chrome")
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.answering = threading.Event()          # cleared: the Pi takes requests but never replies
        self.answering.set()

        def when_answering(data):
            def reply():
                self.answering.wait(60)
                return data
            return reply
        for name, new in (("status", when_answering(STATUS)), ("map_data", when_answering(MAP)), ("get_station", lambda: None),
                          ("home_data", lambda: {"pages": [], "feeds": [], "networks": []}), ("ports_data", lambda: {"show": False}),
                          ("watchdog_info", lambda: {"installed": False}),
                          ("alerts_data", lambda: {"on": False, "running": False, "last": None, "radios": [], "can_test": False, "busy": False})):
            p = mock.patch.object(s, name, new)
            p.start()
            self.addCleanup(p.stop)
        self.server = s.ThreadingHTTPServer(("127.0.0.1", 0), s.Handler)
        self.server.daemon_threads = True
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.answering.set)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.page = self.browser.new_page()
        self.addCleanup(self.page.close)
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.route("**/lib/leaflet.js", lambda r: r.fulfill(body=LEAFLET, content_type="application/javascript"))

    def open(self, path):
        self.page.goto("http://127.0.0.1:%d%s" % (self.server.server_port, path))
        self.page.wait_for_function("document.querySelector('#chips .chip')")
        self.addCleanup(lambda: self.assertEqual(self.errors, []))

    def wait_lost(self, selector):
        self.page.wait_for_function("document.querySelector(%r)" % selector, timeout=20000)

    def color(self, selector):
        return self.page.evaluate("s => getComputedStyle(document.querySelector(s)).borderTopColor", selector)

    def test_space_warning(self):
        self.open("/status")
        self.page.wait_for_selector("#cards .card")
        self.assertEqual(self.page.inner_text("#space"), "")
        with mock.patch.object(s, "status", lambda: dict(STATUS, space=["The log space is nearly full <b>"])):
            self.open("/status")
            self.page.wait_for_selector("#space div")
            self.assertEqual(self.page.inner_text("#space"), "The log space is nearly full <b>")

    def test_gps_page(self):
        sat = lambda n, el, az, db, use: {"s": "G", "n": n, "el": el, "az": az, "db": db, "use": use}
        info = {"at": 1, "state": "ok", "detail": "", "name": "u-blox 7", "fix": True, "mode": 3, "inUse": 1, "lat": 47.568, "lon": -122.632, "alt": 52.0,
                "hdop": 1.4, "spd": 0, "crs": 0, "utc": 1798605600, "sats": [sat(18, 71, 292, 31, True), sat(10, 8, 240, 0, False)], "feeding": True, "late": None,
                "clock": {"running": True, "source": "gps", "stratum": 1, "err": 0.11}, "clients": [{"ip": "192.168.1.20", "asked": 3, "last": 40}],
                "serving": True, "can_switch": True, "address": "192.168.1.5"}
        asked = []

        def switch(on):
            asked.append(on)
            info["serving"] = on
            return 200, "Turning it off..."
        with open(os.path.join(os.path.dirname(os.path.abspath(s.__file__)), "symbols", "gps-sky.js"), "rb") as f:
            files = {"gps-sky.js": f.read()}
        with mock.patch.object(s, "gps_installed", lambda: True), mock.patch.object(s, "gps_info", lambda: info), mock.patch.object(s, "request_time", switch), \
                mock.patch.object(s, "gps_sky", lambda: {"now": 1, "mins": 0, "known": 0, "shots": [], "blocked": []}):
            self.open("/gps")                                    # before the sky view has been downloaded
            self.page.wait_for_function("document.querySelector('#rx .kv')")
            self.assertFalse(self.page.is_visible("#skyCv"))
            with mock.patch.dict(s._symbols, files):
                self.open("/gps")
                self.page.wait_for_function("SKY.drawn > 2 && document.querySelectorAll('#skyBars [data-sat]').length === 2")
                self.assertEqual(self.page.inner_text("#skyFix"), "3D fix")
                self.assertIn("CN87qn", self.page.inner_text("#rx"))
                self.assertIn("192.168.1.20", self.page.inner_text("#clients"))
                self.page.click("#serve")
                self.page.wait_for_function("document.querySelector('#how').textContent.startsWith('Off')")
                self.assertEqual(asked, [False])
                self.assertFalse(self.page.is_checked("#serve"))

    def test_status_page_when_the_pi_stops_answering(self):
        self.open("/status")
        green = self.color(".card"), self.color(".chip")
        self.page.wait_for_timeout(1500)
        self.assertFalse(self.page.is_visible("#err"))
        self.answering.clear()
        self.wait_lost("body.lost .card")
        self.wait_lost(".chips.lost .chip")
        self.assertIn("Lost contact", self.page.inner_text("#err"))
        self.assertNotEqual(self.color(".card"), green[0])
        self.assertNotEqual(self.color(".chip"), green[1])
        self.assertIn("no contact", self.page.inner_text("#meta"))
        self.answering.set()                         # and back again, by itself
        self.page.wait_for_function("!document.querySelector('.lost')", timeout=20000)
        self.assertEqual((self.color(".card"), self.color(".chip")), green)
        self.assertFalse(self.page.is_visible("#err"))

    def test_map_when_the_pi_stops_answering(self):
        self.open("/")
        self.page.wait_for_function("document.querySelector('#emerg b')")
        self.assertNotIn("ago", self.page.inner_text("#emerg"))
        self.assertIn("AIS 10 min", self.page.inner_text("#ages"))      # the last message, not the last answer
        self.answering.clear()
        self.wait_lost("#mapBox.old")
        self.wait_lost(".chips.lost .chip")
        self.page.wait_for_timeout(1200)
        self.assertRegex(self.page.inner_text("#emerg"), r"No contact now\. Heard 1\d s ago")
        self.assertIn("Lost contact", self.page.inner_text("#err"))
        self.answering.set()
        self.page.wait_for_function("!document.querySelector('.old, .chips.lost')", timeout=20000)
        self.assertNotIn("ago", self.page.inner_text("#emerg"))

    def test_mouse_wheel_zooms_one_level_per_notch(self):
        self.assertIn("/1.9.4/", s.LIBS["leaflet.js"][0])
        try:
            leaflet = real_leaflet()
        except OSError:
            if NEEDED:
                raise
            self.skipTest("couldn't download Leaflet")
        self.page.route("**/lib/leaflet.js", lambda r: r.fulfill(body=leaflet, content_type="application/javascript"))
        self.page.route("**/tiles/**", lambda r: r.abort())
        self.open("/")
        for name, turns, gap, levels in (("one notch", [100], 0, 1), ("a big notch", [300], 0, 1), ("a bigger one", [500], 0, 1),
                                         ("a smooth notch", [10] * 12, 16, 1), ("three notches", [120] * 3, 600, 3)):
            for way in (1, -1):
                with self.subTest(name, way=way):
                    self.page.evaluate("map.setZoom(10, {animate:false})")
                    self.page.evaluate("""async ([turns, gap]) => { for (const d of turns) {
                        mapBox.dispatchEvent(new WheelEvent('wheel', {deltaY:-d, clientX:500, clientY:400, bubbles:true, cancelable:true}));
                        await new Promise(r => setTimeout(r, gap)); } }""", [[d * way for d in turns], gap])
                    self.page.wait_for_timeout(900)
                    self.assertEqual(self.page.evaluate("map.getZoom()"), 10 + levels * way)

    def test_aprs_symbols_on_the_map(self):
        """CommsUnit's drawing code and the page share one scope: neither may replace the other's functions."""
        folder = os.path.join(os.path.dirname(os.path.abspath(s.__file__)), "symbols")
        files = {}
        for n in s.SYMBOLS:
            with open(os.path.join(folder, n), "rb") as f:
                files[n] = f.read()
        js = real_leaflet()
        self.page.route("**/lib/leaflet.js", lambda r: r.fulfill(body=js, content_type="application/javascript"))
        self.page.route("**/tiles/**", lambda r: r.abort())
        station = lambda i, call, symbol: {"call": call, "src": call, "symbol": symbol, "lat": 47.6 + i / 50, "lon": -122.6, "speed": None,
                                           "course": None, "alt_ft": None, "comment": "", "status": "", "via": None, "age": 5}
        aprs = [station(i, *x) for i, x in enumerate([("SHELTER", "/z"), ("HOSPITAL", "/h"), ("DIGI", "S#"), ("OVERLAY", "Fz"), ("OTHER", "/~")])]
        drone = {"id": "D1", "idt": "", "ua": "", "desc": "", "op": "", "status": "airborne", "lat": 47.5, "lon": -122.6, "alt": 100, "hgt": None,
                 "spd": 5, "trk": 0, "age": 1, "pilot": None}
        data = dict(MAP, aprs=aprs, aprs_on=True, drones=[drone], drones_on=True)
        with mock.patch.object(s, "map_data", lambda: data), mock.patch.dict(s._symbols, files):
            for when, night in (("2026-12-25T20:00:00Z", False), ("2026-12-26T08:00:00Z", True)):
                self.page.clock.set_fixed_time(when)
                self.open("/")
                self.page.wait_for_function("Object.keys(markers).length === 7")       # drones are drawn last, so nothing stopped it
                html = lambda call: self.page.evaluate("c => markers['p' + c].getElement().innerHTML", call)
                self.assertIn("#2F6FE0", html("SHELTER"))
                self.assertIn(">H</text>", html("HOSPITAL"))
                self.assertEqual("apnight" in html("HOSPITAL"), night)
                self.assertIn(">S</text>", html("DIGI"))
                self.assertIn(">F</text>", html("OVERLAY"))
                self.assertIn("sym0.png", html("OTHER"))                              # no icon of its own: the standard symbol

    def test_ships_on_the_map(self):
        """Each kind of ship is drawn by CommsUnit's code, and a wing in ground craft (AIS types 20 to 29) has its own shape."""
        folder = os.path.join(os.path.dirname(os.path.abspath(s.__file__)), "symbols")
        files = {}
        for n in s.SYMBOLS:
            with open(os.path.join(folder, n), "rb") as f:
                files[n] = f.read()
        js = real_leaflet()
        self.page.route("**/lib/leaflet.js", lambda r: r.fulfill(body=js, content_type="application/javascript"))
        self.page.route("**/tiles/**", lambda r: r.abort())
        kinds = [20, 29, 30, 35, 36, 50, 51, 52, 55, 58, 60, 70, 80, 0, None]
        ships = [{"mmsi": i + 1, "name": "", "kind": "Ship", "type": t, "nav": 0, "len": 30, "sog": 40 if t == 20 else 8, "cog": 90, "heading": 90,
                  "lat": 47.3 + i / 25, "lon": -122.6, "dest": "", "age": 5} for i, t in enumerate(kinds)]
        with mock.patch.object(s, "map_data", lambda: dict(MAP, aircraft=[], ships=ships)), mock.patch.dict(s._symbols, files):
            self.open("/")
            self.page.wait_for_function("n => Object.keys(markers).length === n", arg=len(kinds))
            html = {t: self.page.evaluate("i => markers['s' + i].getElement().innerHTML", i + 1) for i, t in enumerate(kinds)}
            for t in kinds:
                self.assertIn("shico", html[t], t)
                self.assertEqual('class="wake"' in html[t], t in (20, 29), t)
            if os.environ.get("SHOT"):
                self.page.screenshot(path=os.environ["SHOT"])
            old = self.page.evaluate("() => { const e = markers.s9.getElement().firstElementChild; render(last); return e === markers.s9.getElement().firstElementChild; }")
            self.assertTrue(old)                    # drawn again with nothing new: left alone, so its lights don't start over

    def test_coast_guard_cutters_on_the_map(self):
        """CG HEALY sends AIS type 90 ("other"), and was drawn as an ordinary vessel."""
        folder = os.path.join(os.path.dirname(os.path.abspath(s.__file__)), "symbols")
        files = {}
        for n in s.SYMBOLS:
            with open(os.path.join(folder, n), "rb") as f:
                files[n] = f.read()
        js = real_leaflet()
        self.page.route("**/lib/leaflet.js", lambda r: r.fulfill(body=js, content_type="application/javascript"))
        self.page.route("**/tiles/**", lambda r: r.abort())
        red, white, black = "#C8202A", "#F2F4F6", "#23282D"                 # hulls: icebreaker, cutter, buoy tender
        kinds = [("CG HEALY", 90, red), ("CG TESTER", 90, white), ("CGC WILLOW", 70, black), ("CG TESTER", 70, None), ("HEALY", 90, None)]
        ships = [{"mmsi": i + 1, "name": name, "kind": "Ship", "type": t, "nav": 0, "len": 128, "sog": 8, "cog": 90, "heading": 90,
                  "lat": 47.5 + i / 25, "lon": -122.6, "dest": "", "age": 5} for i, (name, t, _) in enumerate(kinds)]
        with mock.patch.object(s, "map_data", lambda: dict(MAP, aircraft=[], ships=ships)), mock.patch.dict(s._symbols, files):
            self.open("/")
            self.page.wait_for_function("n => Object.keys(markers).length === n", arg=len(kinds))
            for i, (name, t, hull) in enumerate(kinds):
                with self.subTest(name=name, type=t):
                    html = self.page.evaluate("i => markers['s' + i].getElement().innerHTML", i + 1)
                    self.assertIn("shico", html)
                    self.assertEqual("shico cg" in html, hull is not None)
                    if hull:
                        self.assertIn('fill="%s"' % hull, html.split("</path>")[0])

    def test_ships_fade_when_not_heard(self):
        folder = os.path.join(os.path.dirname(os.path.abspath(s.__file__)), "symbols")
        files = {}
        for n in s.SYMBOLS:
            with open(os.path.join(folder, n), "rb") as f:
                files[n] = f.read()
        js = real_leaflet()
        self.page.route("**/lib/leaflet.js", lambda r: r.fulfill(body=js, content_type="application/javascript"))
        self.page.route("**/tiles/**", lambda r: r.abort())
        ship = lambda mmsi, age, kind="Cargo", sog=12.0: {
            "mmsi": mmsi, "lat": 47.6, "lon": -122.6, "heading": 90, "cog": 90, "sog": sog, "status": "", "age": age, "name": "", "callsign": "",
            "dest": "", "kind": kind, "type": 70, "nav": 0, "len": 100, "aid": None}
        for symbols in (files, {}):                    # CommsUnit's drawings, and the plain ones used without them
            with self.subTest(symbols=bool(symbols)), mock.patch.dict(s._symbols, symbols, clear=True):
                if not symbols:
                    self.page.route("**/mapdraw.js*", lambda r: r.abort())
                data = dict(MAP, ships=[ship(1, 600), ship(2, 601), ship(3, None), ship(4, 1740, "Aid to navigation"), ship(5, 1740, "Base station")])
                with mock.patch.object(s, "map_data", lambda: data):
                    self.open("/")
                    self.page.wait_for_function("Object.keys(markers).length === 6")
                    self.assertEqual(self.page.evaluate("typeof SYM !== 'undefined' && !!SYM"), bool(symbols))
                    self.assertEqual(self.page.evaluate("[1, 2, 3, 4, 5].map(i => markers['s' + i].options.opacity)"), [1, .45, 1, 1, 1])
                    shown = lambda i: float(self.page.evaluate("i => getComputedStyle(markers['s' + i].getElement()).opacity", i))
                    self.assertEqual([shown(1), shown(2)], [1, .45])
                    draw = "([j, ships]) => render(Object.assign({}, j, {ships}))"
                    self.page.evaluate(draw, [data, [ship(2, 700, sog=0)]])       # a new icon stays faded
                    self.assertEqual(shown(2), .45)
                    self.page.evaluate(draw, [data, [ship(2, 3)]])                # heard again
                    self.assertEqual(shown(2), 1)

    def test_radio_setup_lists_an_idle_stick(self):
        def job(id, short, port):
            return {"id": id, "title": short, "short": short, "serial": id, "service": "svc-" + id, "configured": bool(port),
                    "usb_port": port, "waiting_port": None, "product": "SDR", "state": "green", "label": "RECEIVING"}
        spare = {"serial": "00001090", "pending": False, "usb_port": "1-1.2", "product": "SDR", "of": "Aircraft 1090", "sure": True}
        data = {"jobs": [job("1090", "Aircraft 1090", "1-1.1"), job("978", "UAT 978", None)], "new": [], "spare": [spare],
                "dupes": [{"serial": "00001090", "count": 2}], "waiting": 0, "suggest": None, "can_label": True, "busy": False, "result": None}
        asked = []
        with mock.patch.object(s, "radios_data", lambda: data), \
                mock.patch.object(s, "request_label", lambda *a: asked.append(a) or (200, "ok")):
            self.open("/radios")
            self.page.wait_for_selector("text=Idle dongle")
            self.assertIn("Shares 00001090 with Aircraft 1090", self.page.inner_text("#tbl"))
            self.assertTrue(self.page.is_disabled("[data-port='1-1.2'][data-job='1090']"))
            self.page.click("[data-port='1-1.2'][data-job='978']")
            self.assertIn("1-1.2", self.page.inner_text("#dlgbody"))
            if os.environ.get("SHOT"):
                self.page.set_viewport_size({"width": 1340, "height": 640})
                self.page.click("#dlgno")
                self.page.screenshot(path=os.environ["SHOT"])
                self.page.click("[data-port='1-1.2'][data-job='978']")
            self.page.click("#dlgyes")
            self.page.wait_for_timeout(500)
            self.assertEqual(asked, [("978", "1-1.2")])
            spare["sure"] = False                       # neither is in use: listed, but no job to choose
            self.page.wait_for_selector("text=Can't tell which is in use")
            self.assertTrue(self.page.is_disabled("[data-port='1-1.2'][data-job='978']"))

    def usb(self, port=2, lan="right", switch=True):
        """What /ports.json says for a Pi with a 7-port hub on one port. The fake Pi does what the page asks."""
        def sock(n, pic="Empty", kind="empty", text="No device detected", serial="", **more):
            return dict({"n": n, "name": pic, "pic": pic, "kind": kind, "text": text, "serial": serial, "id": "abcd1234" if serial else "",
                         "on": True, "warn": pic + " will stop." if serial else "", "locked": ""}, **more)
        ports = [sock(n, where="", blue=n < 3) for n in (1, 2, 3, 4)]
        ports[port - 1].update(name="USB hub", pic="Hub", kind="other", text="ADS-B, UAT, AIS", id="aaaaaaaa", warn="Everything on this hub will disconnect.")
        used = {1: ("ADS-B", "ok", "Receiving", "00001090"), 3: ("UAT", "bad", "No signal", "00000978"), 5: ("AIS", "ok", "Receiving", "00000162")}
        at = ["1.1", "1.2", "1.3", "1.4", "2", "3", "4"]
        sockets = [sock(n, *used.get(n, ()), usb_port="1-1.%d.%s" % (port, at[n - 1]), used=n in used, can=switch) for n in range(1, 8)]
        return {"show": True, "ports": ports, "model": "Raspberry Pi 4 Model B", "lan": lan, "switch": switch, "can": switch, "busy": False,
                "result": None, "hint": "", "hubs": [{"port": port, "id": "045b:0209", "usb": 3, "flip": False, "own": True, "gone": False, "sockets": sockets}],
                "power": {"on": True, "auto": False, "left": None, "can": True, "why": "", "busy": False, "result": None} if switch else None}

    def open_usb(self, data, width=1280):
        self.data, self.asked = data, []

        def socket(name, on, shown):
            self.asked.append((name, on, shown))
            next(x for x in self.data["hubs"][0]["sockets"] if x["usb_port"] == name)["on"] = on
            return 200, "ok"

        def power(action):
            self.asked.append(action)
            self.data["power"].update(on=action == "on", left=600, result={"action": action, "ok": True, "time": len(self.asked), "message": "",
                                                                           "back": ["ADS-B", "UAT", "AIS"], "missing": []})
            for x in self.data["hubs"][0]["sockets"]:
                x["text"] = "No power" if action != "on" else {"ok": "Receiving", "bad": "No signal"}.get(x["kind"], "")
            return 200, "ok"

        def hub(hub, key, value):
            self.asked.append((hub, key, value))
            self.data["hubs"][0][key] = value
            return 200, "Saved"
        for name, new in (("ports_data", lambda: self.data), ("request_socket", socket), ("request_power", power), ("save_hub", hub)):
            p = mock.patch.object(s, name, new)
            p.start()
            self.addCleanup(p.stop)
        self.page.set_viewport_size({"width": width, "height": 900})
        self.open("/status")
        self.page.wait_for_selector("#ports .sock")

    def shot(self, name):
        if os.environ.get("SHOTS"):
            self.page.locator("#portsec").screenshot(path=os.path.join(os.environ["SHOTS"], name + ".png"))

    def click(self, what):
        self.page.click("#ports [data-do=%s]:not(:disabled)" % what)

    def test_hub_sockets_on_the_status_page(self):
        self.open_usb(self.usb())
        page = self.page
        page.wait_for_selector("text=USB 3 hub on port 2")
        self.shot("hub")
        self.assertEqual(page.locator("#ports .sock").count(), 11)
        sizes = page.evaluate("[...new Set([...document.querySelectorAll('#ports .sock')].map(x => x.offsetWidth + 'x' + x.offsetHeight))]")
        self.assertEqual(sizes, ["100x116"])
        self.assertEqual(page.evaluate("[...document.querySelectorAll('#ports .sock *')].filter(x => x.scrollWidth > x.clientWidth + 1 && x.clientWidth).map(x => x.textContent)"), [])
        key = "#ports [data-key='s1-1.2.1.1']"
        self.assertEqual(page.inner_text(key), "Data On")
        green = page.evaluate("s => getComputedStyle(document.querySelector(s)).backgroundColor", key)
        page.click(key)
        page.wait_for_selector("text=Turn off data for hub on port 2, socket 1?")
        self.assertEqual(self.asked, [])                       # it asks first
        self.shot("ask")
        self.click("yes")
        page.wait_for_function("s => document.querySelector(s)?.textContent === 'Data Off'", arg=key)
        self.assertEqual(self.asked, [("1-1.2.1.1", False, "abcd1234")])
        self.assertNotEqual(page.evaluate("s => getComputedStyle(document.querySelector(s)).backgroundColor", key), green)
        self.shot("dataoff")
        page.wait_for_selector(key + ":not(:disabled)")
        page.click(key)                                        # on again, without asking
        page.wait_for_function("s => document.querySelector(s)?.textContent === 'Data On'", arg=key)

    def test_usb_power_with_the_hubs_own_supply(self):
        self.open_usb(self.usb())
        self.click("askpower")
        self.page.wait_for_selector("text=You'll need to reach the hub's power switch.")
        self.assertIn("ADS-B, UAT and AIS stop", self.page.inner_text("#ports"))
        self.shot("askpower")
        self.click("poweroff")
        self.page.wait_for_selector("text=Switch the hub's own power off.")
        self.page.wait_for_selector("#ports [data-key='panel-poweron']:not(:disabled)")
        self.assertIn("in 10 minutes", self.page.inner_text("#ports"))
        self.assertEqual(self.page.locator("#ports .data:not(:disabled)").count(), 0)
        self.shot("poweroff")
        self.page.click("#ports [data-key='panel-poweron']")
        self.page.wait_for_selector("text=All 3 radios are back.")
        self.assertEqual(self.asked, ["off", "on"])
        self.shot("back")
        self.click("closepower")
        self.page.wait_for_selector("text=All 3 radios are back.", state="detached")

    def test_usb_power_without_it(self):
        self.open_usb(self.usb())
        self.page.uncheck("#ports input[data-hub]")
        self.page.wait_for_timeout(500)
        self.click("askpower")
        self.page.wait_for_selector("text=The Pi does it all by itself.")
        self.click("poweroff")
        self.page.wait_for_timeout(500)
        self.assertEqual(self.asked, [("045b:0209", "own", False), "cycle"])

    def test_flip_and_missing_radio(self):
        data = self.usb()
        data["power"]["result"] = {"action": "on", "ok": False, "time": 5, "message": "", "back": ["ADS-B", "AIS"], "missing": ["UAT"]}
        self.open_usb(data)
        self.assertIn("UAT didn't come back.", self.page.inner_text("#ports"))
        self.click("flip")
        self.page.wait_for_function("document.querySelector('#ports .hubcase .num').textContent === '7'")
        self.assertEqual(self.asked, [("045b:0209", "flip", True)])

    def test_usb_2_hub(self):
        data = self.usb()
        tab = "getComputedStyle(document.querySelector('#ports .hubcase .tab')).backgroundColor"
        self.open_usb(data)
        blue = self.page.evaluate(tab)
        data["hubs"][0]["usb"] = 2
        self.page.wait_for_selector("text=USB 2 hub on port 2", timeout=15000)
        self.assertNotEqual(self.page.evaluate(tab), blue)
        self.shot("usb2")

    def patch(self, **new):
        for name, value in new.items():
            p = mock.patch.object(s, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_alerts_section(self):
        a = {"on": True, "running": True, "last": None, "can_test": True, "busy": False, "radios": [
            {"name": "ADS-B", "quiet": 30, "state": "ok", "text": "OK now", "kind": "radio", "at": None},
            {"name": "AIS", "quiet": 180, "state": "bad", "text": "Hears nothing", "kind": "radio", "at": 1798150000},
            {"name": "UAT", "quiet": 1440, "state": "wait", "text": "The silence alert starts once it hears something", "kind": "radio", "at": None},
            {"name": "Drones", "quiet": 0, "state": "ok", "text": "OK now", "kind": "drones", "at": None}]}

        def test():
            a["last"] = {"time": 1798150000, "title": "Test", "ok": self.accept, "why": "ntfy refused it (error 403)", "test": True}
            return 200, "Sending..."
        self.patch(alerts_data=lambda: a, request_test=test)
        self.open("/status")
        box = self.page.locator("#alerts")
        self.page.wait_for_selector("text=Phone alerts are on")
        text = box.inner_text()
        for words in ("No alerts sent yet", "silent for 30 minutes", "silent for 3 hours", "silent for 24 hours", "Hears nothing, alert sent", "Drops off USB \u00b7 stops sending"):
            self.assertIn(words, text)
        for self.accept, words in ((True, "ntfy accepted it, so check your phone."), (False, "It wasn't sent: ntfy refused it (error 403).")):
            self.page.click("#testalert:not(:disabled)")
            self.page.wait_for_selector("text=" + words)
            if os.environ.get("SHOTS") and self.accept:
                box.screenshot(path=os.path.join(os.environ["SHOTS"], "alerts.png"))
        a.update(on=False, last=None)
        self.page.wait_for_selector("text=Phone alerts are off", timeout=20000)
        self.assertIn("--add-phone", box.inner_text())
        self.assertEqual(self.page.locator("#testalert").count(), 0)

    def test_site_name(self):
        saved = {"site": ""}
        base = {"on": True, "running": True, "last": None, "can_test": True, "busy": False, "radios": []}

        def save(name):
            if name == "no":
                return 503, "Couldn't save the name"
            saved["site"] = s.clean_site(name)
            return 200, "Saved"
        self.patch(alerts_data=lambda: dict(base, site=saved["site"], page_name=s.page_name()), site_name=lambda: saved["site"], save_site=save)
        self.open("/status")
        says, button = self.page.locator("#sitemsg"), self.page.locator("#site button")
        self.page.wait_for_selector('text=Alerts start with "Sky Harbor:"')
        self.assertEqual((self.page.title(), button.is_disabled()), ("SkyHarbor status", True))
        self.page.fill("#sitename", "Home")
        self.assertEqual(says.inner_text(), 'Alerts will start with "Home Sky Harbor:"')
        self.page.evaluate("tickAlerts()")                       # a refresh doesn't undo what's being typed
        self.page.wait_for_timeout(300)
        self.assertEqual(self.page.input_value("#sitename"), "Home")
        self.page.press("#sitename", "Enter")
        self.page.wait_for_selector('text=Alerts start with "Home Sky Harbor:"')
        self.assertEqual((self.page.inner_text("#brand"), self.page.title(), button.is_disabled()), ("Home Sky Harbor", "Home Sky Harbor status", True))
        if os.environ.get("SHOTS"):
            for width in (1100, 390):
                self.page.set_viewport_size({"width": width, "height": 844})
                self.page.locator("#site").scroll_into_view_if_needed()
                self.page.screenshot(path=os.path.join(os.environ["SHOTS"], "site-%d.png" % width))
                self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), width)
        self.page.fill("#sitename", "no")
        self.page.click("#site button")
        self.page.wait_for_selector("text=Couldn't save the name")
        self.assertEqual(self.page.input_value("#sitename"), "no")
        saved["site"] = "<b>__VERSION__"
        self.open("/")
        self.assertEqual((self.page.inner_text("#brand"), self.page.title()), ("<b>__VERSION__ Sky Harbor", "<b>__VERSION__ Sky Harbor map"))

    def phone(self, agent, path):
        page = self.browser.new_page(viewport={"width": 390, "height": 844}, user_agent=agent)
        self.addCleanup(page.close)
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.goto("http://127.0.0.1:%d%s" % (self.server.server_port, path))
        return page

    def test_phone_setup(self):
        asked = []

        def answer(req):
            asked.append((req.get("code"), req.get("action")))
            if req.get("code") != "AB2CD3":
                return 403, {"message": "That code isn't right. Check it on the Pi's screen."}
            return 200, {"open": {"server": "https://ntfy.sh", "topic": "skyharbor-x", "sign_in": False, "name": "Home Sky Harbor"}, "test": {"message": ""},
                         "result": {"busy": False, "last": {"ok": True, "why": ""}}}[req["action"]]
        self.patch(phone_request=answer)
        android = self.phone("Mozilla/5.0 (Linux; Android 15) Chrome/140 Mobile", "/phone?code=AB2CD3")
        android.wait_for_selector("text=Add SkyHarbor to ntfy")
        self.assertEqual(android.get_attribute("#add", "href"), "ntfy://ntfy.sh/skyharbor-x?display=Home%20Sky%20Harbor")
        self.assertIn("play.google.com", android.get_attribute("#store", "href"))
        self.assertNotIn("AB2CD3", android.url)
        android.click("#test")
        android.wait_for_selector("text=Sent. If it doesn't arrive")
        iphone = self.phone("Mozilla/5.0 (iPhone; CPU iPhone OS 19_0 like Mac OS X) Safari", "/phone")
        iphone.fill("#code", "wrong1")
        iphone.click("text=Continue")
        iphone.wait_for_selector("text=That code isn't right.")
        iphone.fill("#code", "AB2CD3")
        iphone.click("text=Continue")
        iphone.wait_for_selector("text=Copy the topic")
        self.assertIn("apps.apple.com", iphone.get_attribute("#store", "href"))
        self.assertEqual((iphone.input_value("#topic"), iphone.is_visible("#add")), ("skyharbor-x", False))
        iphone.click("#copy")
        iphone.wait_for_selector("#copy:has-text('Copied')")
        for name, page in (("android", android), ("iphone", iphone)):
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
            if os.environ.get("SHOTS"):
                page.screenshot(path=os.path.join(os.environ["SHOTS"], name + ".png"))
        self.assertEqual(self.errors, [])

    def test_the_cable_goes_to_every_port(self):
        self.open_usb(self.usb())
        for lan in ("right", "left"):
            for port in (1, 2, 3, 4):
                with self.subTest(lan=lan, port=port):
                    self.data = self.usb(port, lan, lan == "right")
                    self.page.wait_for_selector("text=USB 3 hub on port %d" % port, timeout=15000)
                    self.page.wait_for_function("l => !!document.querySelector('#ports .power') === l", arg=lan == "right", timeout=15000)
                    ends = self.page.evaluate("""() => { const p = document.querySelector('#ports svg path'), a = p.getPointAtLength(0), b = p.getPointAtLength(1e5),
                      o = p.ownerSVGElement.getBoundingClientRect(), h = [...document.querySelectorAll('#ports .pair .sock')].find(x => x.querySelector('.nm').textContent === 'Hub').getBoundingClientRect(),
                      c = document.querySelector('#ports .hubcase').getBoundingClientRect();
                      return [Math.abs(o.x + a.x - h.x - h.width / 2) < 3, Math.min(Math.abs(o.y + a.y - h.y), Math.abs(o.y + a.y - h.bottom)) < 12, Math.abs(o.x + b.x - c.x) < 4, o.y + b.y > c.y && o.y + b.y < c.bottom]; }""")
                    self.assertEqual(ends, [True] * 4)
                    self.shot("cable-%s-%d" % (lan, port))

    def test_usb_ports_on_a_phone_and_without_a_hub(self):
        data = self.usb()
        self.open_usb(data, 390)
        self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), 390)
        self.shot("phone")
        self.page.set_viewport_size({"width": 1280, "height": 900})
        data["hubs"] = []
        data["ports"][1].update(name="Nothing found", pic="Empty", kind="empty", text="No device detected")
        data["hint"] = "No radios found."
        self.page.wait_for_function("document.querySelectorAll('#ports .sock').length === 4", timeout=15000)
        self.assertIn("No radios found.", self.page.inner_text("#ports"))
        self.shot("nohub")


if __name__ == "__main__":
    unittest.main()
