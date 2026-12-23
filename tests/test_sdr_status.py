"""Tests for the watchdog and the range records. Run: python3 -m unittest discover tests

Nothing here touches real USB hubs, services or the network.
"""
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sdr_status as s  # noqa: E402

PI2 = "Raspberry Pi 2 Model B Rev 1.1"
PI3 = "Raspberry Pi 3 Model B Plus Rev 1.3"
PI4 = "Raspberry Pi 4 Model B Rev 1.4"
A = {"serial": "A", "name": "ADS-B", "band": "1090 MHz", "service": "dump1090-fa", "aircraft_json": "a.json"}
B = {"serial": "B", "name": "AIS", "band": "162 MHz", "service": "ais-catcher", "aircraft_json": None}


class HubReset(unittest.TestCase):
    """usb_power_cycle() without uhubctl."""

    def cycle(self, model, ports=()):
        opened = []

        def fake_open(path, *_):
            opened.append(path)
            return io.StringIO()
        with mock.patch.object(s, "_model", return_value=model), \
                mock.patch.object(s.shutil, "which", return_value=None), \
                mock.patch.object(s.os.path, "exists", return_value=True), \
                mock.patch.object(s.time, "sleep"), \
                mock.patch("builtins.open", fake_open):
            how = s.usb_power_cycle({}, set(ports))
        return how, {p.split("/")[-2] for p in opened}

    def test_hub_with_ethernet_is_left_alone(self):
        for model in (PI2, PI3, "Raspberry Pi 3 Model B Rev 1.2", "Raspberry Pi Model B Rev 2"):
            with self.subTest(model):
                self.assertEqual(self.cycle(model, ["1-1.2", "1-1.1.3"]), (None, set()))

    def test_extra_hub_is_still_reset_on_a_pi_3(self):
        how, hubs = self.cycle(PI3, ["1-1.3.2"])
        self.assertEqual(hubs, {"1-1.3"})
        self.assertIn("1-1.3", how)

    def test_pi_4_still_resets_1_1(self):
        self.assertEqual(self.cycle(PI4, ["1-1.2"])[1], {"1-1"})

    def test_uhubctl_only_switches_the_sockets_on_a_pi_3(self):
        self.assertEqual(s.usb_targets(PI3, {"1-1.2"})[0], [["-l", "1-1", "-p", "2"]])


class Watchdog(unittest.TestCase):
    """watchdog(), one simulated check at a time."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now, self.usb, self.cycles, self.events, self.restarted = 1e9, {"A", "B"}, 0, [], []
        self.how = "USB power off 20 s"
        self.state = os.path.join(self.tmp.name, "state.json")
        self.status = os.path.join(self.tmp.name, "status.json")
        self.storage = False

        def cycle(c, ports):
            self.cycles += self.how is not None
            return self.how
        for name, new in {
                "WATCHDOG_DIR": self.tmp.name, "WATCHDOG_STATE": self.state, "WATCHDOG_STATUS": self.status,
                "DONGLES": [A, B], "radio_lock": lambda wait: True, "wd_conf": lambda: dict(s.WATCHDOG_DEFAULTS),
                "pi_health": lambda: {"throttled": "0x0", "temp_c": 40}, "_model": lambda: PI4,
                "usb_list": lambda: [{"eff": x, "usb_port": "1-1." + x, "pending": False} for x in sorted(self.usb)],
                "usb_storage_in_use": lambda: self.storage, "usb_power_cycle": cycle,
                "wd_log": lambda ev, text, health: self.events.append((ev, text)),
                "wd_alert": lambda *a, **k: None, "_svc_enabled": lambda u: True,
                "_svc_state": lambda u: "active", "_page_cards": dict,
                "_restart": lambda u: self.restarted.append(u) or "ok"}.items():
            p = mock.patch.object(s, name, new)
            p.start()
            self.addCleanup(p.stop)
        for p in (mock.patch.object(s.os, "geteuid", return_value=0), mock.patch.object(s.time, "sleep"),
                  mock.patch.object(s.time, "time", side_effect=lambda: self.now)):
            p.start()
            self.addCleanup(p.stop)

    def run_minutes(self, n):
        for _ in range(n):
            self.now += 60
            s.watchdog()

    def summary(self):
        with open(self.status) as f:
            return json.load(f)

    def gave_up(self):
        return [t for ev, t in self.events if ev == "GAVE UP"]

    def test_one_dead_radio_gets_three_tries(self):
        self.usb = {"B"}
        self.run_minutes(120)
        self.assertEqual(self.cycles, 3)
        self.assertEqual(len(self.gave_up()), 1)
        self.assertTrue(self.summary()["gave_up"])
        self.assertEqual(self.summary()["cycles"], 3)

    def test_second_drop_does_not_restart_the_first_radios_count(self):
        self.usb = {"B"}
        self.run_minutes(60)                       # A is dead and has used its tries
        self.assertEqual(self.cycles, 3)
        self.usb = set()
        self.run_minutes(5)                        # B drops: one try for it
        self.assertEqual(self.cycles, 4)
        self.assertIn(("POWER CYCLE", "try 1 for AIS: USB power off 20 s; back: none"), self.events)
        self.usb = {"B"}
        self.run_minutes(120)                      # B is back; A mustn't get any more
        self.assertEqual(self.cycles, 4)
        self.assertEqual(len(self.gave_up()), 1)

    def test_second_drop_partway_keeps_the_first_count(self):
        self.usb = {"B"}
        self.run_minutes(13)                       # two tries for A
        self.assertEqual(self.cycles, 2)
        self.usb = set()
        self.run_minutes(3)
        self.usb = {"B"}
        self.run_minutes(120)
        self.assertEqual(self.cycles, 3)

    def test_a_radio_that_came_back_starts_again(self):
        self.usb = {"B"}
        self.run_minutes(60)
        self.usb = {"A", "B"}
        self.run_minutes(2)
        self.assertFalse(self.summary()["gave_up"])
        self.usb = {"B"}
        self.run_minutes(60)
        self.assertEqual(self.cycles, 6)

    def test_state_from_2_4_1_keeps_its_count(self):
        with open(self.state, "w") as f:
            json.dump({"missing": {"A": {"since": 1, "checks": 99, "alerted": True}}, "ports": {},
                       "restarts": {}, "cycles": 3, "last_cycle": 0, "gave_up": True}, f)
        self.usb = {"B"}
        self.run_minutes(60)
        self.assertEqual((self.cycles, self.events), (0, []))
        self.assertTrue(self.summary()["gave_up"])

    def test_nothing_reset_is_not_a_try(self):
        self.usb, self.how = {"B"}, None
        self.run_minutes(60)
        self.assertEqual([ev for ev, _ in self.events], ["DROPPED", "NOT RESET"])
        self.assertEqual(self.restarted, [])
        self.assertNotIn("wired network", self.events[-1][1])      # this one is a Pi 4
        self.assertFalse(self.summary()["gave_up"])
        self.how = "USB power off 20 s"            # uhubctl is installed now
        self.run_minutes(60)
        self.assertEqual(self.cycles, 3)

    def test_not_reset_says_why_on_a_pi_3(self):
        self.usb, self.how = {"B"}, None
        with mock.patch.object(s, "_model", lambda: PI3):
            self.run_minutes(5)
        self.assertIn("wired network", self.events[-1][1])
        self.assertTrue(self.summary()["shared_ethernet"])

    def test_usb_drive_never_cycles(self):
        self.usb, self.storage = {"B"}, True
        self.run_minutes(60)
        self.assertEqual((self.cycles, len(self.gave_up())), (0, 1))


class Range(unittest.TestCase):
    """range_sample(): two different reports have to agree."""
    HERE = {"lat": 47.0, "lon": -122.0}

    def setUp(self):
        self.t = 1e9
        self.ac = []
        self.ships = []
        for p in (mock.patch.object(s, "_range", {}),
                  mock.patch.object(s, "_load_json", lambda path: {"now": self.t, "aircraft": self.ac}),
                  mock.patch.object(s, "map_ships", lambda: self.ships)):
            p.start()
            self.addCleanup(p.stop)

    def sample(self, d, after=10):
        self.t += after
        s.range_sample(d, self.HERE, self.t)
        return s._range[d["serial"]]["now"]

    def plane(self, lat, seen_pos, lon=-122.0):
        self.ac = [{"hex": "abc123", "lat": lat, "lon": lon, "seen_pos": seen_pos}]

    def ship(self, lat, age=1):
        self.ships = [{"mmsi": 366000001, "lat": lat, "lon": -122.0, "name": "TEST", "age": age, "kind": "Cargo"}]

    def test_same_report_never_confirms_itself(self):
        for age in (0.1, 10.2, 20.0, 29.9):        # one bad report getting older; times are rounded
            self.plane(51.0, age)
            self.assertIsNone(self.sample(A))
        self.assertIsNone(s._range["A"]["today"])

    def test_two_reports_that_agree_count(self):
        self.plane(48.0, 0.5)
        self.assertIsNone(self.sample(A))
        self.plane(48.02, 0.5)
        self.assertAlmostEqual(self.sample(A)["nm"], 61.2, delta=0.2)
        self.plane(48.02, 10.5)                    # no newer report yet: still where it was
        self.assertIsNotNone(self.sample(A))

    def test_same_place_heard_again_is_a_different_report(self):
        self.plane(48.0, 0.5)
        self.sample(A)
        self.plane(48.0, 0.5)
        self.assertIsNotNone(self.sample(A))

    def test_a_bad_report_between_good_ones_is_ignored(self):
        for lat in (48.0, 48.01):
            self.plane(lat, 0.5)
            self.sample(A)
        self.plane(52.0, 0.5)
        self.assertIsNone(self.sample(A))
        self.plane(52.0, 10.5)
        self.assertIsNone(self.sample(A))
        self.assertLess(s._range["A"]["today"]["nm"], 62)

    def test_same_distance_in_another_direction_does_not_agree(self):
        self.plane(48.0, 0.5)
        self.sample(A)
        self.plane(46.0, 0.5)
        self.assertIsNone(self.sample(A))

    def test_ship_message_without_a_position_does_not_confirm(self):
        self.ship(49.0, age=1)
        self.sample(B)
        self.ship(49.0, age=0)                     # a name message: newer age, same bad position
        self.assertIsNone(self.sample(B))
        self.ship(49.0001, age=0)
        self.assertIsNotNone(self.sample(B))

    def test_moored_ship_reporting_every_three_minutes_counts(self):
        self.ship(48.0)
        self.sample(B)
        self.ships = []
        self.sample(B, 100)
        self.ship(48.00001)
        self.assertIsNotNone(self.sample(B, 80))

    def test_old_reports_are_forgotten(self):
        self.plane(48.0, 0.5)
        self.sample(A)
        self.ac = []
        self.sample(A, 61)
        self.assertEqual(s._range["A"]["prev"], {})


class AircraftList(unittest.TestCase):
    def test_squawk(self):
        """The map highlights 7500, 7600 and 7700 by the code as text."""
        ac = {"aircraft": [{"hex": "a1b2c3", "lat": 47.6, "lon": -122.6, "squawk": "7700"}, {"hex": "a1b2c4", "lat": 47.6, "lon": -122.6}]}
        with mock.patch.object(s, "DONGLES", [{"serial": "1", "aircraft_json": "x"}]), mock.patch.object(s, "_load_json", return_value=ac):
            self.assertEqual([a["squawk"] for a in s.map_aircraft()], ["7700", None])

    def test_emergency(self):
        """Passed on as the decoder gives it, from both receivers. The page decides which values count."""
        files = {"1090": {"aircraft": [{"hex": "a1b2c3", "lat": 47.6, "lon": -122.6, "squawk": "1200", "emergency": "lifeguard"},
                                       {"hex": "a1b2c4", "lat": 47.6, "lon": -122.6, "emergency": "none"}]},
                 "978": {"aircraft": [{"hex": "a1b2c3", "lat": 47.6, "lon": -122.6, "emergency": "minfuel"}, {"hex": "a1b2c5", "lat": 47.6, "lon": -122.6}]}}
        dongles = [{"serial": "1", "band": "1090 MHz", "aircraft_json": "1090"}, {"serial": "2", "band": "978 MHz", "service": "dump978-fa", "aircraft_json": "978"}]
        with mock.patch.object(s, "DONGLES", dongles), mock.patch.object(s, "_load_json", side_effect=files.get):
            self.assertEqual([(a["src"], a["squawk"], a["emergency"]) for a in s.map_aircraft()],
                             [("1090", "1200", "lifeguard"), ("1090", None, "none"), ("UAT", None, "minfuel"), ("UAT", None, None)])


class Symbols(unittest.TestCase):
    ROOT = os.path.dirname(os.path.abspath(s.__file__))

    def test_checksums_match_the_files(self):
        for n, (sha, _) in s.SYMBOLS.items():
            with open(os.path.join(self.ROOT, "symbols", n), "rb") as f:
                self.assertEqual(hashlib.sha256(f.read()).hexdigest(), sha, n)

    def test_only_the_expected_file_is_used(self):
        with mock.patch.object(s, "CACHE_DIR", tempfile.mkdtemp()), mock.patch.object(s, "update_src", return_value="x/"):
            with mock.patch.object(s, "_fetch", return_value=b"something else"), self.assertRaises(ValueError):
                s.load_symbol("aircraft.js")
            with open(os.path.join(self.ROOT, "symbols", "aircraft.js"), "rb") as f:
                good = f.read()
            with mock.patch.object(s, "_fetch", side_effect=[b"an old copy", good]), mock.patch.dict(s._cache, writable=True):
                self.assertEqual(s.load_symbol("aircraft.js"), good)
            with mock.patch.object(s, "_fetch", side_effect=OSError):       # offline: from the Pi's own copy
                self.assertEqual(s.load_symbol("aircraft.js"), good)


class AircraftType(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        os.mkdir(os.path.join(d, "aircraft_types"))
        for name, data in (("A", {"children": ["A1"]}), ("A1", {"B2C3": {"t": "PC12"}, "children": ["A10"]}), ("A10", {"001": {"desc": "H1T"}}),
                           ("aircraft_types/icao_aircraft_types", {"PC12": {"desc": "L1T"}})):
            with open(os.path.join(d, name + ".json"), "w") as f:
                json.dump(data, f)
        for p in (mock.patch.object(s, "TYPE_DB", d), mock.patch.dict(s._types, files={}, hex={}, desc=None)):
            p.start()
            self.addCleanup(p.stop)

    def test_lookup(self):
        self.assertEqual(s.aircraft_type("a1b2c3"), ("PC12", "L1T"))
        self.assertEqual(s.aircraft_type("A10001"), ("", "H1T"))
        for h in ("A1FFFF", "C00001", "~A1B2C3", "../../x", ""):
            self.assertEqual(s.aircraft_type(h), ("", ""), h)


class Buoys(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(s.aids, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def report(self, atype, second=60, off=0, virt=0, mmsi=993672001):
        bits = "010101" + "00" + format(mmsi, "030b") + format(atype, "05b") + "0" * 210 + format(second, "06b") + str(off) + "0" * 9 + str(virt) + "00"
        v = [int(bits[i:i + 6].ljust(6, "0"), 2) for i in range(0, len(bits), 6)]
        return b"!AIVDM,1,1,,A," + bytes(x + 48 if x < 40 else x + 56 for x in v) + b",0*00"

    def test_type(self):
        s.aid_heard(self.report(25))
        self.assertEqual(s.aids[993672001], {"atype": 25, "virt": False, "off": False})
        s.aid_heard(self.report(24, second=30, off=1, virt=1))
        self.assertEqual(s.aids[993672001], {"atype": 24, "virt": True, "off": True})
        s.aid_heard(self.report(24, off=1))                # no GPS time: "off position" means nothing
        self.assertFalse(s.aids[993672001]["off"])

    def test_other_lines(self):
        for line in (b"!AIVDM,1,1,,A,15M67F,0*00", b"!AIVDM,2,2,1,A,E8,2*00", b"!AIVDM,1,1,,A,E,0*00", b"", b"$GPGGA,1", b"!AIVDM,1,1,,A,,0*00"):
            s.aid_heard(line)
        self.assertEqual(s.aids, {})


class DroneList(unittest.TestCase):
    """The drone list in map.json, which CommsUnit also reads."""

    def drones(self, pilots=False, **kw):
        d = {"id": "TEST1", "idt": "serial", "ua": "Helicopter or multirotor", "lat": 47.6, "lon": -122.6, "alt": 300,
             "hgt": 200, "hgtRef": "takeoff", "spd": 10, "trk": 90, "vr": -394, "status": "airborne", "op": "OP1", "desc": "",
             "pilot": {"lat": 47.5, "lon": -122.5, "kind": "live"}, "ts": 1_800_000_000_000, "mac": "AA", "macs": ["AA"],
             "rssi": -60, "via": ["bt4"]}
        rx = mock.Mock()
        rx.snapshot.return_value = [dict(d, **kw)]
        with mock.patch.dict(s._drones, rx=rx), mock.patch.object(s, "pilots_shown", return_value=pilots):
            return json.loads(json.dumps(s.map_drones()))[0]

    def test_climb_rate(self):
        self.assertEqual(self.drones()["vr"], -394)
        self.assertEqual(self.drones(vr=0)["vr"], 0)
        d = self.drones(vr=None)                    # unknown: still in the list, as null
        self.assertIn("vr", d)
        self.assertIsNone(d["vr"])

    def test_pilot_stays_out_unless_shown(self):
        d = self.drones()
        self.assertEqual((d["pilot"], d["op"]), (None, ""))
        self.assertEqual(self.drones(pilots=True)["op"], "OP1")


class Version(unittest.TestCase):
    def test_versions_match(self):
        root = os.path.dirname(os.path.abspath(s.__file__))
        with open(os.path.join(root, "install.sh")) as f:
            self.assertIn("\nSKYHARBOR_VERSION=%s\n" % s.VERSION, f.read())
        with open(os.path.join(root, "CHANGELOG.md")) as f:
            self.assertEqual(next(x for x in f if x.startswith("## ")).split()[1], s.VERSION)


if __name__ == "__main__":
    unittest.main()
