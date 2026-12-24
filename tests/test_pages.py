"""Tests of the pages in a real browser. Run: python3 -m unittest discover tests

They need Chrome and Playwright (pip install playwright) and are skipped without them, except on
GitHub, where SKYHARBOR_NEED_BROWSER is set. The radios and the map software are pretend.
"""
import os
import sys
import threading
import unittest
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
                          ("watchdog_info", lambda: {"installed": False})):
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


if __name__ == "__main__":
    unittest.main()
