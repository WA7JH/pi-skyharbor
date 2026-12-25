#!/usr/bin/env python3
"""Bench test for a Raspberry Pi 5's USB sockets. It isn't part of SkyHarbor and changes nothing for good.

  sudo python3 pi5-usb-test.py                  the test, about 10 minutes
  sudo python3 pi5-usb-test.py --after-restart  the last step, after the restart it offers
  sudo python3 pi5-usb-test.py --restore        turn every USB socket back on

Run it over SSH: it disconnects USB, so a USB keyboard would stop working. However it ends, it turns
the sockets back on. A systemd timer does that too after 15 minutes, in case it's killed.
"""
import glob
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import time

USB = "/sys/bus/usb/devices"
STATE = "/run/pi5-usb-test.json"            # what to put back; gone after a restart
COPY = "/run/pi5-usb-test.py"               # what the timer runs, in case this file is moved
MARK = "/var/tmp/pi5-usb-test-restart.json"
RESULTS = "/var/tmp/pi5-usb-results.txt"
TIMER = "pi5-usb-test-restore"
WATCHDOG = "skyharbor-watchdog.timer"
SOCKETS = ["BLUE, TOP", "BLUE, BOTTOM", "BLACK, TOP", "BLACK, BOTTOM"]


def read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def note(text=""):
    try:
        print(text, flush=True)
    except OSError:                          # the window was closed
        pass
    with open(RESULTS, "a") as f:
        f.write(text + "\n")


def run(*cmd, timeout=40):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.SubprocessError) as e:
        return -1, str(e)


def ask(text, wait=None):
    """A typed answer, or None after wait seconds without one."""
    print(text, end=" ", flush=True)
    if wait and not select.select([sys.stdin], [], [], wait)[0]:
        print("(no answer)", flush=True)
        return None
    line = sys.stdin.readline()
    if not line:
        raise SystemExit("\nNo keyboard to answer with. Run it in a terminal.")
    return line.strip().lower()


def number(path):
    return int(re.sub(r"\D", "", os.path.basename(path)) or 0)


def buses():
    return sorted((os.path.basename(p) for p in glob.glob(USB + "/usb*")), key=number)


def devices():
    """{"3-1": device number} for everything plugged straight into the Pi."""
    return {os.path.basename(p): read(p + "/devnum") for p in glob.glob(USB + "/*-*") if re.fullmatch(r"\d+-\d+", os.path.basename(p))}


def what(name):
    p = "%s/%s" % (USB, name)
    return "%s:%s, %s Mbps" % (read(p + "/idVendor"), read(p + "/idProduct"), read(p + "/speed"))


def port_dir(name):
    """The folder for a socket such as 3-1: port 1 of bus 3."""
    bus, port = name.split("-")
    return "%s/%s-0:1.0/usb%s-port%s" % (USB, bus, bus, port)


def peer(name):
    """The same socket on the other speed's bus (USB 2 or USB 3), or ""."""
    m = re.fullmatch(r"usb(\d+)-port(\d+)", os.path.basename(os.path.realpath(port_dir(name) + "/peer")))
    return "%s-%s" % m.groups() if m else ""


def set_disable(name, value):
    try:
        with open(port_dir(name) + "/disable", "w") as f:
            f.write(value)
        return ""
    except OSError as e:
        return str(e)


def wait_for(test, seconds):
    began = time.time()
    while time.time() - began < seconds:
        if test():
            return round(time.time() - began, 1)
        time.sleep(0.3)
    return None


def power(on):
    """uhubctl on every bus. Returns [(bus, exit code, output)]."""
    out = []
    for bus in buses():
        code, text = run("uhubctl", "-l", bus[3:], "-a", "on" if on else "off")
        out.append((bus[3:], code, text))
    return out


def restore(quiet=False):
    """Turn everything back on. Safe to run at any time, and more than once."""
    st = {}
    try:
        with open(STATE) as f:
            st = json.load(f)
    except (OSError, ValueError):
        pass
    if shutil.which("uhubctl"):
        power(True)
    bad = []
    for path in glob.glob(USB + "/*-0:1.0/usb*-port*/disable"):
        want = st.get("disable", {}).get(path, "0")       # as it was before the test, or on
        if read(path) != want:
            try:
                with open(path, "w") as f:
                    f.write(want)
            except OSError:
                pass
        if read(path) not in (want, ""):
            bad.append(path)
    if st.get("watchdog"):
        run("systemctl", "start", WATCHDOG)
    run("systemctl", "stop", TIMER + ".timer")
    if os.path.exists(STATE):
        os.unlink(STATE)
    if bad:
        print("These sockets are still off. Restart the Pi:", *bad, sep="\n  ")
    elif not quiet:
        print("Every USB socket is back as it was.")
    return not bad


def check_safe():
    model = read("/proc/device-tree/model").rstrip("\x00")
    if "Pi 5 Model B" not in model:
        raise SystemExit("This test is for a Raspberry Pi 5 Model B. This is: %s" % (model or "unknown"))
    on_usb = re.compile(r"/usb\d+/")
    if any(on_usb.search(os.path.realpath(p)) for p in glob.glob("/sys/block/*")):
        raise SystemExit("A USB drive is plugged in. Shut down and take it out first: this test cuts USB.")
    if any(on_usb.search(os.path.realpath(p)) for p in glob.glob("/sys/class/net/*")):
        raise SystemExit("A USB network adapter is plugged in. Take it out first: this test cuts USB.")
    if not shutil.which("uhubctl"):
        raise SystemExit("This needs uhubctl. Run:  sudo apt install uhubctl")
    return model


def arm():
    """Note how things are, and set the timer that puts them back. Nothing is switched before this."""
    st = {"disable": {p: read(p) or "0" for p in glob.glob(USB + "/*-0:1.0/usb*-port*/disable")},
          "watchdog": run("systemctl", "is-active", WATCHDOG)[1] == "active"}
    with open(STATE, "w") as f:
        json.dump(st, f)
    shutil.copy(os.path.abspath(__file__), COPY)
    run("systemctl", "stop", TIMER + ".timer")
    run("systemctl", "reset-failed", TIMER + ".service")
    code, text = run("systemd-run", "--quiet", "--collect", "--unit", TIMER, "--on-active=900", "/usr/bin/python3", COPY, "--restore")
    if code:
        os.unlink(STATE)
        raise SystemExit("Couldn't set the safety timer, so nothing was tested: " + text)
    if st["watchdog"]:
        run("systemctl", "stop", WATCHDOG)            # or SkyHarbor could switch USB during the test


def part_1():
    note("\n== 1. Buses ==")
    for bus in buses():
        p = "%s/%s" % (USB, bus)
        chain = [x for x in os.path.realpath(p).split("/") if x.endswith(".usb") or "xhci" in x or ".pcie" in x]
        note("bus %s: USB %s, %s ports, controller %s" % (bus[3:], read(p + "/version"), read(p + "/maxchild"), " / ".join(chain) or os.path.realpath(p)))
    for d in sorted(glob.glob(USB + "/*-0:1.0/usb*-port*")):
        bus, port = re.search(r"usb(\d+)-port(\d+)$", d).groups()
        note("socket %s-%s: disable file %s, other side %s" % (bus, port, read(d + "/disable") or "MISSING", peer("%s-%s" % (bus, port)) or "none"))


def off_and_on(name, others=()):
    """Disable one socket, see what goes, and turn it back on. others must not even blink."""
    before = devices()
    sides = [x for x in (name, peer(name)) if x and os.path.exists(port_dir(x) + "/disable")]
    try:
        errors = [e for e in (set_disable(x, "1") for x in sides) if e]
        gone = wait_for(lambda: name not in devices(), 8)
        time.sleep(3)                                 # would it come back by itself?
        now = devices()
        stayed_off = name not in now
        kept = all(now.get(o) == before.get(o) for o in others)
    finally:
        errors += [e for e in (set_disable(x, "0") for x in sides) if e]
    back = wait_for(lambda: name in devices(), 15)
    time.sleep(2)
    kept = kept and all(devices().get(o) == before.get(o) for o in others)
    note("  disable=1 on %s: %s. disable=0: %s.%s%s" % (
        " and ".join(sides), "disconnected after %s s%s" % (gone, "" if stayed_off else ", BUT CAME BACK BY ITSELF") if gone is not None else "STILL CONNECTED",
        "back after %s s" % back if back is not None else "DID NOT COME BACK",
        "" if not others else " Other device: %s." % ("never dropped" if kept else "DROPPED TOO"), " Errors: %s" % errors if errors else ""))
    return gone is not None and stayed_off and back is not None and kept


def part_2():
    note("\n== 2. Which socket is which, and disable one at a time ==")
    print("Look at the USB sockets with the board flat. You need one USB device, such as an SDR stick\n"
          "or a mouse, but not a drive. Unplug everything else from USB.")
    ask("Press Enter when nothing is plugged into USB.")
    ok, found = True, {}
    for socket in SOCKETS:
        time.sleep(1)
        before = set(devices())
        a = ask("Plug the device into the %s socket and press Enter, or type s to skip." % socket)
        if a == "s":
            note("%s: skipped" % socket)
            ok = False
            continue
        wait_for(lambda: set(devices()) - before, 10)
        new = sorted(set(devices()) - before)
        if not new:
            note("%s: NOTHING FOUND" % socket)
            ok = False
            continue
        found[socket] = new[0]
        note("%s is %s (%s)" % (socket, " and ".join(new), what(new[0])))
        ok = off_and_on(new[0]) and ok
        ask("Unplug it and press Enter.")
    return ok and len(set(found.values())) == 4


def part_3():
    note("\n== 3. Does one socket's switch leave the others alone? ==")
    ask("Plug TWO devices in, one in BLUE, TOP and one in BLACK, BOTTOM. They share a bus. Press Enter, or type s to skip.")
    wait_for(lambda: len(devices()) >= 2, 10)
    names = sorted(devices())
    if len(names) < 2:
        note("skipped: fewer than two devices were found")
        return False
    note("devices on %s" % ", ".join(names))
    return all([off_and_on(n, [x for x in names if x != n]) for n in names])


def light(text):
    a = ask(text + " y = yes, n = no, Enter = can't tell:", 40)
    return {"y": "yes", "n": "no"}.get(a or "", "can't tell")


def part_4():
    note("\n== 4. Power to all four sockets ==")
    ask("Leave at least one device in, ideally one with a light, such as an optical mouse. Press Enter.")
    before = sorted(devices())
    note("devices on %s" % (", ".join(before) or "NONE"))
    try:
        note("off:")
        for bus, code, text in power(False):
            note("  uhubctl -l %s: exit code %s%s" % (bus, code, "" if code == 0 else ", " + (text.splitlines() or [""])[0][:100]))
        gone = wait_for(lambda: not devices(), 10)
        lit = light("USB should be off now. Is the device's light still on?")
        still = not devices()
    finally:
        note("on:")
        for bus, code, text in power(True):
            note("  uhubctl -l %s: exit code %s%s" % (bus, code, "" if code == 0 else ", " + (text.splitlines() or [""])[0][:100]))
    back = wait_for(lambda: set(before) <= set(devices()), 20)
    note("  everything disconnected: %s. Stayed off: %s. Light still on: %s. All back: %s." % (
        "after %s s" % gone if gone is not None else "NO", "yes" if still else "NO", lit, "after %s s" % back if back is not None else "NO"))
    return bool(before) and gone is not None and still and back is not None and lit == "no"


def after_restart():
    try:
        with open(MARK) as f:
            mark = json.load(f)
    except (OSError, ValueError):
        raise SystemExit("There's no restart to check. Run the test first.")
    note("\n== 5. After a restart ==")
    if mark["boot"] == read("/proc/sys/kernel/random/boot_id"):
        raise SystemExit("The Pi hasn't restarted yet.")
    wait_for(lambda: len(devices()) >= len(mark["devices"]), 20)
    now, off = sorted(devices()), [p for p in glob.glob(USB + "/*-0:1.0/usb*-port*/disable") if read(p) == "1"]
    good = bool(now) and len(now) >= len(mark["devices"]) and not off
    note("before: %s. Now: %s. Sockets still off: %s." % (", ".join(mark["devices"]), ", ".join(now) or "NONE", len(off)))
    note("buses now: " + "; ".join("%s = USB %s" % (b[3:], read("%s/%s/version" % (USB, b))) for b in buses()))
    note("RESULT 5, USB is on after a restart: %s" % ("PASS" if good else "CHECK"))
    os.unlink(MARK)
    if not good:
        restore()


def main():
    if os.geteuid() != 0:
        raise SystemExit("Run it with sudo.")
    if "--restore" in sys.argv:
        sys.exit(0 if restore() else 1)
    if "--after-restart" in sys.argv:
        after_restart()
        print("\nPlease paste all of this:\n\n" + read(RESULTS))
        return
    model = check_safe()
    print(__doc__)
    if ask("Are you connected over SSH, on a bench Pi 5 whose USB can go off? Type yes:") != "yes":
        raise SystemExit("Nothing was changed.")
    for s in (signal.SIGTERM, signal.SIGHUP):         # a closed window still puts everything back
        signal.signal(s, lambda *_: sys.exit("\nStopped."))
    open(RESULTS, "w").close()
    note("Pi 5 USB test 1. %s. Kernel %s. uhubctl %s" % (model, os.uname().release, run("uhubctl", "-v")[1]))
    results = []
    arm()
    try:
        part_1()
        for n, title, part in ((2, "each socket turns off by itself and comes back", part_2), (3, "one socket leaves the others alone", part_3),
                               (4, "uhubctl cuts all power and brings it back", part_4)):
            results.append("RESULT %d, %s: %s" % (n, title, "PASS" if part() else "CHECK"))
    except KeyboardInterrupt:
        note("\nStopped before the end.")
    finally:
        note("\nput back: %s" % ("yes" if restore(quiet=True) else "NO, restart the Pi"))
        for r in results:
            note(r)
    if len(results) == 3 and ask("\nLast check: turn USB off and restart the Pi now, to see that USB comes back on? Type yes:") == "yes":
        arm()
        with open(MARK, "w") as f:
            json.dump({"boot": read("/proc/sys/kernel/random/boot_id"), "devices": sorted(devices())}, f)
        power(False)
        print("Restarting. Leave the device plugged in. Then log in again and run:\n  sudo python3 %s --after-restart" % os.path.abspath(__file__), flush=True)
        if run("systemctl", "reboot")[0]:
            restore()
        return
    print("\nPlease paste all of this:\n\n" + read(RESULTS))


if __name__ == "__main__":
    main()
