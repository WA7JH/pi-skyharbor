"""Tests of the GPS reader and its part of the status page, with a pretend receiver. Run: python3 -m unittest discover tests"""
import calendar
import hashlib
import json
import os
import pty
import socket
import struct
import sys
import tempfile
import threading
import time
import tty
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import gps  # noqa: E402
import sdr_status as s  # noqa: E402


def sentence(body):
    x = 0
    for c in body.encode():
        x ^= c
    return "$%s*%02X" % (body, x)


def rmc(when=1798605600, status="A", mode="A"):
    t = time.gmtime(when)
    return sentence("GNRMC,%s.00,%s,4734.0800,N,12237.9200,W,0.1,,%s,,,%s" % (time.strftime("%H%M%S", t), status, time.strftime("%d%m%y", t), mode))


SKY = [sentence(x) for x in ("GNGGA,120000.00,4734.0800,N,12237.9200,W,1,03,1.4,52.0,M,-18,M,,",
                             "GNGSA,A,3,18,29,,,,,,,,,,,2.1,1.4,1.6,1", "GNGSA,A,3,66,,,,,,,,,,,,2.1,1.4,1.6,2",
                             "GPGSV,2,1,05,18,71,292,31,29,58,130,31,05,74,300,29,26,35,280,25", "GPGSV,2,2,05,10,08,240,",
                             "GLGSV,1,1,01,66,40,080,33")]


class Sentences(unittest.TestCase):
    def test_position_satellites_and_time(self):
        n = gps.Nmea()
        for i in range(12):
            when = n.line(rmc(1798605600 + i), i)
            self.assertEqual(when, 1798605600 + i if i >= 10 else None)       # not trusted right after a fix
        for x in SKY:
            n.line(x, 12)
        self.assertAlmostEqual(n.lat, 47.568)
        self.assertAlmostEqual(n.lon, -122.632)
        self.assertEqual((n.fix, n.mode, n.in_use, n.alt), (True, 3, 3, 52.0))
        sats = {x["s"] + str(x["n"]): x for x in n.sats(12)}
        self.assertEqual(sorted(k for k, x in sats.items() if x["use"]), ["G18", "G29", "R66"])
        self.assertEqual((sats["G10"]["el"], sats["G10"]["db"]), (8, 0))
        self.assertEqual(n.sats(30), [])                                       # old news

    def test_damaged_or_odd_sentences_change_nothing(self):
        n = gps.Nmea()
        for x in (rmc()[:-2] + "00", "$GPRMC,,,", "", "$*00", sentence("GPRMC"), sentence("GNRMC,,V,,,,,,,,,,N"), sentence("GPGSV,x,y,z,1"),
                  sentence("GNRMC,996199,A,9999.0,N,99999.0,W,0,0,993999,,,A"), sentence("GNGGA,,,,,,1,nan,inf,x,M,,,,"), sentence("GNGSA,,,x,,,,,,,,,,,,,,")):
            self.assertIsNone(n.line(x, 1))
        self.assertFalse(n.fix)
        json.dumps(n.__dict__, default=str, allow_nan=False)

    def test_no_time_from_an_old_date_a_guess_or_no_fix(self):
        for when, status, mode in ((calendar.timegm((2007, 5, 1, 0, 0, 0)), "A", "A"), (1798605600, "V", "N"), (1798605600, "A", "E")):
            n = gps.Nmea()
            self.assertEqual([n.line(rmc(when + i, status, mode), i) for i in range(20)], [None] * 20)


class SkyHistory(unittest.TestCase):
    def test_blocked_sky(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sky.json")
            sky, now = gps.Sky(path), 1798605600
            sats = [{"s": "G", "n": 1, "el": 12, "az": 200, "db": 0, "use": False}, {"s": "G", "n": 2, "el": 50, "az": 20, "db": 40, "use": True},
                    {"s": "S", "n": 46, "el": 25, "az": 100, "db": 0, "use": False}]
            for i in range(240):
                sky.add(sats, 3, 47.568, -122.632, now + 60 * i)
            r = sky.report(now + 60 * 239)
            self.assertEqual((r["blocked"], r["known"], r["mins"]), ([[195, 10]], 2, 240))
            self.assertEqual(len(r["shots"]), 181)                             # 3 hours
            again = gps.Sky(path)
            self.assertEqual((again.mins, again.seen), (240, sky.seen))        # kept over a restart
            again.add(sats, 3, 47.578, -122.632, now)                          # moved about a kilometre
            self.assertEqual(again.mins, 1)


class Time(unittest.TestCase):
    def test_what_chrony_says(self):
        net = gps.read_tracking([["7F000001", "127.0.0.1", "3", "1.5", "-0.000008", "0", "0", "0", "0", "0", "0.02", "0.001", "8.0", "Normal"]])
        self.assertEqual((net["source"], net["stratum"]), ("net", 3))
        self.assertAlmostEqual(net["err"], 0.011)
        own = gps.read_tracking([["47505300", "GPS", "1", "1.5", "-0.08", "0", "0", "0", "0", "0", "0.2", "0.01", "16", "Normal"]])
        self.assertEqual((own["source"], own["stratum"]), ("gps", 1))
        self.assertEqual(gps.read_tracking([["00000000", "", "0", "0", "0", "0", "0", "0", "0", "0", "1", "1", "0", "Not synchronised"]])["source"], "none")
        self.assertEqual(gps.read_tracking(None), {"running": False})
        rows = [["192.168.1.20", "9", "0", "6", "127", "40", "0", "0", "127", "4294967295"], ["127.0.0.1", "3", "0", "0", "0", "1", "5", "0", "0", "1"],
                ["192.168.1.21", "0", "0", "0", "0", "4294967295", "2", "0", "0", "1"]]
        self.assertEqual(gps.read_clients(rows), [{"ip": "192.168.1.20", "asked": 9, "last": 40}])

    def test_the_delay_is_measured_against_internet_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = gps.Reader(os.path.join(tmp, "s"), os.path.join(tmp, "l"), os.path.join(tmp, "sock"), "/dev/null")
            r.late.use("usb-a")
            r.track = {"source": "net", "err": 0.02, "off": 0.05}              # the Pi's clock is 50 ms behind
            for i in range(gps.LATE_SAMPLES):
                r.give_time(1000 + i, 1000 + i + 0.18 - 0.05)
            self.assertAlmostEqual(r.late.late, 0.18)
            again = gps.Lateness(os.path.join(tmp, "l"))
            again.use("usb-a")
            self.assertAlmostEqual(again.late, 0.18)
            again.use("usb-b")                                                 # another receiver: measure again
            self.assertIsNone(again.late)

    def test_only_a_port_that_says_its_a_gps_is_opened_by_itself(self):
        with tempfile.TemporaryDirectory() as tmp:
            for n in ("usb-u-blox_AG_-_www.u-blox.com_u-blox_7_-_GPS_GNSS_Receiver-if00", "usb-Silicon_Labs_CP2102_USB_to_UART_0001-if00-port0",
                      "usb-Espressif_USB_JTAG_serial_debug_unit_AA-if00"):
                open(os.path.join(tmp, n), "w").close()
            found, others = gps.find_ports(tmp + "/*")
            self.assertEqual([len(found), len(others)], [1, 1])
            self.assertIn("CP2102", others[0])
            self.assertEqual(gps.short_name(found[0]), "u-blox AG - www.u-blox.com u-blox 7 - GPS GNSS Receiver")

    def test_reads_a_port_gives_chrony_the_time_and_survives_unplugging(self):
        with tempfile.TemporaryDirectory() as tmp:
            link, sock = os.path.join(tmp, "gps"), socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            self.addCleanup(sock.close)
            sock.bind(os.path.join(tmp, "sock"))
            sock.settimeout(20)

            def plug_in():
                ours, theirs = pty.openpty()
                tty.setraw(theirs)
                os.symlink(os.ttyname(theirs), link)
                self.addCleanup(os.close, ours)
                self.addCleanup(os.close, theirs)
                return ours
            port = [plug_in()]
            stop = threading.Event()
            self.addCleanup(stop.set)

            def send():
                sec = int(time.time())
                while not stop.wait(0.3):                                      # quicker than a real one: 3 a second
                    sec += 1
                    os.write(port[0], ("\r\n".join([rmc(sec)] + SKY) + "\r\n").encode())
            r = gps.Reader(os.path.join(tmp, "s"), os.path.join(tmp, "l"), os.path.join(tmp, "sock"), link)
            with mock.patch.object(gps, "RUN_DIR", tmp), mock.patch.object(gps, "chronyc", return_value=None), mock.patch("builtins.print"):
                reading = threading.Thread(target=r.run, daemon=True)
                reading.start()
                threading.Thread(target=send, daemon=True).start()
                sec, usec, _, pulse, _, _, magic = struct.unpack("@lldiiii", sock.recv(100))
                self.assertEqual((pulse, magic), (0, 0x534F434B))
                self.assertLess(abs(sec + usec / 1e6 - time.time()), 5)

                def state(want):
                    end = time.monotonic() + 15
                    while time.monotonic() < end:
                        try:
                            with open(os.path.join(tmp, "gps.json")) as f:
                                d = json.load(f)
                            if d["state"] == want:
                                return d
                        except (OSError, ValueError):
                            pass
                        time.sleep(0.1)
                    self.fail("never " + want)
                self.assertEqual(len(state("ok")["sats"]), 6)
                os.remove(link)
                self.assertEqual(state("lost")["sats"], [])
                port[0] = plug_in()
                state("ok")
                stop.set()
                r.stop.set()
                reading.join(10)
                self.assertFalse(reading.is_alive())


class StatusPage(unittest.TestCase):
    def test_checksum_matches_the_file(self):
        with open(os.path.join(ROOT, "gps.py"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), s.GPS_FILE_SHA)

    def test_nothing_shows_without_a_gps(self):
        with mock.patch.object(s, "GPS_UNIT", "/nowhere/at-all"):
            self.assertIsNone(s.gps_card())
            self.assertEqual(s.request_time(True)[0], 400)

    def test_card(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(s, "GPS_UNIT", tmp), mock.patch.object(s, "GPS_DIR", tmp):
            self.assertEqual(s.gps_card()["label"], "READER NOT RUNNING")
            d = {"at": 5, "state": "ok", "fix": True, "mode": 3, "inUse": 6, "sats": [{}] * 9, "clock": {"source": "gps"}, "clients": [{}]}

            def said(**more):
                with open(os.path.join(tmp, "gps.json"), "w") as f:
                    json.dump(dict(d, **more), f)
                return s.gps_card()
            c = said()
            self.assertEqual((c["state"], c["in_use"], c["in_view"], c["source"], c["clients"]), ("green", 6, 9, "gps", 1))
            now = time.monotonic()
            with mock.patch.object(s.time, "monotonic", lambda: now + 60):     # the same news for a minute
                self.assertEqual(s.gps_card()["label"], "READER NOT RUNNING")
            self.assertEqual(said(at=6, fix=False)["label"], "NO FIX YET")
            self.assertEqual(said(at=7, state="lost")["state"], "red")

    def test_only_the_local_network_gets_the_time(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(s, "CHRONY_LAN", os.path.join(tmp, "lan.conf")), \
                mock.patch.object(s.subprocess, "run") as run:
            s.serve_time(True)
            with open(s.CHRONY_LAN) as f:
                self.assertEqual([x.split()[1] for x in f if x.startswith("allow")], s.LAN_NETS)
            self.assertNotIn(["chronyc", "allow"], [c.args[0] for c in run.call_args_list])      # that would be everyone
            s.serve_time(False)
            self.assertFalse(os.path.exists(s.CHRONY_LAN))
            self.assertEqual(run.call_args_list[-1].args[0][:2], ["chronyc", "deny"])

    def test_setup_is_undone_if_chrony_will_not_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            at = lambda n: os.path.join(tmp, n)
            with open(at("chrony.conf"), "w") as f:
                f.write("confdir /etc/chrony/conf.d\n")
            for state in ("failed", "active"):
                with mock.patch.multiple(s, need_root=lambda o: None, gps_file=lambda: True, pick_gps=lambda m, g: "auto", _gps_module=lambda: None,
                                         CHRONY_CONF=at("chrony.conf"), CHRONY_GPS=at("g.conf"), CHRONY_LAN=at("lan.conf"), GPS_UNIT=at("unit"),
                                         GPS_CONF=at("gps.conf"), _svc_state=lambda u: state), \
                        mock.patch.object(s.subprocess, "run", return_value=mock.Mock(returncode=0)), mock.patch("builtins.print"):
                    if state == "failed":
                        with self.assertRaises(SystemExit):
                            s.setup_gps()
                        self.assertFalse(os.path.exists(at("g.conf")) or os.path.exists(at("unit")))
                    else:
                        s.setup_gps()
                        self.assertTrue(all(os.path.exists(at(n)) for n in ("g.conf", "unit", "lan.conf")))
                        os.remove(at("lan.conf"))
                        s.setup_gps()                                          # again: a server that was turned off stays off
                        self.assertFalse(os.path.exists(at("lan.conf")))

    def test_alerts(self):
        good, gone, nofix = ({"state": a, "label": b} for a, b in (("green", "FIX"), ("red", "UNPLUGGED"), ("amber", "NO FIX YET")))
        st = {}

        def check(card, times, off=False):
            said = []
            with mock.patch.object(s, "gps_is_off", lambda: off):
                for _ in range(times):
                    s.watch_gps(st, card, lambda ev, title, text, urgent: said.append(text), lambda text: said.append("OK"))
            return said
        self.assertEqual(check(nofix, 99), [])                                 # never had a fix
        self.assertEqual(check(good, 1) + check(gone, 2), [])
        self.assertEqual(check(gone, 9), ["The GPS is gone from USB"])
        self.assertEqual(check(good, 2), ["OK"])
        self.assertEqual(check(gone, 9, off=True), [])
        self.assertEqual(check(nofix, 29), [])
        self.assertEqual(len(check(nofix, 9)), 1)


if __name__ == "__main__":
    unittest.main()
