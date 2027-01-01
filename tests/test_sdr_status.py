"""SkyHarbor's tests. Run: python3 -m unittest discover tests

Nothing here touches real USB hubs, services or the network.
"""
import collections
import gzip
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sdr_status as s  # noqa: E402

REAL_PORTS_CONNECTED = s.ports_connected
REAL_HUB_CAN_SWITCH = s.hub_can_switch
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
                "PORTS_OFF_FILE": os.path.join(self.tmp.name, "ports-off.json"),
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


class SharedSerials(Watchdog):
    """Two radios with the same serial. Also runs every Watchdog test, with list-based radios."""

    def setUp(self):
        super().setUp()
        self.extra, self.alerts = [], []
        plain = s.usb_list
        for name, new in {"usb_list": lambda: plain() + self.extra,
                          "wd_alert": lambda c, title, text, urgent=False: self.alerts.append(title)}.items():
            p = mock.patch.object(s, name, new)
            p.start()
            self.addCleanup(p.stop)

    def twin(self, serial="A", port="1-1.3", in_use=False):
        return {"eff": serial, "usb_port": port, "pending": False, "in_use": in_use}

    def test_told_once_and_again_when_one_drops(self):
        self.extra = [self.twin()]
        self.run_minutes(10)
        self.assertEqual([e for e, _ in self.events], ["SAME SERIAL"])
        self.assertIn("1-1.3, 1-1.A", self.events[0][1])
        self.extra = []
        self.run_minutes(1)
        self.assertEqual(len(self.events), 1)                 # one missed check isn't a drop yet
        self.run_minutes(10)
        self.assertEqual([e for e, _ in self.events], ["SAME SERIAL", "DROPPED"])
        self.assertIn("last seen on 1-1.3", self.events[1][1])
        self.assertEqual((self.alerts, self.cycles), (["radios share a serial", "ADS-B radio dropped"], 0))

    def test_a_blip_is_not_a_drop(self):
        for extra in ([self.twin()], [], [self.twin()], [], [self.twin()]):
            self.extra = extra
            self.run_minutes(1)
        self.assertEqual([e for e, _ in self.events], ["SAME SERIAL"])

    def test_numbering_or_moving_one_is_not_a_drop(self):
        self.extra = [self.twin()]
        self.run_minutes(2)
        self.extra = [self.twin(port="1-1.2")]                # moved
        self.run_minutes(5)
        self.extra = [self.twin("SKY00001", "1-1.2")]         # has its own number now
        self.run_minutes(5)
        self.extra = []                                       # a spare without a job, unplugged
        self.run_minutes(5)
        self.assertEqual([e for e, _ in self.events], ["SAME SERIAL"])

    def test_a_port_turned_off_is_not_a_drop(self):
        self.extra = [self.twin()]
        self.run_minutes(2)
        s.save_ports_off({3: {"serials": ["A"]}})
        self.extra = []
        self.run_minutes(5)
        self.assertEqual([e for e, _ in self.events], ["SAME SERIAL"])
        self.assertEqual(s.off_serials(), set())              # the other A is still looked after
        self.usb = {"B"}
        self.run_minutes(5)
        self.assertIn("DROPPED", [e for e, _ in self.events])

    def test_all_of_them_gone_is_an_ordinary_drop(self):
        self.extra = [self.twin()]
        self.run_minutes(2)
        self.usb, self.extra = {"B"}, []
        self.run_minutes(4)
        self.assertEqual([e for e, _ in self.events][:3], ["SAME SERIAL", "DROPPED", "POWER CYCLE"])

    def test_spares_that_share_a_serial_raise_no_alert(self):
        self.extra = [self.twin("00000001", "1-1.2"), self.twin("00000001", "1-1.3")]
        self.run_minutes(3)
        self.extra.pop()
        self.run_minutes(5)
        self.assertEqual((self.events, self.alerts), ([], []))

    def test_the_one_in_use_counts(self):
        self.extra = [self.twin(port="1-1.0", in_use=True)]
        self.run_minutes(1)
        with open(self.state) as f:
            self.assertEqual(json.load(f)["ports"]["A"], "1-1.0")

    def test_list_for_the_page(self):
        usb = [self.twin("", "1-1.4"), self.twin("X", "1-1.2"), self.twin("X", "1-1.1"), self.twin("", "1-1.3"), self.twin("Y", "2-1")]
        self.assertEqual(s.shared_serials(usb), [{"serial": "(none)", "ports": ["1-1.3", "1-1.4"]},
                                                 {"serial": "X", "ports": ["1-1.1", "1-1.2"]}])


class Numbering(unittest.TestCase):
    """number_radios(): sticks that share a serial each get their own."""

    def number(self, *radios):
        usb = [{"eff": e, "usb_port": p, "in_use": used} for e, p, used in radios]
        written = {}

        def write(port, old, new):
            u = next(x for x in usb if x["usb_port"] == port)
            self.assertEqual((u["eff"], u["in_use"]), (old, False))
            self.assertNotIn(new, [x["eff"] for x in usb])
            u["eff"] = written[port] = new
            return True, "ok"
        with mock.patch.object(s, "usb_list", lambda: [dict(u) for u in usb]), mock.patch.object(s, "write_serial", write):
            result = s.number_radios()
        self.assertEqual(s.shared_serials(usb), [])
        return written, result

    def test_new_sticks(self):
        written, result = self.number(("00000001", "1-1.1", False), ("00000001", "1-1.2", False), ("SKY00001", "1-1.3", False))
        self.assertEqual(written, {"1-1.1": "SKY00002", "1-1.2": "SKY00003"})
        self.assertTrue(result["ok"])

    def test_the_radio_doing_the_job_keeps_its_serial(self):
        self.assertEqual(self.number(("00001090", "1-1.1", False), ("00001090", "1-1.2", True))[0], {"1-1.1": "SKY00001"})

    def test_nothing_to_do(self):
        self.assertEqual(self.number(("00001090", "1-1.1", True), ("00000162", "1-1.2", True))[0], {})


class IdleRadios(unittest.TestCase):
    """Radio setup lists an idle stick that shares a job's serial, and can give it another job directly."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.usb, self.ran, self.not_installed = tmp.name, [], [], set()
        self.entry = {j["id"]: j["entry"] for j in s.JOBS}
        self.stick("1-1.2.1.1", "00001090")
        self.stick("1-1.2.1.2", "00001090", in_use=True)
        self.stick("1-1.2.1.3", "00000162", in_use=True)
        self.results = []

        def run(cmd, **_):
            self.ran.append(cmd)
            return subprocess.CompletedProcess(cmd, int(cmd[1] == "enable" and cmd[2] in self.not_installed), "", "")

        def write(port, old, new):
            u = next(x for x in self.usb if x["usb_port"] == port)
            self.assertEqual((u["eff"], u["in_use"]), (old, False))
            u["eff"] = u["pending"] = new
            return True, "written"
        for name, new in (("usb_list", lambda: [dict(u) for u in self.usb]), ("DONGLES", [self.entry["1090"], self.entry["ais"]]),
                          ("restart_ready", lambda: True), ("status", lambda: {"dongles": []}), ("aprs_installed", lambda: False),
                          ("radio_result", lambda: None), ("RESTART_DIR", self.dir), ("_radio", {"requested": 0.0}),
                          ("DONGLES_FILE", os.path.join(self.dir, "dongles.json")), ("write_serial", write),
                          ("write_radio_result", self.results.append)):
            p = mock.patch.object(s, name, new)
            p.start()
            self.addCleanup(p.stop)
        for p in (mock.patch.object(s.subprocess, "run", run), mock.patch.object(s.time, "sleep")):
            p.start()
            self.addCleanup(p.stop)

    def stick(self, port, serial, in_use=False):
        self.usb.append({"serial": serial, "pending": None, "eff": serial, "usb_port": port, "node": port,
                         "in_use": in_use, "product": "SDR"})

    def saved(self):
        with open(s.DONGLES_FILE) as f:
            return json.load(f)

    def requests(self):
        return [n for n in os.listdir(self.dir) if n.startswith("skyharbor-label")]

    def test_the_idle_one_is_listed_and_the_working_one_has_the_job(self):
        d = s.radios_data()
        self.assertEqual([(u["usb_port"], u["serial"], u["of"], u["sure"]) for u in d["spare"]],
                         [("1-1.2.1.1", "00001090", "Aircraft 1090", True)])
        self.assertEqual({j["id"]: j["usb_port"] for j in d["jobs"]}, {"1090": "1-1.2.1.2", "978": None, "ais": "1-1.2.1.3"})
        self.assertEqual(d["new"], [])

    def test_every_stick_is_listed_once(self):
        self.stick("1-1.2.1.4", "00001090")
        self.stick("1-1.2.2", "00000001")
        d = s.radios_data()
        listed = [u["usb_port"] for u in d["spare"] + d["new"]] + [j["usb_port"] for j in d["jobs"] if j["usb_port"]]
        self.assertEqual(sorted(listed), sorted(u["usb_port"] for u in self.usb))

    def test_the_idle_one_can_be_given_a_job(self):
        self.assertEqual(s.request_label("978", "1-1.2.1.1")[0], 200)
        self.assertEqual(self.requests(), ["skyharbor-label.978.1-1.2.1.1.00001090"])

    def test_the_working_ones_cannot(self):
        for port in ("1-1.2.1.2", "1-1.2.1.3"):
            self.assertEqual(s.request_label("978", port)[0], 409)
        self.assertEqual(s.request_label("ais", "1-1.2.1.1")[0], 409)      # that job is taken
        self.assertEqual(self.requests(), [])

    def test_nobody_can_tell_when_neither_is_in_use(self):
        self.usb[1]["in_use"] = False
        self.assertEqual([u["sure"] for u in s.radios_data()["spare"]], [False])
        for port in ("1-1.2.1.1", "1-1.2.1.2"):
            self.assertEqual(s.request_label("978", port)[0], 409)

    def test_the_root_helper_checks_again(self):
        self.usb[0]["in_use"], self.usb[1]["in_use"] = True, False         # they swapped after the page asked
        s.label_dongle("978", "1-1.2.1.1", "00001090")
        self.assertFalse(self.results[0]["ok"])
        self.assertEqual((self.ran, self.usb[0]["eff"]), ([], "00001090"))

    def test_choosing_a_job_starts_its_programs_at_boot(self):
        s.label_dongle("978", "1-1.2.1.1", "00001090")
        self.assertTrue(self.results[0]["ok"])
        self.assertEqual(self.usb[0]["eff"], "00000978")
        for unit in ("dump978-fa", "skyaware978"):
            self.assertIn(["systemctl", "enable", unit], self.ran)
        self.assertFalse([c for c in self.ran if "dump1090-fa" in c or "ais-catcher" in c])
        self.assertEqual([d["service"] for d in self.saved()], ["dump1090-fa", "ais-catcher", "dump978-fa"])

    def test_says_so_if_the_program_is_not_installed(self):
        self.not_installed = {"dump978-fa"}
        s.label_dongle("978", "1-1.2.1.1", "00001090")
        self.assertTrue(self.results[0]["ok"])
        self.assertIn("But dump978-fa couldn't be set to start", self.results[0]["message"])

    def test_nothing_is_turned_on_if_the_write_fails(self):
        with mock.patch.object(s, "write_serial", return_value=(False, "no")):
            s.label_dongle("978", "1-1.2.1.1", "00001090")
        self.assertFalse([c for c in self.ran if c[1] == "enable"])


class UsbBench(unittest.TestCase):
    """A simulated Pi 4 with a fake /sys/bus/usb/devices."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.events, self.restarted, self.stuck = tmp.name, [], [], False
        self.usb = os.path.join(tmp.name, "usb")
        self.device("1-1", idVendor="2109", idProduct="3431", bDeviceClass="09")
        for n in (1, 2, 3, 4):
            self.put("1-1:1.0/1-1-port%d/disable" % n, "0")
            self.put("2-0:1.0/usb2-port%d/disable" % n, "0")
        self.plugged = {2: "A", 4: "B"}
        for n, serial in self.plugged.items():
            self.radio(n, serial)

        def switch(path, value):
            """What Linux does: the device goes away with its port, and comes back with it."""
            if self.stuck:
                raise OSError("no")
            with open(path, "w") as f:
                f.write(value)
            n = int(path.split("/")[-2][-1])
            if "1-1-port" in path and n in self.plugged:
                if value == "1":
                    shutil.rmtree(os.path.join(self.usb, "1-1.%d" % n), ignore_errors=True)
                else:
                    self.radio(n, self.plugged[n])
        for name, new in {
                "USB_DEVICES": self.usb, "WATCHDOG_DIR": tmp.name, "RUN_DIR": tmp.name, "RESTART_DIR": tmp.name,
                "PORTS_OFF_FILE": os.path.join(tmp.name, "ports-off.json"),
                "SOCKETS_OFF_FILE": os.path.join(tmp.name, "sockets-off.json"), "POWER_FILE": os.path.join(tmp.name, "usb-power.json"),
                "SETTINGS_FILE": os.path.join(tmp.name, "settings.json"), "_seen": {"ports": {}, "hubs": {}}, "_power": {"requested": 0.0},
                "WATCHDOG_STATE": os.path.join(tmp.name, "state.json"),
                "WATCHDOG_STATUS": os.path.join(tmp.name, "status.json"),
                "DONGLES": [A, B], "_model": lambda: PI4, "_write_switch": switch, "usb_list": self.radios,
                "restart_ready": lambda: True, "port_protected": lambda n: "", "ports_connected": set,
                "pi_health": dict, "wd_log": lambda ev, text, health: self.events.append((ev, text)),
                "wd_alert": lambda *a, **k: self.fail("no alert expected"), "_svc_enabled": lambda u: True,
                "_restart": lambda u: self.restarted.append(u) or "ok", "_port": {"requested": 0.0},
                "last_msg": {"A": 0, "B": 0}, "_range": {},
                **{k: {"A": collections.deque(), "B": collections.deque()}
                   for k in ("stamps", "up_stamps", "down_stamps")}}.items():
            p = mock.patch.object(s, name, new)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(s.time, "sleep")
        p.start()
        self.addCleanup(p.stop)

    def put(self, path, text):
        path = os.path.join(self.usb, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def device(self, name, **files):
        for k, v in files.items():
            self.put(name + "/" + k, v)

    def radio(self, n, serial):
        self.device("1-1.%d" % n, idVendor="0bda", idProduct="2838", serial=serial, bDeviceClass="00")

    def radios(self):
        return [{"eff": s.read(d + "/serial"), "serial": s.read(d + "/serial"), "pending": False,
                 "usb_port": os.path.basename(d), "product": "x"}
                for d in sorted(s.glob.glob(self.usb + "/*")) if s.read(d + "/idVendor") == "0bda"]

    def switch(self, n, side="1-1:1.0/1-1-port%d"):
        return s.read(os.path.join(self.usb, side % n, "disable"))


class Ports(UsbBench):
    """The USB ports section."""

    def test_which_port_a_device_is_on(self):
        for name, n in {"1-1.2": 2, "1-1.3.4": 3, "2-1": 1, "2-2.1": 2, "1-1": None, "1-1.2:1.0": None, "usb2": None,
                        "3-1": None, "1-1.5": None, "": None}.items():
            self.assertEqual(s.port_of(name), n, name)

    def test_off_and_on(self):
        self.assertEqual(s.switch_port(2, False, s.port_id(2)), (True, "Port 2's data is off."))
        self.assertEqual([self.switch(n) for n in (1, 2, 3, 4)], ["0", "1", "0", "0"])
        self.assertEqual(self.switch(2, "2-0:1.0/usb2-port%d"), "1")
        self.assertEqual(s.off_serials(), {"A"})
        self.assertTrue(s.switch_port(2, True)[0])
        self.assertEqual((self.switch(2), self.switch(2, "2-0:1.0/usb2-port%d")), ("0", "0"))
        self.assertEqual((s.load_ports_off(), self.restarted), ({}, ["dump1090-fa"]))
        self.assertEqual([e for e, _ in self.events], ["PORT OFF", "PORT ON"])

    def test_page_data(self):
        s.switch_port(2, False, s.port_id(2))
        ports = {p["n"]: p for p in s.ports_data()["ports"]}
        self.assertEqual((ports[2]["on"], ports[2]["name"], ports[2]["serial"]), (False, "ADS-B · 1090 MHz", "A"))
        self.assertEqual((ports[4]["on"], ports[4]["pic"]), (True, "AIS"))
        self.assertIn("Ships will stop", ports[4]["warn"])
        self.assertEqual((ports[3]["kind"], ports[3]["warn"]), ("empty", ""))
        card = {c["serial"]: c for c in s.status()["dongles"]}["A"]
        self.assertTrue(card["port_off"])

    def test_a_stick_that_does_not_answer(self):
        with open(s.WATCHDOG_STATUS, "w") as f:
            json.dump({"connected": [1, 2, 4]}, f)
        ports = {p["n"]: p for p in s.ports_data()["ports"]}
        self.assertEqual((ports[1]["pic"], ports[1]["kind"]), ("Unknown", "bad"))
        self.assertEqual(ports[3]["pic"], "Empty")

    def test_hub_names_what_is_on_it(self):
        self.device("1-1.3", idVendor="1", idProduct="2", bDeviceClass="09")
        self.device("1-1.3.4", idVendor="1", idProduct="2", bDeviceClass="09")
        self.device("1-1.3.4.1", idVendor="0bda", idProduct="2838", serial="A", bDeviceClass="00")
        self.device("1-1.3.1", idVendor="9", idProduct="9", bDeviceClass="00")
        d = s.describe_port(3, {u["usb_port"]: u for u in self.radios()})
        self.assertEqual((d["pic"], d["text"], d["serials"]), ("Hub", "ADS-B, 1 other device", ["A"]))

    def unplug(self, n):
        shutil.rmtree(os.path.join(self.usb, "1-1.%d" % n))
        self.plugged.pop(n, None)

    def run_watchdog(self, times, **conf):
        with mock.patch.object(s, "radio_lock", lambda wait: True), mock.patch.object(s.os, "geteuid", return_value=0), \
                mock.patch.object(s, "wd_conf", lambda: dict(s.WATCHDOG_DEFAULTS, **conf)), \
                mock.patch.object(s, "_svc_state", lambda u: "active"), mock.patch.object(s, "_page_cards", dict), \
                mock.patch.object(s, "usb_power_cycle", side_effect=AssertionError("no power cycle expected")):
            for _ in range(times):
                s.watchdog()

    def test_watchdog_leaves_an_off_port_alone_and_turns_it_off_again(self):
        s.switch_port(2, False, s.port_id(2))
        s._write_switch(os.path.join(self.usb, "1-1:1.0/1-1-port2/disable"), "0")      # as after a reboot
        self.run_watchdog(5)
        self.assertEqual(self.switch(2), "1")
        with open(s.WATCHDOG_STATUS) as f:
            info = json.load(f)
        self.assertEqual((info["missing"], info["off"]), ([], ["ADS-B"]))
        self.assertEqual([e for e, _ in self.events], ["PORT OFF"])

    def test_a_radio_that_dropped_earlier_belongs_to_the_port(self):
        with open(s.WATCHDOG_STATE, "w") as f:
            json.dump({"ports": {"A": "1-1.1", "B": "1-1.4"}}, f)
        shutil.rmtree(os.path.join(self.usb, "1-1.2"))
        self.plugged.pop(2)
        s.switch_port(1, False, s.port_id(1))
        self.assertEqual(s.off_serials(), {"A"})

    def test_a_radio_moved_off_an_off_port_is_watched_again(self):
        s.switch_port(2, False, s.port_id(2))
        self.run_watchdog(3)
        self.assertEqual(s.off_serials(), {"A"})              # not seen anywhere: still belongs to port 2
        self.plugged = {4: "B", 3: "A"}
        self.radio(3, "A")
        self.run_watchdog(1)
        self.assertEqual((s.off_serials(), self.switch(2)), (set(), "1"))      # port 2 itself stays off
        self.unplug(3)
        alerts = []
        with mock.patch.object(s, "wd_alert", lambda c, title, *a, **k: alerts.append(title)), \
                mock.patch.object(s, "pi_health", lambda: {"throttled": "0x0", "temp_c": 40}):
            self.run_watchdog(5, POWER_CYCLE="0")
        self.assertIn(("DROPPED", "ADS-B 1090 MHz (A) is gone from USB (last seen on 1-1.3)"), self.events)
        self.assertEqual(alerts, ["ADS-B radio dropped"])
        with open(s.WATCHDOG_STATUS) as f:
            info = json.load(f)
        self.assertEqual((info["missing"], info["off"]), (["A"], []))

    def test_a_missing_radio_whose_place_is_taken_is_not_marked_off(self):
        with open(s.WATCHDOG_STATE, "w") as f:
            json.dump({"ports": {"A": "1-1.2", "B": "1-1.4"}}, f)
        self.unplug(2)
        self.device("1-1.2", idVendor="9", idProduct="9", bDeviceClass="00")
        self.assertTrue(s.switch_port(2, False, s.port_id(2))[0])
        self.assertEqual((self.switch(2), s.off_serials()), ("1", set()))

    def test_a_place_taken_on_the_usb_3_side_or_behind_a_hub(self):
        self.device("2-1", idVendor="9", idProduct="9", bDeviceClass="00")
        self.device("1-1.3", idVendor="1", idProduct="2", bDeviceClass="09")
        self.device("1-1.3.1", idVendor="9", idProduct="9", bDeviceClass="00")
        for path, taken in {"1-1.1": True, "2-1": True, "1-1.3.1": True, "1-1.3.2": False, "1-1.2": True}.items():
            self.assertEqual(s.spot_taken(path), taken, path)

    def test_a_device_the_page_did_not_show_is_not_turned_off(self):
        shown = s.port_id(2)
        self.assertEqual({p["n"]: p["id"] for p in s.ports_data()["ports"]}[2], shown)

        def refused(page):
            self.assertEqual(s.request_port(2, False, page)[0], 409)
            self.assertFalse(s.switch_port(2, False, page)[0])
            self.assertEqual((self.switch(2), s.load_ports_off(), s._port["requested"]), ("0", {}, 0.0))
        refused("")                                           # the page showed an empty port, or didn't say
        for change in ({"serial": "C"}, {"idProduct": "2832"}, {"idVendor": "1234"}):
            self.device("1-1.2", **change)
            refused(shown)
            self.radio(2, "A")
        self.device("1-1.2", devnum="99")                     # the same stick, reconnected
        self.assertEqual(s.port_id(2), shown)
        self.assertEqual(s.request_port(2, False, shown)[0], 200)
        self.unplug(2)                                        # and gone at the moment it's turned off
        self.assertTrue(s.switch_port(2, False, shown)[0])
        self.assertEqual(self.switch(2), "1")

    def test_a_device_added_to_a_hub_is_not_turned_off(self):
        self.device("1-1.3", idVendor="1", idProduct="2", bDeviceClass="09")
        self.device("1-1.3.1", idVendor="0bda", idProduct="2838", serial="X", bDeviceClass="00")
        shown = s.port_id(3)
        self.device("1-1.3.2", idVendor="0bda", idProduct="2838", serial="X", bDeviceClass="00")     # same serial too
        self.assertFalse(s.switch_port(3, False, shown)[0])
        shutil.rmtree(os.path.join(self.usb, "1-1.3.2"))
        shutil.rmtree(os.path.join(self.usb, "1-1.3.1"))      # one that's gone is fine
        self.assertTrue(s.switch_port(3, False, shown)[0])

    def test_the_root_helper_checks_again(self):
        """The whole way: the page's request, a swap before the helper runs, and its answer."""
        box, real = os.path.join(self.dir, "restart"), os.open
        os.mkdir(box)

        def fake_open(path, *a, **k):
            return real(path.replace("/run/sdr-status", self.dir) if isinstance(path, str) else path, *a, **k)

        def helper():
            with mock.patch.object(s.os, "open", fake_open), \
                    mock.patch.object(s, "radio_lock", lambda wait: True):
                s.restart_helper()
            return s._load_json(os.path.join(self.dir, s.PORT_RESULT))
        with mock.patch.object(s, "RESTART_DIR", box):
            shown = s.port_id(2)
            self.assertEqual(s.request_port(2, False, shown)[0], 200)
            self.device("1-1.2", serial="C")
            result = helper()
            self.assertEqual((result["ok"], self.switch(2)), (False, "0"))
            self.assertIn("has changed", result["message"])
            s._port["requested"] = 0.0
            self.radio(2, "A")
            self.assertEqual(s.request_port(2, False, shown)[0], 200)
            self.assertEqual((helper()["ok"], self.switch(2)), (True, "1"))

    def test_protected_port_stays_on(self):
        with mock.patch.object(s, "port_protected", lambda n: "A USB drive is on this port, so it stays on."):
            self.assertEqual(s.request_port(2, False, s.port_id(2))[0], 409)
            self.assertFalse(s.switch_port(2, False, s.port_id(2))[0])
        self.assertEqual((self.switch(2), s.load_ports_off()), ("0", {}))

    def test_failure_is_not_remembered(self):
        self.stuck = True
        self.assertFalse(s.switch_port(2, False, s.port_id(2))[0])
        self.assertEqual(s.load_ports_off(), {})

    def test_hub_port_status(self):
        """The ioctl that asks the hub, with the hub's answer faked."""
        self.device("1-1", busnum="1", devnum="2")
        asked = []

        def ioctl(fd, code, c):
            asked.append((code, c.bRequestType, c.bRequest, c.wIndex, c.wLength))
            s.ctypes.memmove(c.data, b"\x01\x01\0\0" if c.wIndex in (1, 4) else b"\0\x01\0\0", 4)
        real = REAL_PORTS_CONNECTED
        with mock.patch.object(s.os, "open", return_value=9) as op, mock.patch.object(s.os, "close"), \
                mock.patch.object(s.fcntl, "ioctl", ioctl):
            self.assertEqual(real(), {1, 4})
        op.assert_called_with("/dev/bus/usb/001/002", os.O_RDWR)
        size = s.ctypes.sizeof(s._CtrlTransfer)
        self.assertEqual(asked[0], (0xC0005500 | size << 16, 0xA3, 0, 1, 4))

    def test_requests(self):
        for n in (0, 5, True):
            self.assertEqual(s.request_port(n, False)[0], 400)
        for bad in ("x", "../../etc", "0123abcd/", "0123ABCD", "0123abcd.", "0123abcd\n", ".".join(["0123abcd"] * 25)):
            self.assertEqual(s.request_port(2, False, bad)[0], 400, bad)
        self.assertEqual(s.request_port(2, False, s.port_id(2))[0], 200)
        self.assertTrue(os.path.exists(os.path.join(self.dir, "skyharbor-port.2.off." + s.port_id(2))))
        self.assertEqual(s.request_port(4, False, s.port_id(4))[0], 429)
        for bad in ("skyharbor-port.5.off", "skyharbor-port.2.off\n", "skyharbor-port.2.cycle", "xskyharbor-port.2.on"):
            self.assertIsNone(s.PORT_RE.match(bad))

    def test_other_models_do_not_show_it(self):
        for model in ("Raspberry Pi 400 Rev 1.0", "Raspberry Pi 500 Rev 1.0", "Raspberry Pi Model B Rev 2",
                      "Raspberry Pi Compute Module 4 Rev 1.0", "Raspberry Pi 5 Model B Rev 1.0", ""):    # Pi 5: hub not found
            with mock.patch.object(s, "_model", return_value=model):
                self.assertEqual(s.ports_data(), {"show": False}, model)
                self.assertEqual(s.request_port(2, False, s.port_id(2))[0], 503, model)

    def test_each_model_has_its_own_picture(self):
        for model, hub, lan, where in (
                (PI2, ("1-1", "0424", "9514"), "left", {"1-1.2": 1, "1-1.3": 2, "1-1.4": 3, "1-1.5.1": 4, "1-1.1": None}),
                (PI3, ("1-1", "0424", "2514"), "left", {"1-1.1.2": 1, "1-1.1.3": 2, "1-1.3": 3, "1-1.2": 4, "1-1.1.1": None}),
                ("Raspberry Pi 3 Model B Rev 1.2", ("1-1", "0424", "9514"), "left", {"1-1.2": 1, "1-1.5": 4}),
                ("Raspberry Pi 5 Model B Rev 1.0", ("usb3", "1d6b", "0002"), "left",
                 {"3-1": 1, "4-1": 1, "1-1": 2, "2-1.4": 2, "1-2": 3, "3-2": 4, "usb1": None})):
            with self.subTest(model), mock.patch.object(s, "_model", return_value=model):
                self.device(hub[0], idVendor=hub[1], idProduct=hub[2])
                self.assertEqual({k: s.port_of(k) for k in where}, where)
                j = s.ports_data()
                self.assertEqual((j["show"], j["lan"], j["can"], len(j["ports"])), (True, lan, False, 4))
                self.assertEqual(j["model"], model.split(" Rev")[0])
                self.assertEqual([p["blue"] for p in j["ports"]], [True, True, False, False] if "Pi 5" in model else [False] * 4)
                self.assertEqual((s.request_port(2, False, s.port_id(2))[0], s.switch_port(2, False, s.port_id(2))[0]), (503, False))

    def test_off_ports_are_forgotten_on_another_model(self):
        s.switch_port(2, False, s.port_id(2))
        with mock.patch.object(s, "_model", return_value=PI3):
            self.assertEqual((s.off_serials(), s.load_ports_off()), (set(), {}))
        self.assertEqual(s.off_serials(), {"A"})

    def test_hub_behind_a_socket(self):
        self.assertEqual([s._port_parent(x) for x in ("1-1.2", "1-1.1.3", "3-1")], [("1-1", 2), ("1-1.1", 3), ("usb3", 1)])


class Hub(UsbBench):
    """A 7-port hub: two 4-port chips, one plugged into port 1 of the other. A is in socket 1, B in socket 5."""
    MODEL = {"idVendor": "045b", "idProduct": "0209", "bDeviceClass": "09", "maxchild": "4", "bmAttributes": "e0"}

    def setUp(self):
        super().setUp()
        self.unplug_all()
        self.can, self.obeys, self.on_hub, self.power = True, True, {".1.1": "A", ".2": "B"}, True
        self.port = 2
        self.plug_hub(2)
        real = s._write_switch

        def switch(path, value):
            hub, _, n = path.split("/")[-2].rpartition("-port")
            if hub.count(".") == 0:                        # one of the Pi's own ports
                real(path, value)
                if hub == "1-1" and int(n) == self.port:
                    self.remove_hub() if value == "1" else self.plug_hub(self.port)
                return
            with open(path, "w") as f:
                f.write(value)
            at = hub[len("1-1.%d" % self.port):] + "." + n
            if at in self.on_hub and self.obeys:
                self.stick(at) if value == "0" else shutil.rmtree(os.path.join(self.usb, hub + "." + n), ignore_errors=True)

        def uhubctl(target, action):
            self.powered.append((target[1], action))
            if target == ["-l", "1-1"]:
                self.power = action == "on"
                self.plug_hub(self.port) if self.power else self.remove_hub()
            return True
        self.powered, self.ran, self.timer = [], [], 0
        for name, new in {"_write_switch": switch, "_uhubctl": uhubctl, "hub_can_switch": lambda c: self.can,
                          "usb_storage_in_use": lambda: False}.items():
            p = mock.patch.object(s, name, new)
            p.start()
            self.addCleanup(p.stop)
        real_run = subprocess.run

        def run(cmd, *a, **k):
            if cmd[0] not in ("systemctl", "systemd-run"):
                return real_run(cmd, *a, **k)
            self.ran.append(cmd)
            return subprocess.CompletedProcess(cmd, self.timer if cmd[0] == "systemd-run" else 0, "", "")
        for p in (mock.patch.object(s.subprocess, "run", run), mock.patch.object(s.shutil, "which", return_value="/usr/sbin/uhubctl")):
            p.start()
            self.addCleanup(p.stop)
        self.save_status(hub_switch=["045b:0209"])

    def save_status(self, **data):
        with open(s.WATCHDOG_STATUS, "w") as f:
            json.dump(data, f)

    def unplug_all(self):
        for n in list(self.plugged):
            shutil.rmtree(os.path.join(self.usb, "1-1.%d" % n))
        self.plugged = {}

    def stick(self, at):
        self.device("1-1.%d%s" % (self.port, at), idVendor="0bda", idProduct="2838", serial=self.on_hub[at], bDeviceClass="00")

    def plug_hub(self, n):
        self.port, top = n, "1-1.%d" % n
        for chip in (top, top + ".1"):
            self.device(chip, **self.MODEL)
            for i in range(1, 5):
                self.put("%s:1.0/%s-port%d/disable" % (chip, chip, i), "0")
        for at in self.on_hub:
            self.stick(at)

    def remove_hub(self):
        for d in s.glob.glob(os.path.join(self.usb, "1-1.%d*" % self.port)):
            shutil.rmtree(d)

    def hub(self):
        hubs = s.ports_data()["hubs"]
        self.assertEqual(len(hubs), 1)
        return hubs[0]

    def socket_switch(self, name):
        hub, _, n = name.rpartition(".")
        return s.read(os.path.join(self.usb, "%s:1.0/%s-port%s/disable" % (hub, hub, n)))

    def off(self, name):
        return s.switch_socket(name, False, s.devices_id(s.socket_devices(name)))

    def test_two_chips_are_drawn_as_one_hub(self):
        h = self.hub()
        self.assertEqual([x["usb_port"] for x in h["sockets"]],
                         ["1-1.2.1.1", "1-1.2.1.2", "1-1.2.1.3", "1-1.2.1.4", "1-1.2.2", "1-1.2.3", "1-1.2.4"])
        self.assertEqual([x["pic"] for x in h["sockets"]], ["ADS-B", "Empty", "Empty", "Empty", "AIS", "Empty", "Empty"])
        self.assertEqual((h["port"], h["id"], h["own"], h["flip"], h["gone"]), (2, "045b:0209", True, False, False))
        self.assertTrue(all(x["can"] and x["on"] for x in h["sockets"]))
        self.assertEqual({c["name"]: c["usb_place"] for c in s.status()["dongles"]}, {"ADS-B": "Hub, socket 1", "AIS": "Hub, socket 5"})

    def test_another_model_of_hub_in_a_socket_is_not_part_of_it(self):
        self.device("1-1.2.3", idVendor="1", idProduct="2", bDeviceClass="09", maxchild="4")
        self.device("1-1.2.3.1", idVendor="0bda", idProduct="2838", serial="C", bDeviceClass="00")
        sockets = self.hub()["sockets"]
        self.assertEqual((len(sockets), sockets[5]["pic"], sockets[5]["text"]), (7, "Hub", "1 other device"))

    def test_the_hub_can_be_on_any_port(self):
        for n in (1, 3, 4, 2):
            self.remove_hub()
            self.plug_hub(n)
            h = self.hub()
            self.assertEqual((h["port"], [x["pic"] for x in h["sockets"] if x["used"]]), (n, ["ADS-B", "AIS"]))
            self.assertEqual(s.ports_data()["ports"][n - 1]["pic"], "Hub")

    def test_a_gps_is_shown_as_one(self):
        self.device("1-1.2.1.2", idVendor="1546", idProduct="01a7", bDeviceClass="02", product="u-blox 7 - GPS/GNSS Receiver")
        socket = lambda n: [self.hub()["sockets"][n - 1][k] for k in ("pic", "text", "kind")]
        self.assertEqual(socket(2), ["GPS", "Connected", "other"])                    # plugged in, not set up
        card = {"state": "green", "label": "FIX", "in_use": 6, "port": ""}
        with mock.patch.object(s, "gps_card", lambda: card):
            self.assertEqual(socket(2), ["GPS", "6 satellites", "ok"])
            card.update(state="amber", label="NO FIX YET")
            self.assertEqual(socket(2), ["GPS", "No fix", "bad"])
            self.device("1-1.2.3", idVendor="10c4", idProduct="ea60", bDeviceClass="00", product="CP2102 USB to UART")
            self.assertEqual(socket(6)[0], "Device")                                  # it could be anything
            self.put("1-1.2.3:1.0/ttyUSB7/port_number", "0")
            card["port"] = "/dev/ttyUSB7"                                             # the one SkyHarbor was told to read
            self.assertEqual(socket(6)[0], "GPS")

    def test_only_turning_the_gps_off_pauses_its_alerts(self):
        self.device("1-1.2.1.2", idVendor="1546", idProduct="01a7", bDeviceClass="02", product="u-blox 7")
        self.device("1-1.2.3", idVendor="1", idProduct="2", bDeviceClass="00", product="Lamp")
        self.on_hub.update({".3": "x", ".1.2": "y"})
        self.assertTrue(self.off("1-1.2.3")[0])
        self.assertFalse(s.gps_is_off())
        self.assertTrue(self.off("1-1.2.1.2")[0])
        self.assertTrue(s.gps_is_off())

    def test_a_socket_off_and_on(self):
        self.assertEqual(self.off("1-1.2.1.1"), (True, "Hub socket 1's data is off."))
        self.assertEqual((self.socket_switch("1-1.2.1.1"), self.socket_switch("1-1.2.2"), self.switch(2)), ("1", "0", "0"))
        self.assertEqual(s.off_serials(), {"A"})
        x = self.hub()["sockets"][0]
        self.assertEqual((x["on"], x["pic"], x["serial"], x["can"]), (False, "ADS-B", "A", True))
        self.assertEqual({c["serial"]: c["label"] for c in s.status()["dongles"]}["A"], "USB DATA TURNED OFF")
        self.assertEqual(s.switch_socket("1-1.2.1.1", True), (True, "Hub socket 1's data is on, and ADS-B restarted."))
        self.assertEqual((self.socket_switch("1-1.2.1.1"), s.load_sockets_off(), self.restarted), ("0", [], ["dump1090-fa"]))

    def test_an_off_socket_stays_off_when_the_hub_moves(self):
        self.off("1-1.2.1.1")
        self.remove_hub()
        self.plug_hub(4)                                      # Linux turns every socket on
        self.assertEqual(self.socket_switch("1-1.4.1.1"), "0")
        s.apply_ports_off()
        self.assertEqual((self.socket_switch("1-1.4.1.1"), self.socket_switch("1-1.4.2")), ("1", "0"))
        self.assertFalse(self.hub()["sockets"][0]["on"])
        self.assertTrue(s.switch_socket("1-1.4.1.1", True)[0])
        self.assertEqual(s.load_sockets_off(), [])

    def test_with_two_hubs_alike_only_the_same_port_counts(self):
        e = {"hub": "045b:0209", "at": ".1.1", "port": 2}
        two = {n: {"name": "1-1.%d" % n, "id": "045b:0209", "sockets": ["1-1.%d.1.1" % n]} for n in (1, 2, 4)}
        self.assertEqual(s.socket_path(e, two), "1-1.2.1.1")
        del two[2]
        self.assertEqual(s.socket_path(e, two), "")
        del two[1]
        self.assertEqual(s.socket_path(e, two), "1-1.4.1.1")

    def test_flip_and_own_supply_move_with_the_hub(self):
        self.assertEqual(s.save_hub("045b:0209", "flip", True)[0], 200)
        self.assertEqual(s.save_hub("045b:0209", "own", False)[0], 200)
        for bad in (("9999:0000", "flip", True), ("045b:0209", "x", True), ("045b:0209", "flip", "yes")):
            self.assertEqual(s.save_hub(*bad)[0], 400)
        self.remove_hub()
        self.plug_hub(3)
        self.assertEqual((self.hub()["flip"], self.hub()["own"]), (True, False))

    def test_a_hub_that_only_says_it_can_switch(self):
        self.obeys = False
        ok, message = self.off("1-1.2.1.1")
        self.assertFalse(ok)
        self.assertIn("may not support it", message)
        self.assertEqual((self.socket_switch("1-1.2.1.1"), s.load_sockets_off()), ("0", []))

    def test_a_hub_that_cannot_switch_has_no_buttons(self):
        self.can = False
        self.save_status(hub_switch=[])
        self.assertFalse(any(x["can"] for x in self.hub()["sockets"]))
        self.assertFalse(self.off("1-1.2.1.1")[0])
        self.assertEqual(s.load_sockets_off(), [])

    def test_socket_requests(self):
        shown = s.devices_id(s.socket_devices("1-1.2.1.1"))
        for bad in ("1-1.2", "1-1.2.1", "1-1.2.9", "x", "../1", ""):          # a Pi port, a chip and nonsense
            self.assertEqual(s.request_socket(bad, False, shown)[0], 400, bad)
            self.assertFalse(s.switch_socket(bad, False, shown)[0], bad)
        self.assertEqual(s.request_socket("1-1.2.1.1", False, "")[0], 409)     # the page didn't show this stick
        self.assertFalse(s.switch_socket("1-1.2.1.1", False, "")[0])
        self.assertEqual(s.request_socket("1-1.2.1.1", False, shown)[0], 200)
        name = "skyharbor-socket.1-1.2.1.1.off." + shown
        self.assertTrue(os.path.exists(os.path.join(self.dir, name)))
        self.assertEqual(s.SOCKET_RE.match(name).groups(), ("1-1.2.1.1", "off", "." + shown))
        with mock.patch.object(s, "protected", lambda here: "A USB drive is on this port, so it stays on."):
            self.assertEqual(s.request_socket("1-1.2.1.1", False, shown), (409, "A USB drive is on this socket, so it stays on."))

    def run_watchdog(self, times):
        with mock.patch.object(s, "radio_lock", lambda wait: True), mock.patch.object(s.os, "geteuid", return_value=0), \
                mock.patch.object(s, "wd_conf", lambda: dict(s.WATCHDOG_DEFAULTS)), mock.patch.object(s, "_svc_state", lambda u: "active"), \
                mock.patch.object(s, "_page_cards", dict), \
                mock.patch.object(s, "usb_power_cycle", side_effect=AssertionError("no power cycle expected")):
            for _ in range(times):
                s.watchdog()

    def test_watchdog_leaves_an_off_socket_alone_and_turns_it_off_again(self):
        self.off("1-1.2.2")
        s._write_switch(os.path.join(self.usb, "1-1.2:1.0/1-1.2-port2/disable"), "0")      # as after a reboot
        self.run_watchdog(4)
        self.assertEqual(self.socket_switch("1-1.2.2"), "1")
        info = s._load_json(s.WATCHDOG_STATUS)
        self.assertEqual((info["missing"], info["off"], info["hub_switch"]), ([], ["AIS"], ["045b:0209"]))

    def test_usb_2_or_3(self):
        self.assertEqual(self.hub()["usb"], 2)                # nothing on the USB 3 side
        self.device("2-2", idVendor="045b", idProduct="0210", bDeviceClass="09", maxchild="4")
        self.assertEqual(self.hub()["usb"], 3)
        s.power_off()
        self.assertEqual(self.hub()["usb"], 3)                # remembered while it's away
        s.power_on()
        self.remove_hub()
        self.plug_hub(4)                                      # a black port has no USB 3 side
        self.assertEqual(self.hub()["usb"], 2)

    def test_usb_3_side(self):
        for chip in ("2-2", "2-2.1"):
            self.device(chip, idVendor="045b", idProduct="0210", bDeviceClass="09", maxchild="4")
            self.put("%s:1.0/%s-port3/disable" % (chip, chip), "0")
        self.assertEqual(s._usb3_twin("1-1.2.1.3"), "2-2.1.3")
        self.assertEqual(len(s.socket_switches("1-1.2.1.3")), 2)
        self.device("2-2.1.3", idVendor="9", idProduct="9", bDeviceClass="00", product="Thing")
        self.assertEqual(self.hub()["sockets"][2]["name"], "Thing")
        self.device("2-2.1", maxchild="3")                    # not the same shape: leave the USB 3 side alone
        self.assertEqual(s._usb3_twin("1-1.2.1.3"), "")

    def test_power_off_and_done(self):
        self.assertTrue(s.power_data()["can"])
        s.power_request("off")
        self.assertEqual([x for x in self.powered], [("1-1", "off"), ("2", "off")])
        self.assertEqual([c[2] for c in self.ran if c[:2] == ["systemctl", "stop"]][1:], ["dump1090-fa", "ais-catcher"])
        timer = next(i for i, c in enumerate(self.ran) if c[0] == "systemd-run")
        self.assertLess(timer, next(i for i, c in enumerate(self.ran) if "dump1090-fa" in c))     # the way back on comes first
        self.assertIn("--on-active=600", self.ran[timer])
        pw = s.power_data()
        self.assertEqual((pw["on"], pw["auto"], 590 < pw["left"] <= 600), (False, False, True))
        self.assertEqual({c["label"] for c in s.status()["dongles"]}, {"USB POWER IS OFF"})
        self.assertEqual(s.request_port(1, False)[0], 409)    # nothing else is switched meanwhile
        self.assertFalse(s.switch_port(1, False)[0])
        s.power_request("on")
        self.assertEqual((s.load_power(), self.restarted), (None, ["dump1090-fa", "ais-catcher"]))
        with mock.patch.object(s, "write_radio_result") as w:
            s.power_request("on")                             # Done and the timer at once: the second does nothing
            self.assertEqual(w.call_args[0][0]["message"], "The Pi's USB power is on.")
        self.assertEqual(len(self.powered), 4)

    def test_the_hub_stays_in_the_picture_while_it_has_no_power(self):
        before = [x["pic"] for x in self.hub()["sockets"]]
        s.power_off()
        h = self.hub()
        self.assertEqual((h["gone"], [x["pic"] for x in h["sockets"]]), (True, before))
        self.assertEqual({x["text"] for x in h["sockets"]}, {"No power"})
        self.assertEqual(s.ports_data()["ports"][1]["pic"], "Hub")
        s.power_on()
        self.assertFalse(self.hub()["gone"])
        s.switch_port(2, False, s.port_id(2))
        self.assertEqual({x["text"] for x in self.hub()["sockets"]}, {"Offline"})
        s.switch_port(2, True)
        self.remove_hub()                                     # really unplugged
        self.assertEqual(s.ports_data()["hubs"], [])

    def test_ports_and_sockets_that_were_off_stay_off_after_power(self):
        s.switch_port(1, False)
        self.off("1-1.2.2")
        s.power_off()
        s._write_switch(os.path.join(self.usb, "1-1:1.0/1-1-port1/disable"), "0")          # as uhubctl does
        r = s.power_on()
        self.assertEqual((self.switch(1), self.socket_switch("1-1.2.2")), ("1", "1"))
        self.assertEqual((r["ok"], r["back"], r["missing"]), (True, ["ADS-B"], []))

    def test_a_stick_that_does_not_come_back_is_named(self):
        s.power_off()
        del self.on_hub[".1.1"]
        r = s.power_on()
        self.assertEqual((r["ok"], r["back"], r["missing"]), (False, ["AIS"], ["ADS-B"]))

    def test_all_by_itself(self):
        s.power_request("cycle")
        self.assertEqual([a for _, a in self.powered], ["off", "off", "on", "on"])
        self.assertIsNone(s.load_power())

    def test_no_power_off_without_a_way_back(self):
        self.timer = 1
        self.assertFalse(s.power_off()[0])
        self.assertEqual((self.powered, s.load_power()), ([], None))

    def test_power_that_cannot_all_be_cut_comes_back(self):
        with mock.patch.object(s, "_uhubctl", lambda t, a: self.powered.append((t[1], a)) or a == "on"):
            self.assertFalse(s.power_off()[0])
        self.assertEqual(([a for _, a in self.powered][-2:], s.load_power()), (["on", "on"], None))

    def test_watchdog_waits_then_turns_power_on(self):
        s.power_off()
        self.run_watchdog(5)
        self.assertEqual((s._load_json(s.WATCHDOG_STATUS)["paused"], len(self.powered)), (True, 2))
        now = time.monotonic()
        with mock.patch.object(s.time, "monotonic", lambda: now + 700):        # the timer never came
            self.run_watchdog(1)
        self.assertEqual((s.load_power(), [a for _, a in self.powered]), (None, ["off", "off", "on", "on"]))

    def test_time_without_usb_power_is_not_silence(self):
        with open(s.WATCHDOG_STATE, "w") as f:
            json.dump({"boot": s._boot_id(), "heard": {"B": True}, "trouble": {"B": {"since": None, "told": "", "mute": None}}}, f)
        s.power_off()
        before = time.monotonic()
        self.run_watchdog(1)
        st = s._load_json(s.WATCHDOG_STATE)
        self.assertGreaterEqual(st["trouble"]["B"]["since"], before)
        self.assertLess(s.silent_for(st, "B", 999999), 60)

    def test_watchdog_keeps_trying_if_power_does_not_come_on(self):
        s.power_off()
        with mock.patch.object(s, "_uhubctl", lambda t, a: False):
            self.assertFalse(s.power_on()["ok"])
        self.assertTrue(s.load_power())
        now = time.monotonic()
        with mock.patch.object(s.time, "monotonic", lambda: now + 61):
            self.run_watchdog(1)
        self.assertIsNone(s.load_power())

    def test_power_is_left_alone_with_a_drive_or_network_on_usb(self):
        with mock.patch.object(s, "port_protected", lambda n: "A network adapter is on this port, so it stays on." if n == 3 else ""):
            self.assertEqual(s.request_power("off"), (409, "A network adapter is on port 3, so USB power stays on."))
            self.assertFalse(s.power_off()[0])
        with mock.patch.object(s, "usb_storage_in_use", lambda: True):
            self.assertFalse(s.power_off()[0])
        with mock.patch.object(s.shutil, "which", return_value=None):
            self.assertIn("apt install uhubctl", s.power_data()["why"])
        self.assertEqual((s.request_power("maybe")[0], self.powered), (400, []))

    def test_no_update_while_power_is_off(self):
        s.power_off()
        with mock.patch.object(s, "update_available", lambda: True), \
                mock.patch.object(s.urllib.request, "urlopen", side_effect=AssertionError("no download expected")):
            self.assertEqual(s.request_update()[0], 409)
            s.install_update()

    def test_hint_when_the_hub_was_moved_to_a_port_that_is_off(self):
        s.switch_port(1, False)
        s.switch_port(3, False)
        self.assertEqual(s.ports_data()["hint"], "")
        self.remove_hub()
        self.assertIn("Did you move the hub or a stick? Ports 1 and 3 are set to Data Off.", s.ports_data()["hint"])

    def test_hub_descriptor(self):
        for low, individual in ((0xE9, True), (0xE8, False), (0xEA, False)):
            def ioctl(fd, code, c):
                self.assertEqual((c.bRequestType, c.bRequest, c.wValue), (0xA0, 6, 0x2900))
                s.ctypes.memmove(c.data, bytes((9, 0x29, 4, low, 0)), 5)
            self.device("1-1.2", busnum="1", devnum="5")
            with mock.patch.object(s.os, "open", return_value=9), mock.patch.object(s.os, "close"), mock.patch.object(s.fcntl, "ioctl", ioctl):
                self.assertEqual(REAL_HUB_CAN_SWITCH("1-1.2"), individual)


class PoweredHubWatchdog(Hub):
    """The watchdog, when A and B are on a hub with its own power supply."""

    def setUp(self):
        super().setUp()
        self.now, self.alerts, self.cycled = 1e9, [], []
        for name, new in {"radio_lock": lambda wait: True, "wd_conf": lambda: dict(s.WATCHDOG_DEFAULTS), "_svc_state": lambda u: "active",
                          "_page_cards": dict, "switchable_hubs": list, "usb_network_in_use": lambda: False, "drones_installed": lambda: False,
                          "gps_installed": lambda: False, "PAGE_SETTINGS": os.path.join(self.dir, "none.json"),
                          "pi_health": lambda: {"throttled": "0x0", "temp_c": 40},
                          "wd_alert": lambda c, title, text, urgent=False: self.alerts.append(text),
                          "usb_power_cycle": lambda c, ports: self.cycled.append(ports) or "USB power off 20 s"}.items():
            p = mock.patch.object(s, name, new)
            p.start()
            self.addCleanup(p.stop)
        for p in (mock.patch.object(s.os, "geteuid", return_value=0), mock.patch.object(s.time, "time", side_effect=lambda: self.now)):
            p.start()
            self.addCleanup(p.stop)
        self.minutes(1)

    def minutes(self, n):
        for _ in range(n):
            self.now += 60
            s.watchdog()

    def drop(self, at, dead=False):
        serial = self.on_hub.pop(at) if dead else self.on_hub[at]
        shutil.rmtree(os.path.join(self.usb, "1-1.%d%s" % (self.port, at)))
        return serial

    def own(self, value):
        s.save_settings({"hubs": {"045b:0209": {"own": value}}})

    def test_only_the_dropped_radios_socket_is_reset(self):
        self.drop(".2")
        self.minutes(3)
        self.assertEqual((self.cycled, self.restarted, self.powered), ([], ["ais-catcher"], []))
        self.assertEqual((self.socket_switch("1-1.2.2"), len(self.radios())), ("0", 2))
        self.assertIn("it's back", next(text for ev, text in self.events if ev == "RESET"))

    def test_a_radio_that_stays_dead_gets_three_resets_and_one_alert(self):
        self.drop(".2", dead=True)
        self.minutes(120)
        self.assertEqual(([ev for ev, _ in self.events].count("RESET"), self.cycled, self.restarted), (3, [], []))
        self.assertEqual(len(self.alerts), 2)                          # dropped, then what to do about it
        self.assertIn("press Power off under Pi USB power", self.alerts[1])
        self.assertEqual(self.socket_switch("1-1.2.2"), "0")          # left on

    def test_a_hub_that_cannot_switch_single_sockets_is_left_alone(self):
        self.can = False
        self.drop(".2", dead=True)
        self.minutes(60)
        self.assertEqual((self.cycled, self.restarted, len(self.alerts)), ([], [], 2))
        self.assertIn("still gone. It's on a hub", self.alerts[1])

    def test_with_the_box_unticked_usb_power_is_switched_as_before(self):
        self.own(False)
        self.drop(".2", dead=True)
        self.minutes(60)
        self.assertEqual(len(self.cycled), 3)
        self.assertNotIn("RESET", [ev for ev, _ in self.events])

    def test_the_box_wins_over_what_the_hub_says(self):
        self.device("1-1.2", bmAttributes="80")
        self.assertEqual(s.powered_hubs(), set())
        self.own(True)
        self.assertEqual(s.powered_hubs(), {2})

    def test_a_radio_straight_on_the_pi_gets_its_own_port_first_then_the_power(self):
        self.plugged = {4: "B"}
        self.drop(".2", dead=True)
        self.radio(4, "B")
        self.minutes(1)
        self.plugged = {}
        shutil.rmtree(os.path.join(self.usb, "1-1.4"))
        self.minutes(60)
        self.assertEqual(([ev for ev, _ in self.events].count("RESET"), len(self.cycled)), (1, 2))

    def test_when_the_whole_hub_is_gone_usb_power_is_switched(self):
        self.remove_hub()
        self.minutes(5)
        self.assertEqual(len(self.cycled), 1)

    def test_something_else_in_that_socket_is_never_switched_off(self):
        self.drop(".2", dead=True)
        self.device("1-1.2.2", idVendor="1546", idProduct="01a7", bDeviceClass="02")
        self.minutes(30)
        self.assertEqual((self.cycled, [ev for ev, _ in self.events].count("RESET")), ([], 0))


# Only its own tests, not the ones it would inherit from Hub.
for _name in [n for n in dir(Hub) if n.startswith("test_")]:
    setattr(PoweredHubWatchdog, _name, None)


class Space(unittest.TestCase):
    """Free space on the card and for the logs."""

    def on(self, card, logs, same=False):
        """card and logs: (MB in all, MB free)."""
        disk = lambda mb: mock.Mock(f_frsize=1000, f_blocks=mb[0] * 1000, f_bavail=mb[1] * 1000)
        return mock.patch.multiple(s.os, statvfs=lambda p: disk(logs if p == s.LOG_DIR else card),
                                   stat=lambda p: mock.Mock(st_dev=2 if p == s.LOG_DIR and not same else 1))

    def test_journal_limit_fits_the_log_space(self):
        for mb, want in ((50, 16), (59000, 200), (10, 8), (300, 100)):
            with self.on((59000, 50000), (mb, 0)):
                self.assertEqual(s.journal_limit(), want)

    def test_warnings(self):
        with self.on((59000, 50000), (50, 44)):
            self.assertEqual(s.space_warnings(), [])
        with self.on((59000, 50000), (50, 0)):
            self.assertIn("0 MB free of 50 MB", s.space_warnings()[0])
        with self.on((59000, 500), (59000, 500), same=True):        # the logs are on the card: say it once
            self.assertEqual(len(s.space_warnings()), 1)
            self.assertIn("0.5 GB free of 59 GB", s.space_warnings()[0])

    def test_setup_writes_the_limit(self):
        wrote = {}

        class File(io.StringIO):
            def close(self):
                wrote[self.path] = self.getvalue()

        def fake_open(path, mode="r", **_):
            if "w" not in mode:
                raise OSError
            f = File()
            f.path = path
            return f
        with self.on((59000, 50000), (50, 0)), mock.patch("builtins.open", fake_open), mock.patch("builtins.print"), \
                mock.patch.multiple(s.os, geteuid=lambda: 0, makedirs=mock.DEFAULT, chmod=mock.DEFAULT), \
                mock.patch.object(s.os.path, "exists", return_value=True), mock.patch.object(s.shutil, "which", return_value="x"), \
                mock.patch.multiple(s, drones_installed=lambda: False, gps_installed=lambda: False), mock.patch.object(s.subprocess, "run") as run:
            s.setup()
        self.assertEqual(wrote[s.JOURNAL_CONF], "[Journal]\nStorage=persistent\nSystemMaxUse=16M\n")
        self.assertIn(["journalctl", "--rotate"], [c.args[0] for c in run.call_args_list])


class UsbNetwork(UsbBench):
    """The watchdog must not cut the Pi off by switching USB power."""

    def adapters(self, model, *found):
        """Is a USB adapter in use? found is (device path under /sys/devices, interface flags)."""
        nets = {"/sys/class/net/n%d" % i: x for i, x in enumerate(found)}
        with mock.patch.object(s, "_model", return_value=model), mock.patch.object(s.glob, "glob", lambda p: list(nets)), \
                mock.patch.object(s.os.path, "realpath", lambda p: "/sys/devices/" + nets[p][0] + "/net/" + os.path.basename(p)), \
                mock.patch.object(s, "read", lambda p: nets[os.path.dirname(p)][1]):
            return s.usb_network_in_use()

    def test_what_counts(self):
        usb = "platform/soc/usb1/1-1/"
        for model, found, want in (
                (PI4, [("platform/scb/fd580000.ethernet", "0x1003"), ("virtual", "0x9")], False),       # built in, and lo
                (PI4, [(usb + "1-1.3/1-1.3:1.0", "0x1003")], True),
                (PI4, [(usb + "1-1.2/1-1.2.1/1-1.2.1:1.0", "0x1003")], True),                         # on a hub
                (PI4, [(usb + "1-1.3/1-1.3:1.0", "0x1002")], False),                                  # turned off
                (PI4, [(usb + "1-1.3/1-1.3:1.0", "")], True),                                         # can't tell
                (PI4, [("platform/soc/fe980000.usb/gadget.0", "0x1003")], False),
                (PI2, [(usb + "1-1.1/1-1.1:1.0", "0x1003")], False),                                  # a Pi 2's own port
                (PI2, [(usb + "1-1.1/1-1.1:1.0", "0x1003"), (usb + "1-1.4/1-1.4:1.0", "0x1003")], True),
                (PI3, [(usb + "1-1.1/1-1.1.1/1-1.1.1:1.0", "0x1003")], False),                        # a Pi 3 B+'s own port
                (PI3, [(usb + "1-1.1/1-1.1.2/1-1.1.2:1.0", "0x1003")], True)):
            with self.subTest(model=model, found=found):
                self.assertEqual(self.adapters(model, *found), want)

    def test_watchdog_gives_up_instead_of_switching_power(self):
        shutil.rmtree(os.path.join(self.usb, "1-1.2"))
        for adapter, cycles in ((True, 0), (False, 1)):
            with self.subTest(adapter):
                self.events.clear()
                if os.path.exists(s.WATCHDOG_STATE):
                    os.unlink(s.WATCHDOG_STATE)
                with mock.patch.object(s, "radio_lock", lambda wait: True), mock.patch.object(s.os, "geteuid", return_value=0), \
                        mock.patch.object(s, "wd_conf", lambda: dict(s.WATCHDOG_DEFAULTS)), mock.patch.object(s, "_svc_state", lambda u: "active"), \
                        mock.patch.object(s, "_page_cards", dict), mock.patch.object(s, "wd_alert"), mock.patch.object(s, "usb_storage_in_use", lambda: False), \
                        mock.patch.object(s, "pi_health", lambda: {"throttled": "0x0", "temp_c": 40}), \
                        mock.patch.object(s, "usb_network_in_use", lambda: adapter, create=True), mock.patch.object(s, "usb_power_cycle", return_value="off") as cycle:
                    for _ in range(5):
                        s.watchdog()
                self.assertEqual(cycle.call_count, cycles)
                self.assertEqual([e for e, _ in self.events].count("GAVE UP"), int(adapter))
                self.assertEqual(s._load_json(s.WATCHDOG_STATUS)["gave_up"], adapter)


class Alerts(unittest.TestCase):
    """watch_trouble(): every radio gets phone alerts, not only 1090."""
    RADIOS = {"dump1090-fa": 30, "ais-catcher": 180, "dump978-fa": 1440, "skyharbor-aprs": 360}

    def setUp(self):
        self.st, self.said, self.state, self.enabled = {}, [], "active", True
        self.now, self.restarts, self.boot = 100000.0, 0, "one"
        for name, new in (("_svc_state", lambda u: self.state), ("_svc_enabled", lambda u: self.enabled),
                          ("_svc_restarts", lambda u: self.restarts), ("_boot_id", lambda: self.boot)):
            p = mock.patch.object(s, name, new)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(s.time, "monotonic", lambda: self.now)
        p.start()
        self.addCleanup(p.stop)

    def check(self, unit, age, times=1, conf=(), plugged=True):
        d = {"serial": "S", "name": "R", "band": "b", "service": unit}
        for _ in range(times):
            self.now += 60
            s.watch_trouble(self.st, dict(s.WATCHDOG_DEFAULTS, **dict(conf)), d, {"S": {"pending": None}} if plugged else {},
                            {"S": {"last_age": age}}, lambda ev, *a: self.said.append(ev), lambda text: self.said.append("OK"))
        said, self.said = self.said, []
        return said

    def test_every_radio_that_goes_quiet(self):
        for unit, minutes in self.RADIOS.items():
            with self.subTest(unit):
                self.st = {}
                self.assertEqual(self.check(unit, minutes * 60 - 1), [])
                self.assertEqual(self.check(unit, minutes * 60, 5), ["QUIET"])           # once
                self.assertEqual(self.check(unit, None), [])                            # the page restarted: no news
                self.assertEqual(self.check(unit, 5, 3), ["OK"])

    def test_every_radio_whose_program_stops(self):
        for unit in self.RADIOS:
            with self.subTest(unit):
                self.st, self.state = {}, "failed"
                self.assertEqual(self.check(unit, 5, 2), [])                            # a restart gets time to work
                self.assertEqual(self.check(unit, 5, 5), ["STOPPED"])
                self.state = "active"
                self.assertEqual(self.check(unit, 5, 3), ["OK"])

    def test_time_away_is_not_silence(self):
        for unit, minutes in self.RADIOS.items():
            with self.subTest(unit):
                self.st = {}
                self.check(unit, 5, 3)
                self.check(unit, 9999999, 240, plugged=False)
                self.assertEqual(self.check(unit, 9999999, minutes - 2), [])            # back, and nothing heard yet
                self.assertEqual(self.check(unit, 9999999, 5), ["QUIET"])               # by now it should have

    def test_time_with_the_program_down_is_not_silence(self):
        self.check("ais-catcher", 5, 3)
        self.state = "failed"
        self.assertEqual(self.check("ais-catcher", 9999999, 300), ["STOPPED"])
        self.state = "active"
        self.assertEqual(self.check("ais-catcher", 9999999, 170), ["OK"])

    def test_an_unplugged_silent_radio_still_says_when_it_hears_again(self):
        self.assertEqual(self.check("ais-catcher", 180 * 60, 2), ["QUIET"])
        self.check("ais-catcher", 9999999, 5, plugged=False)
        self.assertEqual(self.check("ais-catcher", 5, 2), ["OK"])

    def test_a_program_that_keeps_crashing(self):
        said = []
        for i in range(9):                                    # systemd starts it again every time
            self.state = ("failed", "activating", "active")[i % 3]
            self.restarts += 1
            said += self.check("ais-catcher", 5)
        self.assertEqual(said, ["STOPPED"])
        self.state = "active"
        self.assertEqual(self.check("ais-catcher", 5, 10), [])                          # not yet
        self.assertEqual(self.check("ais-catcher", 5, 10), ["OK"])

    def test_one_crash_or_old_ones_do_not_count(self):
        self.restarts = 50                                    # from before the first check
        self.assertEqual(self.check("ais-catcher", 5, 3), [])
        for _ in range(5):
            self.restarts += 1
            self.assertEqual(self.check("ais-catcher", 5, 20), [])
        self.restarts = 0                                     # restarted by hand
        self.assertEqual(self.check("ais-catcher", 5, 3), [])

    def test_silent_since_the_page_started(self):
        for unit, minutes in self.RADIOS.items():
            with self.subTest(unit):
                self.st = {}
                self.assertEqual(self.check(unit, None, minutes * 2), [])               # has never heard anything
                self.check(unit, 5)
                self.st = json.loads(json.dumps(self.st))                               # kept on disk
                self.assertEqual(self.check(unit, None, minutes - 1), [])
                self.assertEqual(self.check(unit, None, 5), ["QUIET"])
                self.assertEqual(self.check(unit, 5), ["OK"])

    def test_a_reboot_starts_the_clock_again(self):
        self.check("ais-catcher", 5)
        self.check("ais-catcher", None, 100)
        self.boot, self.now = "two", 120.0
        self.assertEqual(self.check("ais-catcher", None, 178), [])
        self.assertEqual(self.check("ais-catcher", None, 5), ["QUIET"])

    def test_no_alert(self):
        self.assertEqual(self.check("dump978-fa", None, 9), [])                         # never heard anything
        self.assertEqual(self.check("ais-catcher", 99999999, 9, {"QUIET_ALERT_MINUTES_AIS": "0"}), [])
        self.assertEqual(self.check("ais-catcher", 99999999, 9, plugged=False), [])     # that has its own alert
        self.enabled = False
        self.assertEqual(self.check("ais-catcher", 99999999, 9), [])


class Esptool(unittest.TestCase):
    """--setup-drones brings its own esptool, because Bookworm has no package for it."""

    def install(self, fails=(), works=True):
        """Run install_esptool() on a Pi where commands holding one of the words in fails go wrong."""
        ran, bad = [], list(fails)

        def run(cmd, **_):
            ran.append(cmd)
            if cmd[1:] == ["version"]:
                done = works and any("esptool==" + s.ESPTOOL_VERSION in c for c in ran)
                return subprocess.CompletedProcess(cmd, 0 if done else 1, "esptool.py v%s\n%s\n" % ((s.ESPTOOL_VERSION,) * 2), "")
            word = next((w for w in bad if w in cmd), None)
            if word:
                bad.remove(word)
            return subprocess.CompletedProcess(cmd, int(bool(word)), "", "")
        with mock.patch.object(s.subprocess, "run", run):
            s.install_esptool()
        return ran

    def test_never_asks_for_the_system_package(self):
        ran = self.install()
        self.assertFalse([c for c in ran if c[0] == "apt-get" and "esptool" in c])
        self.assertTrue([c for c in ran if c[0] == s.ESPTOOL_DIR + "/bin/pip"])

    def test_an_old_package_list_is_refreshed(self):
        self.assertIn(["apt-get", "update"], self.install(["python3-venv"]))

    def test_a_failure_says_what_went_wrong(self):
        for fails, works, words in ((["--prefer-binary"], True, "Couldn't download esptool"), (["python3-venv"] * 2, True, "Couldn't install python3-venv"),
                                    ([], False, "doesn't run")):
            with self.assertRaises(SystemExit) as e:
                self.install(fails, works)
            self.assertIn(words, str(e.exception))


class PhoneAlerts(unittest.TestCase):
    """Sending alerts, the test button, and setting up a phone with a code."""
    CONF = "# my notes\nENABLED=1\nNTFY_SERVER=%s\nNTFY_TOPIC=%s\nNTFY_TOKEN=\n"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.got, self.answer = tmp.name, [], 200
        test = self

        class Ntfy(s.BaseHTTPRequestHandler):
            def do_POST(self):
                test.got.append((self.path, self.headers["Title"], self.rfile.read(int(self.headers["Content-Length"])).decode()))
                self.send_response(test.answer)
                self.end_headers()

            def log_message(self, *a):
                pass
        server = s.ThreadingHTTPServer(("127.0.0.1", 0), Ntfy)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.server = "http://127.0.0.1:%d" % server.server_port
        self.conf("secret-topic")
        for name, new in {"WATCHDOG_CONF": self.path("wd.conf"), "ALERT_FILE": self.path("last.json"), "PHONE_FILE": self.path("phone.json"),
                          "WATCHDOG_STATUS": self.path("status.json"), "WATCHDOG_DIR": tmp.name, "RESTART_DIR": tmp.name, "restart_ready": lambda: True,
                          "_alert": {"requested": 0.0}, "_phone": {"code": "", "wrong": 0}}.items():
            p = mock.patch.object(s, name, new)
            p.start()
            self.addCleanup(p.stop)

    def path(self, name):
        return os.path.join(self.dir, name)

    def conf(self, topic):
        with open(self.path("wd.conf"), "w") as f:
            f.write(self.CONF % (self.server, topic))

    def test_test_button(self):
        self.assertEqual(s.request_test()[0], 200)
        self.assertTrue(os.path.exists(self.path(s.TEST_REQUEST)) and s.test_busy())
        self.assertEqual(s.request_test()[0], 429)
        s.send_test_alert()
        self.assertEqual((self.got[0][0], s.test_busy()), ("/secret-topic", False))
        self.assertIn("Test", self.got[0][1])
        self.assertEqual((s.last_alert()["ok"], s.last_alert()["test"]), (True, True))

    def settings(self, page=None, own=None):
        for name, data in (("PAGE_SETTINGS", page), ("SETTINGS_FILE", own)):
            p = mock.patch.object(s, name, self.path(name + ".json"))
            p.start()
            self.addCleanup(p.stop)
            if data is not None:
                with open(self.path(name + ".json"), "w") as f:
                    json.dump(data, f)

    def test_the_sites_name_is_in_the_alert(self):
        # The watchdog runs as root and has other settings of its own, so it must read the page's.
        for site, title in (("Home", "Home Sky Harbor: Test"), ("", "Sky Harbor: Test"), (None, "Sky Harbor: Test"),
                            ("Gold Mountain", "Gold Mountain Sky Harbor: Test"), ("Home Sky Harbor", "Home Sky Harbor: Test"),
                            ("SkyHarbor", "Sky Harbor: Test"), ("Home\r\nPriority: max", "Home Priority: max Sky Harbor: Test")):
            with self.subTest(site=site):
                self.settings(page={"site": site}, own={"site": "wrong"})
                s.send_test_alert()
                self.assertEqual((self.got[-1][1], s.last_alert()["ok"]), (title, True))
        self.settings(page={"site": "Caf\u00e9 \U0001f3e0 \u5c71"})
        s.send_test_alert()
        self.assertEqual(self.got[-1][1].encode("latin-1").decode(), "Caf\u00e9 \U0001f3e0 \u5c71 Sky Harbor: Test")

    def test_saving_the_sites_name(self):
        self.settings(own={"auto_update": True})
        self.assertEqual((s.page_name(), s.full_name()), ("SkyHarbor", "Sky Harbor"))
        self.assertEqual(s.save_site("  My   site sky harbor ")[0], 200)
        self.assertEqual((s.page_name(), s.load_settings()), ("My site Sky Harbor", {"auto_update": True, "site": "My site"}))
        self.assertEqual((s.save_site("x" * 99)[0], len(s.site_name())), (200, s.SITE_MAX))
        self.assertEqual(s.save_site(["x"])[0], 400)
        s.save_site("Home")
        self.assertEqual(s.phone_request({"code": s.start_phone_setup()})[1]["name"], "Home Sky Harbor")
        s.save_site("")
        self.assertEqual(s.page_name(), "SkyHarbor")

    def test_why_an_alert_was_not_sent(self):
        self.answer = 429
        s.send_test_alert()
        self.assertEqual((s.last_alert()["ok"], s.last_alert()["why"]), (False, "ntfy refused it (error 429)"))
        self.server = "http://127.0.0.1:1"
        self.conf("secret-topic")
        s.send_test_alert()
        self.assertEqual(s.last_alert()["why"], "the Pi couldn't reach ntfy")
        self.conf("")
        s.send_test_alert()
        self.assertEqual(s.last_alert()["why"], "phone alerts aren't set up")

    def test_adding_a_phone_keeps_the_topic(self):
        code = s.start_phone_setup()
        self.assertEqual(s.wd_conf()["NTFY_TOPIC"], "secret-topic")
        status, r = s.phone_request({"code": " %s " % code.lower()})
        self.assertEqual((status, r["topic"], r["server"]), (200, "secret-topic", self.server))
        self.assertEqual(os.stat(self.path("phone.json")).st_mode & 0o777, 0o600)

    def test_a_new_topic_is_picked_and_the_other_settings_stay(self):
        self.conf("")
        s.start_phone_setup()
        first = s.wd_conf()["NTFY_TOPIC"]
        self.assertRegex(first, r"^skyharbor-[a-z0-9]{16}$")
        with open(self.path("wd.conf")) as f:
            self.assertEqual(f.read(), self.CONF % (self.server, first))
        self.assertEqual(os.stat(self.path("wd.conf")).st_mode & 0o777, 0o600)
        self.conf("")
        s.start_phone_setup()
        self.assertNotEqual(s.wd_conf()["NTFY_TOPIC"], first)

    def test_no_code_no_topic(self):
        self.assertEqual(s.phone_request({"code": ""})[0], 410)                # nobody asked for a code
        code = s.start_phone_setup()
        for bad in ("", None, "WRONG2", code[:-1], ["x"], "\u00e9"):
            for action in ("open", "test", "result"):
                status, r = s.phone_request({"code": bad, "action": action})
                self.assertEqual(status, 403)
                self.assertNotIn("secret-topic", json.dumps(r))
        self.assertFalse(os.path.exists(self.path(s.TEST_REQUEST)))
        for _ in range(s.PHONE_TRIES):
            s.phone_request({"code": "WRONG2"})
        self.assertEqual(s.phone_request({"code": code})[0], 410)              # too many guesses
        code = s.start_phone_setup()
        self.assertEqual(s.phone_request({"code": code})[0], 200)              # a new code starts again
        now = time.monotonic()
        with mock.patch.object(s.time, "monotonic", lambda: now + s.PHONE_MINUTES * 60 + 1):
            self.assertEqual(s.phone_request({"code": code})[0], 410)

    def test_the_status_page_never_gets_the_topic(self):
        s.start_phone_setup()
        s.send_test_alert()
        with open(self.path("status.json"), "w") as f:
            json.dump({"alerts": True, "enabled": True, "last_run": time.time()}, f)
        self.assertNotIn("secret-topic", json.dumps([s.alerts_data(), s.watchdog_info(), s.last_alert()]))

    def test_qr_code(self):
        rows = s.qr_code("http://192.168.1.50:8095/phone?code=AB2CD3")       # compared with other QR programs and read by a scanner
        self.assertEqual(hashlib.sha256("".join("01"[bool(v)] for r in rows for v in r).encode()).hexdigest(),
                         "3ab7c70667241ca3adbcaac17206c5f70d9035d7e3e63248ac06c0473dfe0296")
        lines = [re.sub(r"\x1b\[[0-9;]*m", "", x) for x in s.qr_lines("x")]
        self.assertEqual((len(lines), {len(x) for x in lines}), (21, {41}))    # fits an 80 x 24 terminal
        with self.assertRaises(ValueError):
            s.qr_code("x" * 79)

    def test_what_the_alerts_section_says(self):
        def card(name, serial, unit, **more):
            return dict({"name": name, "serial": serial, "service": unit, "port_off": False, "power_off": False, "usb_port": "1-1.1", "last_age": 5}, **more)
        cards = [card("ok", "1", "dump1090-fa"), card("new", "2", "dump978-fa", last_age=None), card("off", "3", "ais-catcher", port_off=True, usb_port=None),
                 card("gone", "4", "ais-catcher", usb_port=None), card("quiet", "5", "ais-catcher"), card("crash", "6", "ais-catcher")]
        with open(self.path("status.json"), "w") as f:
            json.dump({"alerts": True, "enabled": True, "last_run": time.time(), "missing": ["4"], "heard": ["1", "5"],
                       "quiet": {"dump1090-fa": 30, "ais-catcher": 180, "dump978-fa": 1440},
                       "trouble": {"5": {"told": "quiet", "at": 7}, "6": {"told": "stopped", "at": 8}}}, f)
        with mock.patch.object(s, "status", lambda: {"dongles": cards, "drones": {"state": "green"}}), mock.patch.object(s, "drone_is_off", lambda: False):
            a = s.alerts_data()
        self.assertEqual({r["name"]: (r["state"], r["at"]) for r in a["radios"]}, {
            "ok": ("ok", None), "new": ("wait", None), "off": ("off", None), "gone": ("bad", None), "quiet": ("bad", 7), "crash": ("bad", 8), "Drones": ("ok", None)})
        self.assertEqual((a["on"], a["running"], a["radios"][0]["quiet"]), (True, True, 30))


class DroneAlerts(unittest.TestCase):
    def check(self, card, times=1, off=False):
        said = []
        with mock.patch.object(s, "drone_is_off", lambda: off), mock.patch.object(s, "DRONE_PAUSE", "/nowhere/at-all"):
            for _ in range(times):
                s.watch_drone(self.st, card, lambda ev, title, text, urgent: said.append(text), lambda text: said.append("OK"))
        return said

    def test_drone_receiver(self):
        good, gone, mute = {"state": "green", "boards": ["1-1.4"]}, {"state": "red", "boards": []}, {"state": "amber", "boards": ["1-1.4"]}
        self.st = {}
        self.assertEqual(self.check(mute, 9), [])                              # never set up
        self.assertEqual(self.check(good, 9), [])                              # hearing nothing is normal
        self.assertEqual(self.check(gone, 2), [])
        self.assertEqual(self.check(gone, 5), ["The drone receiver is gone from USB"])
        self.assertEqual(self.check(good, 3), ["OK"])
        self.assertEqual(self.check(gone, 9, off=True), [])                    # turned off on purpose
        self.assertEqual(self.check(mute, 5), ["The drone receiver is plugged in, but isn't sending anything"])
        self.check(None)                                                       # removed
        self.assertNotIn("drone", self.st)


class InstallerAlerts(unittest.TestCase):
    """Running the installer again must not turn phone alerts off."""

    def test_topic(self):
        with open(os.path.join(os.path.dirname(os.path.abspath(s.__file__)), "install.sh")) as f:
            text = f.read()
        part = re.search(r"^# Only fill in a topic.*?^fi$", text, re.M | re.S).group(0)
        for before, answer, after in (("mine", "", "mine"), ("mine", "older", "mine"), ("", "older", "older"), ("", "", "")):
            with tempfile.NamedTemporaryFile("w+", suffix=".conf") as f:
                f.write("ENABLED=1\nNTFY_TOPIC=%s\n" % before)
                f.flush()
                subprocess.run(["bash", "-euc", part.replace("/etc/skyharbor-watchdog.conf", f.name)], env=dict(os.environ, NTFY_TOPIC=answer), check=True)
                with open(f.name) as g:
                    self.assertEqual(g.read(), "ENABLED=1\nNTFY_TOPIC=%s\n" % after)


class ProtectedPorts(unittest.TestCase):
    def test_drive_and_network(self):
        paths = {"/sys/block/sda": "/sys/devices/x/usb2/2-1/2-1:1.0/host0/block/sda",
                 "/sys/class/net/wlan1": "/sys/devices/x/usb1/1-1/1-1.3/1-1.3.2/1-1.3.2:1.0/net/wlan1",
                 "/sys/class/net/eth0": "/sys/devices/platform/scb/fd580000.ethernet/net/eth0"}
        with mock.patch.object(s, "_model", return_value=PI4), \
                mock.patch.object(s.glob, "glob", lambda g: [p for p in paths if p.startswith(g[:-1])]), \
                mock.patch.object(s.os.path, "realpath", paths.get):
            self.assertEqual([bool(s.port_protected(n)) for n in (1, 2, 3, 4)], [True, False, True, False])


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

    def test_the_map_page_keeps_clear_of_the_drawing_codes_names(self):
        """They share one scope, so a function in the page would silently replace CommsUnit's of the same name."""
        names = lambda text: re.findall(r"^(?:async )?(?:function|const|let|var|class)\s+([A-Za-z_$][\w$]*)", text, re.M)
        drawing = []
        for n in ("mapdraw.js", "aircraft.js"):
            with open(os.path.join(self.ROOT, "symbols", n), encoding="utf-8") as f:
                drawing += names(f.read())
        self.assertIn("customSym", drawing)
        self.assertIn("render", names(s.MAP_PAGE))
        self.assertEqual(set(drawing) & set(names(s.MAP_PAGE) + names(s.BAR_JS)), set())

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


class HostNames(unittest.TestCase):
    """Only names from the home network are accepted, so a web site can't use the pages (DNS rebinding)."""

    def allowed(self, header, files=None):
        with mock.patch.object(s, "read", lambda p: (files or {}).get(p, "")), \
                mock.patch.object(s.socket, "gethostname", return_value="MyPi"):
            return s.host_allowed(header)

    def test_everyday_addresses_work(self):
        for h in ("192.168.1.20:8095", "192.168.1.20", "127.0.0.1:8095", "[fe80::1]:8095", "[::1]", "localhost:8095",
                  "raspberrypi:8095", "raspberrypi.local:8095", "RaspberryPi.Local.", "pi.lan", "pi.home.arpa",
                  "pi.tail1234.ts.net:8095", None, ""):
            with self.subTest(h):
                self.assertTrue(self.allowed(h))

    def test_web_sites_are_refused(self):
        for h in ("evil.example:8095", "mypi.evil.example", "192.168.1.20.evil.example", "local.evil.example",
                  "evil.example.", "evillan.com"):
            with self.subTest(h):
                self.assertFalse(self.allowed(h))

    def test_the_pi_in_the_routers_domain(self):
        files = {"/etc/resolv.conf": "nameserver 192.168.178.1\nsearch fritz.box\n"}
        self.assertTrue(self.allowed("mypi.fritz.box:8095", files))
        self.assertFalse(self.allowed("other.fritz.box:8095", files))
        self.assertFalse(self.allowed("mypi.evil.example", files))

    def test_names_added_by_the_owner(self):
        files = {s.HOSTS_FILE: "# mine\nRadar.example.org   # proxy\n"}
        self.assertTrue(self.allowed("radar.example.org", files))
        self.assertFalse(self.allowed("example.org", files))

    def test_the_server_refuses_before_doing_anything(self):
        server = s.ThreadingHTTPServer(("127.0.0.1", 0), s.Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def ask(method, path, host):
            c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            self.addCleanup(c.close)
            c.request(method, path, body="{}" if method == "POST" else None,
                      headers={"Host": host, "Origin": "http://" + host, "X-SkyHarbor": "restart"})
            r = c.getresponse()
            return r.status, r.read().decode()
        with mock.patch.object(s, "request_restart", return_value=(200, "ok")) as restart:
            self.assertEqual(ask("POST", "/restart", "evil.example:8095")[0], 403)
            restart.assert_not_called()
            self.assertEqual(ask("POST", "/restart", "127.0.0.1:8095")[0], 200)
            restart.assert_called_once()
        code, body = ask("GET", "/map.json", "evil.example:8095")
        self.assertEqual(code, 403)
        self.assertIn(s.HOSTS_FILE, body)       # says how to allow it
        self.assertEqual(ask("GET", "/logo.svg", "raspberrypi.local:8095")[0], 200)


class Installer(unittest.TestCase):
    """What running the installer again does to a Pi that's already set up."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.dongles, self.adsbx = os.path.join(tmp.name, "dongles.json"), os.path.join(tmp.name, "adsbexchange")
        self.usb = []
        for name, new in (("DONGLES_FILE", self.dongles), ("ADSBX_CONF", self.adsbx),
                          ("usb_list", lambda: [{"eff": x} for x in self.usb])):
            p = mock.patch.object(s, name, new)
            p.start()
            self.addCleanup(p.stop)

    def radios(self, before, jobs):
        if before is not None:
            with open(self.dongles, "w") as f:
                f.write(before if isinstance(before, str) else json.dumps(before))
        s.set_radios(jobs)
        with open(self.dongles) as f:
            return json.load(f)

    def test_first_install(self):
        self.assertEqual([d["service"] for d in self.radios(None, ["1090", "ais"])], ["dump1090-fa", "ais-catcher"])

    def test_radios_added_later_stay(self):
        every = [dict(j["entry"]) for j in s.JOBS]
        self.assertEqual(self.radios(every, ["1090", "ais"]), every)

    def test_a_radio_an_older_installer_dropped_comes_back(self):
        self.usb = ["00001090", "00000978", "SKY00001"]
        two = [dict(s.JOBS[0]["entry"]), dict(s.JOBS[2]["entry"])]
        self.assertEqual([d["service"] for d in self.radios(two, ["1090", "ais"])],
                         ["dump1090-fa", "ais-catcher", "dump978-fa"])

    def test_changed_settings_stay_but_the_serial_is_the_one_just_written(self):
        mine = dict(s.JOBS[0]["entry"], quiet_after=99, serial="SKY00001")
        got = self.radios([mine], ["1090"])
        self.assertEqual((got[0]["quiet_after"], got[0]["serial"]), (99, "00001090"))

    def test_a_radio_turned_down_goes(self):
        every = [dict(j["entry"]) for j in s.JOBS]
        self.assertEqual([d["service"] for d in self.radios(every, ["1090"])],
                         ["dump1090-fa", "dump978-fa", s.APRS_SERVICE])

    def test_damaged_list_is_replaced(self):
        for bad in ("{oops", "null", '[1, "x", {}]'):
            with self.subTest(bad):
                self.assertEqual([d["service"] for d in self.radios(bad, ["1090"])], ["dump1090-fa"])

    ADSBX = 'INPUT="127.0.0.1:30005"\nUSER="My-Pi"\n\nLATITUDE="47.5"\nLONGITUDE="-122.5"\n\nALTITUDE="%s"\nPRIVACY=""\n'

    def adsbx_after(self, alt, *new):
        with open(self.adsbx, "w") as f:
            f.write(self.ADSBX % alt)
        changed = s.set_adsbx_location(*new)
        with open(self.adsbx) as f:
            return changed, f.read()

    def test_adsbx_gets_a_new_location_and_nothing_else_changes(self):
        changed, text = self.adsbx_after("350ft", "47.6272", "-122.6193", "400")
        self.assertTrue(changed)
        self.assertEqual(text, (self.ADSBX % "400ft").replace('"47.5"', '"47.6272"').replace('"-122.5"', '"-122.6193"'))

    def test_adsbx_same_location_is_left_alone(self):
        for alt in ("350ft", "106.68m", "106.68"):     # the same height, however it was typed
            with self.subTest(alt):
                self.assertEqual(self.adsbx_after(alt, "47.50", "-122.5", "350"), (False, self.ADSBX % alt))

    def test_adsbx_settings_it_does_not_know_are_not_touched(self):
        with open(self.adsbx, "w") as f:
            f.write("SOMETHING=1\n")
        with self.assertRaises(ValueError):
            s.set_adsbx_location("47.6", "-122.6", "350")
        with open(self.adsbx) as f:
            self.assertEqual(f.read(), "SOMETHING=1\n")

    @unittest.skipUnless(shutil.which("bash"), "needs bash")
    def test_answers_survive_quotes(self):
        with open(os.path.join(os.path.dirname(os.path.abspath(s.__file__)), "install.sh")) as f:
            save = re.search(r"^save_answers\(\) \{\n.*?^\}\n", f.read(), re.M | re.S).group(0)
        for name in ("O'Brien", 'a"b', "$(touch pwned)", "`id`", "back\\slash", "Zoë"):
            with self.subTest(name):
                r = subprocess.run(["bash", "-c", "set -u\n" + save + 'NAME=$1\nLAT=47.6\nSTATE=./answers\nsave_answers\n'
                                    'unset NAME LAT\n. ./answers\nprintf "%s|%s|%s" "$NAME" "$LAT" "$FR24_KEY"', "_", name],
                                   cwd=self.dir, capture_output=True, text=True)
                self.assertEqual((r.stdout, r.stderr), (name + "|47.6|", ""))
                self.assertEqual(os.stat(os.path.join(self.dir, "answers")).st_mode & 0o777, 0o600)
        self.assertNotIn("pwned", os.listdir(self.dir))


class Update(unittest.TestCase):
    """install_update(): the new version stays only if it comes up."""

    def update(self, new, running):
        with tempfile.TemporaryDirectory() as tmp:
            installed = os.path.join(tmp, "sdr_status.py")
            with open(installed, "w") as f:
                f.write("old")

            def urlopen(req, timeout=None):
                if isinstance(req, str):             # asking the page which version is running
                    return io.BytesIO(json.dumps({"version": running}).encode())
                return io.BytesIO(new.encode())
            with mock.patch.object(s, "INSTALLED_FILE", installed), mock.patch.object(s, "update_src", return_value="https://x/"), \
                    mock.patch.object(s.urllib.request, "urlopen", urlopen), mock.patch.object(s.time, "sleep"), \
                    mock.patch("builtins.print"), \
                    mock.patch.object(s.subprocess, "run", return_value=mock.Mock(returncode=0, stderr="")):
                try:
                    s.install_update()
                except SyntaxError:
                    pass
            with open(installed) as f:
                return f.read()

    def test_a_good_version_stays(self):
        new = 'VERSION = "99.0.0"\n'
        self.assertEqual(self.update(new, "99.0.0"), new)

    def test_the_old_one_comes_back_if_the_new_one_does_not_start(self):
        self.assertEqual(self.update('VERSION = "99.0.0"\n', s.VERSION), "old")

    def test_older_or_damaged_files_are_not_installed(self):
        self.assertEqual(self.update('VERSION = "1.0.0"\n', "1.0.0"), "old")
        self.assertEqual(self.update('VERSION = "99.0.0"\ndef (', "99.0.0"), "old")


class StaleData(unittest.TestCase):
    """aircraft.json is only believed while the decoder keeps writing it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.files = {"1090": os.path.join(tmp.name, "1090.json"), "UAT": os.path.join(tmp.name, "978.json")}
        self.dongles = [{"serial": "1", "name": "ADS-B", "band": "1090 MHz", "service": "dump1090-fa", "feed_port": 1,
                         "quiet_after": 30, "aircraft_json": self.files["1090"]},
                        {"serial": "2", "name": "UAT", "band": "978 MHz", "service": "dump978-fa", "feed_port": 2,
                         "quiet_after": 120, "aircraft_json": self.files["UAT"]}]
        for name, new in (("DONGLES", self.dongles), ("off_serials", lambda: set()), ("_no_list", {})):
            p = mock.patch.object(s, name, new)
            p.start()
            self.addCleanup(p.stop)

    def write(self, src, age, **extra):
        with open(self.files[src], "w") as f:
            json.dump(dict({"now": time.time() - age, "aircraft": [
                {"hex": "a1b2c3", "lat": 47.6, "lon": -122.6, "seen_pos": 0.5}, {"hex": "a1b2c4"}]}, **extra), f)

    def on_map(self):
        return [a["src"] for a in s.map_aircraft()]

    def test_an_hour_old_file_puts_nothing_on_the_map(self):
        self.write("1090", 3600)
        self.assertEqual(self.on_map(), [])

    def test_each_receiver_is_judged_on_its_own(self):
        for old, new in (("1090", "UAT"), ("UAT", "1090")):
            with self.subTest(old=old):
                self.write(old, 3600)
                self.write(new, 1)
                self.assertEqual(self.on_map(), [new])
                self.assertEqual({x["src"]: x["ok"] for x in s.map_sources()}, {old: False, new: True})

    def test_the_limit(self):
        self.write("1090", s.AIRCRAFT_STALE - 5)
        self.assertEqual(self.on_map(), ["1090"])
        self.write("1090", s.AIRCRAFT_STALE + 5)
        self.assertEqual(self.on_map(), [])

    def test_counts(self):
        self.write("1090", 1)
        self.assertEqual(s.aircraft_counts(self.files["1090"]), (2, 1))
        self.write("1090", 3600)
        self.assertIsNone(s.aircraft_counts(self.files["1090"]))
        self.assertIsNone(s.aircraft_counts("/nowhere/aircraft.json"))

    def test_old_aircraft_set_no_range_record(self):
        self.write("1090", 3600)
        self.assertEqual(s.range_targets(self.dongles[0]), {})
        self.write("1090", 1)
        self.assertEqual(list(s.range_targets(self.dongles[0])), ["a1b2c3"])

    def test_without_a_time_inside_the_files_own_time_counts(self):
        self.write("1090", 0, now=None)
        self.assertEqual(self.on_map(), ["1090"])
        os.utime(self.files["1090"], (time.time() - 3600,) * 2)
        self.assertEqual(self.on_map(), [])

    def test_clock_set_back(self):
        """The Pi's clock was wrong and has been corrected, and the decoder has stopped."""
        self.write("1090", -3600)
        self.assertEqual(self.on_map(), [])

    def test_ages_for_the_map(self):
        self.write("1090", 3600)
        got = {x["src"]: x for x in s.map_sources()}
        self.assertAlmostEqual(got["1090"]["age"], 3600, delta=2)
        self.assertEqual(got["UAT"], {"src": "UAT", "ok": True, "age": None})       # no file yet
        s._no_list[self.files["UAT"]] -= s.AIRCRAFT_STALE + 1
        self.assertEqual([x["ok"] for x in s.map_sources()], [False, False])        # and still none
        with mock.patch.object(s, "off_serials", lambda: {"2"}):                    # turned off on purpose
            self.assertEqual([x["src"] for x in s.map_sources()], ["1090"])

    def test_ships(self):
        ais = {"serial": "3", "band": "162 MHz", "service": "ais-catcher", "aircraft_json": None}
        with mock.patch.object(s, "DONGLES", [ais]), mock.patch.object(s, "map_ships", return_value=[]):
            for ago, want in ((2, (True, 2)), (60, (False, 60))):
                with mock.patch.dict(s._ships_cache, ok=time.monotonic() - ago):
                    self.assertEqual([(x["ok"], x["age"]) for x in s.map_sources()], [want])
            with mock.patch.dict(s._ships_cache, ok=None):
                self.assertEqual([(x["ok"], x["age"]) for x in s.map_sources()], [(False, None)])

    def cards(self):
        now = time.monotonic()
        q = {"1": collections.deque([now]), "2": collections.deque([now])}
        empty = {"1": collections.deque(), "2": collections.deque()}
        usb = {x: {"usb_port": "1-1." + x, "serial": x} for x in ("1", "2")}
        with mock.patch.object(s, "stamps", q), mock.patch.object(s, "up_stamps", empty), mock.patch.object(s, "down_stamps", empty), \
                mock.patch.object(s, "last_msg", {"1": now, "2": now}), mock.patch.object(s, "usb_dongles", return_value=usb), \
                mock.patch.object(s, "usb_list", return_value=[]), mock.patch.object(s, "service_state", return_value="active"):
            return s.status()["dongles"]

    def test_status_page_says_which_decoder_stopped(self):
        self.write("1090", 3600)
        self.write("UAT", 1)
        one, two = self.cards()
        self.assertEqual((one["state"], one["label"], one["not_updating"]), ("amber", "DECODER NOT UPDATING", True))
        self.assertNotIn("aircraft", one)
        self.assertEqual((two["state"], two["label"], two["not_updating"], two["aircraft"]), ("green", "RECEIVING", False, 2))

    def test_a_missing_list_is_not_receiving(self):
        """dump978-fa hears messages, but skyaware978 has stopped, so there's no aircraft list."""
        self.write("1090", 1)
        self.assertEqual([c["label"] for c in self.cards()], ["RECEIVING", "RECEIVING"])        # it may just be starting
        s._no_list[self.files["UAT"]] -= s.AIRCRAFT_STALE + 1
        one, two = self.cards()
        self.assertEqual((one["label"], two["label"], two["state"], two["not_updating"]), ("RECEIVING", "DECODER NOT UPDATING", "amber", True))
        self.write("UAT", 1)                        # back again, and the next gap gets its own grace period
        self.assertEqual(self.cards()[1]["label"], "RECEIVING")
        os.remove(self.files["UAT"])
        self.assertEqual(self.cards()[1]["label"], "RECEIVING")


class ClockSetBack(unittest.TestCase):
    """The Pi's clock is put back an hour. Nothing old may look new until it catches up."""
    AIS = {"serial": "3", "name": "AIS", "band": "162 MHz", "service": "ais-catcher", "feed_port": 3, "quiet_after": 180, "aircraft_json": None}

    def setUp(self):
        self.mono, self.wall, self.answers, self.asked = 5000.0, 1.8e9, True, 0
        self.age = 2

        def urlopen(url, timeout=None):
            self.asked += 1
            if not self.answers:
                raise OSError("stopped")
            return io.BytesIO(json.dumps({"dynamic": [[366000001, 47.6, -122.4, 1, 0, 0, 5, 0, 0, self.age]]}).encode())
        for p in (mock.patch.object(s, "DONGLES", [self.AIS]), mock.patch.object(s, "off_serials", lambda: set()),
                  mock.patch.object(s, "_ships_cache", {"t": None, "ok": None, "data": []}),
                  mock.patch.object(s, "last_msg", {"3": None}),
                  mock.patch.object(s.urllib.request, "urlopen", urlopen),
                  mock.patch.object(s.time, "time", side_effect=lambda: self.wall),
                  mock.patch.object(s.time, "monotonic", side_effect=lambda: self.mono)):
            p.start()
            self.addCleanup(p.stop)

    def later(self, seconds, clock=0):
        self.mono += seconds
        self.wall += seconds + clock

    def test_ships_keep_updating(self):
        s.map_ships()
        self.later(10, clock=-3600)
        self.age = 7
        self.assertEqual([v["age"] for v in s.map_ships()], [7])
        self.assertEqual(self.asked, 2)

    def test_the_map_still_notices_ais_catcher_stopping(self):
        s.map_ships()
        self.answers = False
        self.later(60, clock=-3600)
        self.assertEqual([(x["ok"], x["age"]) for x in s.map_sources()], [(False, 60)])

    def test_asked_at_most_every_5_seconds(self):
        for _ in range(3):
            s.map_ships()
            self.later(1)
        self.assertEqual(self.asked, 1)

    def test_ship_ages_go_on_counting_when_ais_catcher_stops(self):
        s.map_ships()
        self.answers = False
        self.later(100)
        self.assertEqual([v["age"] for v in s.map_ships()], [102])
        self.later(10)
        self.assertEqual([v["age"] for v in s.map_ships()], [112])      # counted once, not added up
        self.later(20)
        self.assertEqual(s.map_ships(), [])

    def test_a_silent_radio_is_told_apart_from_a_working_one(self):
        """AIS-catcher answers either way, so the map also gets the time of the last message."""
        self.assertEqual([(x["ok"], x["heard"]) for x in s.map_sources()], [(True, None)])
        s.last_msg["3"] = self.mono
        self.later(600)
        self.assertEqual([(x["ok"], x["heard"]) for x in s.map_sources()], [(True, 600)])

    def test_a_silent_radio_is_not_receiving(self):
        with mock.patch.object(s, "stamps", {"3": collections.deque([self.mono])}), mock.patch.object(s, "up_stamps", {"3": collections.deque()}), \
                mock.patch.object(s, "down_stamps", {"3": collections.deque()}), mock.patch.object(s, "usb_dongles", return_value={"3": {"usb_port": "1-1.3"}}), \
                mock.patch.object(s, "usb_list", return_value=[]), mock.patch.object(s, "service_state", return_value="active"):
            s.last_msg["3"] = self.mono
            self.assertEqual(s.status()["dongles"][0]["label"], "RECEIVING")
            self.later(300, clock=-3600)
            card = s.status()["dongles"][0]
        self.assertEqual((card["label"], card["last_age"], card["per_min"]), ("PLUGGED IN - no signal", 300, 0))


class UatRestart(unittest.TestCase):
    def test_the_program_that_writes_the_list_is_restarted_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            open(os.path.join(tmp, "dump978-fa"), "w").close()
            real = os.open
            with mock.patch.object(s.os, "open", lambda p, *a, **k: real(tmp if p == "/run/sdr-status/restart" else p, *a, **k)), \
                    mock.patch("builtins.print"), \
                    mock.patch.object(s.subprocess, "run", return_value=mock.Mock(returncode=0, stderr="")) as run:
                s.restart_helper()
        self.assertEqual([c.args[0] for c in run.call_args_list],
                         [["systemctl", "restart", "dump978-fa.service"], ["systemctl", "restart", "skyaware978.service"]])


class Compression(unittest.TestCase):
    def setUp(self):
        self.server = s.ThreadingHTTPServer(("127.0.0.1", 0), s.Handler)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def get(self, path, accept=None):
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(c.close)
        c.request("GET", path, headers={"Accept-Encoding": accept} if accept else {})
        r = c.getresponse()
        body = r.read()
        self.assertEqual(int(r.headers["Content-Length"]), len(body))
        return r, body

    def test_only_when_asked_for_and_the_same_inside(self):
        js = b"function f(){}\n" * 2000
        with mock.patch.dict(s._symbols, {"mapdraw.js": js, "sym0.png": b"\x89PNG" * 1000}):
            for accept in (None, "identity", "br", "gzip;q=0"):
                with self.subTest(accept):
                    r, body = self.get("/lib/mapdraw.js", accept)
                    self.assertIsNone(r.headers["Content-Encoding"])
                    self.assertEqual(body, js)
            r, body = self.get("/lib/mapdraw.js", "gzip, deflate, br")
            self.assertEqual((r.headers["Content-Encoding"], r.headers["Vary"]), ("gzip", "Accept-Encoding"))
            self.assertEqual(gzip.decompress(body), js)
            self.assertLess(len(body), len(js) / 2)
            self.assertIsNone(self.get("/sym0.png", "gzip")[0].headers["Content-Encoding"])     # already compressed

    def test_pages_and_live_data(self):
        data = {"aircraft": [{"hex": "%06x" % n, "lat": 47.5} for n in range(200)]}
        with mock.patch.object(s, "map_data", return_value=data):
            r, body = self.get("/map.json", "gzip")
            self.assertEqual(json.loads(gzip.decompress(body)), data)
            self.assertEqual(r.headers["Cache-Control"], "no-store")
            self.assertEqual(json.loads(self.get("/map.json")[1]), data)                       # as other apps ask
        self.assertIn(b"</html>", gzip.decompress(self.get("/status", "gzip")[1]))


class TimeZone(unittest.TestCase):
    """The installer asks for a time zone only when the Pi is still on UTC."""

    def check(self, now, *answers):
        with open(os.path.join(os.path.dirname(os.path.abspath(s.__file__)), "install.sh")) as f:
            func = re.search(r"^check_timezone\(\) \{\n.*?^\}\n", f.read(), re.M | re.S).group(0)
        fake = r'''set -u
ok() { echo "OK $*"; }; warn() { echo "WARN $*"; }; run() { "$@"; }
ANSWERS=("$@"); N=0
ask() { [ $N -lt ${#ANSWERS[@]} ] || { echo "ASKED TOO OFTEN"; exit 9; }; printf -v "$1" %s "${ANSWERS[$N]}"; N=$((N+1)); echo ASKED; }
timedatectl() { case "$1" in
  show) echo "$ZONE";; list-timezones) printf '%s\n' America/Los_Angeles America/New_York America/Port_of_Spain Asia/Tokyo Europe/Paris UTC;;
  set-timezone) echo "SET $2";; esac; }
'''
        r = subprocess.run(["bash", "-c", fake + func + "check_timezone", "_"] + list(answers), env=dict(os.environ, ZONE=now),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout)
        return r.stdout.splitlines()

    def test_a_pi_with_a_time_zone_is_not_asked(self):
        for zone in ("America/Los_Angeles", "Europe/London"):
            self.assertEqual(self.check(zone), ["OK Time zone: " + zone])

    def test_utc_is_asked_about(self):
        for now in ("UTC", "Etc/UTC", ""):
            with self.subTest(now):
                self.assertIn("SET America/Los_Angeles", self.check(now, "America/Los_Angeles"))

    def test_city_or_capitals_are_enough(self):
        for typed, want in (("los angeles", "America/Los_Angeles"), ("asia/tokyo", "Asia/Tokyo"), ("Paris", "Europe/Paris")):
            with self.subTest(typed):
                self.assertIn("SET " + want, self.check("UTC", typed))

    def test_asks_again_until_it_is_clear(self):
        out = self.check("UTC", "Kitsap", "America", "America/New_York")
        self.assertEqual(out.count("ASKED"), 3)
        self.assertEqual([x for x in out if x.startswith("SET")], ["SET America/New_York"])
        self.assertIn("    America/Los_Angeles", out)

    def test_blank_stays_on_utc(self):
        self.assertFalse([x for x in self.check("Etc/UTC", "") if x.startswith("SET")])


class AisCatcherPin(unittest.TestCase):
    """Every install gets the same AIS-catcher, and only the expected files are run."""

    def run_it(self, system, files_ok=True):
        with open(os.path.join(os.path.dirname(os.path.abspath(s.__file__)), "install.sh")) as f:
            text = f.read()
        part = text[text.index("AIS_VERSION="):text.index("# ---- 0. checks")]
        code, arch = system.split("_")
        fake = r'''
curl() { while [ $# -gt 0 ]; do case "$1" in -o) out=$2; shift;; http*) url=$1;; esac; shift; done; echo "GET $url"
  case "$url" in *aiscatcher-install) printf 'url="https://github.com/jvde-github/AIS-catcher/releases/download/Edge/x"\necho "RUN $* $url"\n' > "$out";; *) echo deb > "$out";; esac; }
sha256sum() { cat > /dev/null; %s; }
dpkg() { echo %s; }
VERSION_CODENAME=%s
install_aiscatcher; echo "rc=$?"''' % ("true" if files_ok else "false", arch, code)
        r = subprocess.run(["bash", "-c", "set -u\n" + part + fake], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.stderr, "")
        return r.stdout

    def test_every_pi_gets_the_pinned_package(self):
        for system in ("bookworm_arm64", "bookworm_armhf", "trixie_arm64", "trixie_armhf"):
            with self.subTest(system):
                out = self.run_it(system)
                self.assertRegex(out, r"GET \S+/releases/download/v[\d.]+/ais-catcher_debian_%s\.deb" % system)
                self.assertRegex(out, r"RUN -p -b v[\d.]+ file:///")
                self.assertNotRegex(out, "/main/|Edge")
                self.assertIn("rc=0", out)

    def test_other_systems_build_the_same_version(self):
        out = self.run_it("noble_amd64")
        self.assertRegex(out, r"RUN -b v[\d.]+ ")
        self.assertIn("rc=0", out)

    def test_a_file_that_is_not_the_expected_one_is_never_run(self):
        out = self.run_it("bookworm_arm64", files_ok=False)
        self.assertNotIn("RUN", out)
        self.assertIn("rc=1", out)


class Version(unittest.TestCase):
    def test_everything_uses_the_repositorys_current_name(self):
        root = os.path.dirname(os.path.abspath(s.__file__))
        for name in ("install.sh", "sdr_status.py", "README.md"):
            with self.subTest(name), open(os.path.join(root, name)) as f:
                self.assertEqual(set(re.findall(r"WA7JH/(pi-[\w-]+)", f.read())), {"pi-skyharbor"})

    def test_versions_match(self):
        root = os.path.dirname(os.path.abspath(s.__file__))
        with open(os.path.join(root, "install.sh")) as f:
            self.assertIn("\nSKYHARBOR_VERSION=%s\n" % s.VERSION, f.read())
        with open(os.path.join(root, "CHANGELOG.md")) as f:
            self.assertEqual(next(x for x in f if x.startswith("## ")).split()[1], s.VERSION)


if __name__ == "__main__":
    unittest.main()
