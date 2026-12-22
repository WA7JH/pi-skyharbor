"""Drones heard over FAA Remote ID (ASTM F3411 / Open Drone ID broadcasts), receive only.

SHARED FILE: Pi SkyHarbor Pro and Pi SkyHarbor Feeder use this same file, unchanged, so they decode drones the same
way. It uses only Python's standard library and imports nothing from either project. Change it in one, copy it to the other.

Two kinds of receiver, either or both:
  esp32  an ESP32-S3 on USB running firmware/remoteid-esp32s3. It hears Wi-Fi and Bluetooth (4 legacy and 5 long
         range) and passes on what it hears, undecoded, one line at a time.
  wifi   a Wi-Fi adapter in monitor mode. It hears Wi-Fi Remote ID only, not Bluetooth.

Nothing is sent to a drone, to the ESP32 or to any network. Both receivers are opened for reading only.
Remote ID isn't authenticated: everything here is what the transmitter says about itself.

    rx = Receiver(lambda: {'enabled': True, 'esp32': 'auto', 'wifi': ''})
    rx.start(); rx.snapshot(); rx.status()

To see what a receiver hears:  python3 remoteid.py --esp32 auto      (or --wifi wlan1, as root)
"""
import ctypes
import glob
import os
import select
import socket
import struct
import termios
import threading
import time
import tty

ID_TYPES = {1: 'serial', 2: 'registration', 3: 'utm', 4: 'session'}
UA_TYPES = {1: 'Airplane', 2: 'Helicopter or multirotor', 3: 'Gyroplane', 4: 'VTOL airplane', 5: 'Ornithopter', 6: 'Glider', 7: 'Kite',
            8: 'Free balloon', 9: 'Captive balloon', 10: 'Airship', 11: 'Parachute', 12: 'Rocket', 13: 'Tethered aircraft', 14: 'Ground obstacle', 15: 'Other'}
STATUS = {1: 'ground', 2: 'airborne', 3: 'emergency', 4: 'rid-failure'}
PILOT_KINDS = {0: 'takeoff', 1: 'live', 2: 'fixed'}   # what the "operator location" really is
TRANSPORTS = {'B': 'bt4', 'L': 'bt5', 'W': 'wifi'}

FT, KN = 3.28084, 1.943844
KEEP = 60            # seconds a silent transmitter is remembered
ID_GRACE = 10        # seconds to wait for a drone's ID before showing it without one
MAX_TX = 500         # transmitters remembered at once, so a flood of made-up ones can't fill the memory
ESP32_GLOB = '/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_*'


# ---------------------------------------------------------------- decoding
def _text(b):
    return ''.join(chr(c) for c in b.split(b'\0', 1)[0] if 32 <= c < 127).strip()


def _alt_ft(v):
    return None if v == 0 else round((v * 0.5 - 1000) * FT)   # 0 (-1000 m) means unknown


def _latlon(lat, lon):
    lat, lon = lat / 1e7, lon / 1e7
    if (lat == 0 and lon == 0) or abs(lat) > 90 or abs(lon) > 180:
        return None
    return round(lat, 7), round(lon, 7)


def decode(m):
    """One 25-byte Remote ID message as a dict of what it says ({} if there's nothing in it for us)."""
    if len(m) < 25:
        return {}
    kind = m[0] >> 4
    if kind == 0:     # Basic ID
        idt, uid = ID_TYPES.get(m[1] >> 4), m[2:22]
        if not idt:
            return {}
        # Serials and registrations are text; UTM and session IDs are binary.
        uid = _text(uid) if idt in ('serial', 'registration') else uid.rstrip(b'\0').hex().upper()
        return {'ids': {idt: uid}, 'ua': UA_TYPES.get(m[1] & 15, '')} if uid else {}
    if kind == 1:     # Location
        flags, direction, sh, sv, lat, lon, _baro, geo, height = struct.unpack_from('<BBBbiiHHH', m, 1)
        trk = direction + (180 if flags & 2 else 0)
        spd = None if sh == 255 and flags & 1 else sh * 0.75 + 63.75 if flags & 1 else sh * 0.25
        return {'pos': _latlon(lat, lon), 'status': STATUS.get(flags >> 4, ''), 'alt': _alt_ft(geo), 'hgt': _alt_ft(height),
                'hgtRef': 'ground' if flags & 4 else 'takeoff', 'spd': None if spd is None else round(spd * KN, 1),
                'trk': trk if trk < 360 else 0 if trk == 360 else None, 'vr': None if sv == 126 else round(sv * 0.5 * FT * 60)}
    if kind == 3:     # Self ID: a short free text from the operator
        return {'desc': _text(m[2:25])}
    if kind == 4:     # System: where the pilot (or the takeoff point) is
        lat, lon = struct.unpack_from('<ii', m, 2)
        p = _latlon(lat, lon)
        if not p:
            return {}
        return {'pilot': {'lat': p[0], 'lon': p[1], 'alt': _alt_ft(struct.unpack_from('<H', m, 18)[0]), 'kind': PILOT_KINDS.get(m[1] & 3, 'takeoff')}}
    if kind == 5:     # Operator ID
        return {'op': _text(m[2:22])}
    return {}         # 2 is authentication, which isn't checked here


def messages(b):
    """The 25-byte messages in a payload: a single message, or a message pack of up to 9."""
    if len(b) >= 3 and b[0] >> 4 == 15:
        n = b[2]
        if b[1] != 25 or not 1 <= n <= 9 or len(b) < 3 + 25 * n:
            return []
        return [b[3 + 25 * i:28 + 25 * i] for i in range(n)]
    return [b[:25]] if len(b) >= 25 else []


def from_ble(ad):
    """Remote ID payload in Bluetooth advertising data: service data for UUID 0xFFFA, application code 0x0D."""
    i = 0
    while i + 1 < len(ad) and ad[i]:
        f = ad[i + 1:i + 1 + ad[i]]
        if f[:4] == b'\x16\xfa\xff\x0d':
            return f[5:]      # f[4] is a message counter
        i += 1 + ad[i]
    return None


def from_wifi(fr):
    """(transmitter address, payload) in an 802.11 beacon or NAN action frame, or None."""
    if len(fr) < 24:
        return None
    mac = ':'.join('%02X' % c for c in fr[10:16])
    if fr[0] == 0x80:         # beacon: vendor element FA-0B-BC, type 0x0D
        i = 36
        while i + 2 <= len(fr):
            f = fr[i + 2:i + 2 + fr[i + 1]]
            if fr[i] == 221 and f[:4] == b'\xfa\x0b\xbc\x0d':
                return mac, f[5:]
            i += 2 + fr[i + 1]
    elif fr[0] == 0xD0 and fr[24:30] == b'\x04\x09\x50\x6f\x9a\x13':   # NAN service discovery
        i = 30
        while i + 3 <= len(fr):
            n = fr[i + 1] | fr[i + 2] << 8
            f = fr[i + 3:i + 3 + n]
            # Service descriptor for org.opendroneid.remoteid, carrying service info and no other optional fields.
            if fr[i] == 3 and f[:6] == b'\x88\x69\x19\x9d\x92\x09' and len(f) > 10 and f[8] == 0x10:
                return mac, f[11:10 + f[9]]
            i += 3 + n
    return None


def radiotap(pkt):
    """(802.11 frame, signal in dBm or None) from a monitor-mode packet, or None."""
    if len(pkt) < 8 or pkt[0] != 0:
        return None
    n = pkt[2] | pkt[3] << 8
    if n < 8 or n > len(pkt):
        return None
    present, i = struct.unpack_from('<I', pkt, 4)[0], 8
    more = present
    while more & 0x80000000 and i + 4 <= n:
        more = struct.unpack_from('<I', pkt, i)[0]
        i += 4
    rssi = None
    if present & 32:
        # Fields before the signal: (bit, size, alignment).
        for bit, size, align in ((0, 8, 8), (1, 1, 1), (2, 1, 1), (3, 4, 2), (4, 2, 2)):
            if present >> bit & 1:
                i = (i + align - 1) // align * align + size
        if i < n:
            rssi = struct.unpack_from('b', pkt, i)[0]
    return pkt[n:], rssi


# ---------------------------------------------------------------- putting the messages together
class Drones:
    """Bluetooth 4 sends one message at a time, so each drone is built up from several. A drone can also use a different
    address for each radio, so addresses are joined by the drone's ID."""

    def __init__(self):
        self.tx = {}      # address -> what it has said so far
        self.lock = threading.Lock()

    def hear(self, mac, payload, via, rssi=None, now=None):
        now = now or time.time()
        said = [d for d in map(decode, messages(payload)) if d]
        if not said:
            return False
        with self.lock:
            t = self.tx.get(mac)
            if t is None:
                if len(self.tx) >= MAX_TX:
                    self._expire(now)
                    if len(self.tx) >= MAX_TX:
                        return False
                t = self.tx[mac] = {'mac': mac, 'first': now, 'ids': {}, 'via': {}, 'pos_ts': 0}
            t.update(seen=now, rssi=rssi)
            t['via'][via] = now
            for d in said:
                t['ids'].update(d.pop('ids', {}))
                pos = d.pop('pos', None)
                if pos:
                    t.update(lat=pos[0], lon=pos[1], pos_ts=now)
                t.update(d)
        return True

    def _expire(self, now):
        for m in [m for m, t in self.tx.items() if now - t['seen'] > KEEP]:
            del self.tx[m]

    def snapshot(self, max_age=15, now=None):
        """Drones with a position heard in the last max_age seconds. Altitudes are in feet, speed in knots."""
        now = now or time.time()
        groups = {}
        with self.lock:
            self._expire(now)
            for t in self.tx.values():
                idt = next((k for k in ID_TYPES.values() if t['ids'].get(k)), '')
                if not idt and now - t['first'] < ID_GRACE:
                    continue
                groups.setdefault(t['ids'][idt] if idt else 'mac:' + t['mac'], []).append((t['pos_ts'], idt, dict(t, via=dict(t['via']))))
        out = []
        for key, g in groups.items():
            g.sort(key=lambda x: x[0])
            if now - g[-1][0] > max_age:
                continue
            d = {}
            for _, idt, t in g:      # oldest first, so the latest word on each thing wins
                d.update({k: v for k, v in t.items() if v not in (None, '')})
            # These belong together: take them all from the latest position, even when it leaves one out.
            last = g[-1][2]
            d.update({k: last.get(k) for k in ('alt', 'hgt', 'hgtRef', 'spd', 'trk', 'vr', 'status', 'rssi')})
            via = sorted({v for _, _, t in g for v, ts in t['via'].items() if now - ts < max_age})
            out.append({'id': key, 'idt': g[-1][1], 'macs': [t['mac'] for _, _, t in g], 'ua': d.get('ua', ''), 'lat': d['lat'], 'lon': d['lon'],
                        'alt': d['alt'], 'hgt': d['hgt'], 'hgtRef': d['hgtRef'], 'spd': d['spd'], 'trk': d['trk'], 'vr': d['vr'], 'status': d['status'],
                        'pilot': dict(d['pilot']) if d.get('pilot') else None, 'op': d.get('op', ''), 'desc': d.get('desc', ''), 'via': via,
                        'rssi': d['rssi'], 'ts': int(d['pos_ts'] * 1000)})
        return out


# ---------------------------------------------------------------- the receivers
class Receiver:
    """settings() returns {'enabled', 'esp32': 'auto', a port or '', 'wifi': an interface or ''}. Changes apply by themselves."""

    def __init__(self, settings):
        self.settings = settings
        self.drones = Drones()
        self.state = {'esp32': ('off', ''), 'wifi': ('off', '')}

    def start(self):
        for name, run in (('esp32', self._esp32), ('wifi', self._wifi)):
            threading.Thread(target=self._loop, args=(name, run), name='remoteid-' + name, daemon=True).start()

    def snapshot(self, max_age=15):
        return self.drones.snapshot(max_age)

    def status(self):
        on = [(n, s, d) for n, (s, d) in self.state.items() if s != 'off']
        if not self.settings().get('enabled') or not on:
            return {'state': 'off', 'detail': ''}
        state = next((w for w in ('error', 'waiting') if any(s == w for _, s, _ in on)), 'ok')
        n = len(self.snapshot())
        label = {'esp32': 'ESP32', 'wifi': 'Wi-Fi adapter'}
        return {'state': state, 'count': n, 'detail': ' · '.join(['%d drone%s' % (n, '' if n == 1 else 's')] + [label[x] + ': ' + d for x, _, d in on])}

    def _want(self, name):
        s = self.settings()
        return str(s.get(name) or '').strip() if s.get('enabled') else ''

    def _loop(self, name, run):
        while True:
            want = self._want(name)
            if not want:
                self.state[name] = ('off', '')
                time.sleep(3)
                continue
            try:
                run(want)
            except (OSError, termios.error) as e:
                self.state[name] = ('error', e.strerror if isinstance(e, OSError) and e.strerror else str(e))
            except Exception as e:      # bad data must never stop the receiver
                self.state[name] = ('error', 'stopped and restarting: %s' % e)
            time.sleep(3)

    # ---- ESP32-S3 on USB
    def _esp32(self, want):
        port = want
        if want == 'auto':
            found = sorted(glob.glob(ESP32_GLOB))
            if not found:
                raise OSError('not plugged in')
            if len(found) > 1:      # reading the wrong one would take data from whatever is using it
                raise OSError('%d ESP32 boards are plugged in, so choose the port' % len(found))
            port = found[0]
        fd = os.open(port, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            tty.setraw(fd)
            a = termios.tcgetattr(fd)
            a[2] = a[2] & ~termios.HUPCL | termios.CLOCAL | termios.CREAD      # don't reset the board when this closes
            termios.tcsetattr(fd, termios.TCSANOW, a)
            self.state['esp32'] = ('waiting', 'connected, no data yet')
            buf, good = b'', time.time()
            while self._want('esp32') == want:
                if select.select([fd], [], [], 2)[0]:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        raise OSError('unplugged')
                    *lines, buf = (buf + chunk).split(b'\n')
                    buf = buf[-4096:]
                    for line in lines:
                        if self.line(line):
                            good = time.time()
                if time.time() - good > 20:
                    self.state['esp32'] = ('error', 'no Remote ID data. Is the Remote ID firmware on it?')
        finally:
            os.close(fd)

    def line(self, raw):
        """One line from the ESP32: 'RID1,<B|L|W>,<address>,<dBm>,<hex>', or its heartbeat every 5 seconds."""
        f = raw.decode('ascii', 'replace').strip().split(',')
        if f[0] == 'RIDHB' and len(f) >= 7:
            dropped = '' if f[6] == '0' else ', %s dropped' % f[6]
            self.state['esp32'] = ('ok', 'listening' + dropped)
            return True
        if f[0] != 'RID1' or len(f) != 5 or f[1] not in TRANSPORTS:
            return False
        try:
            data, rssi = bytes.fromhex(f[4]), int(f[3])
        except ValueError:
            return False
        mac, payload = f[2].upper(), None
        if f[1] == 'W':
            mac, payload = from_wifi(data) or (mac, None)
        else:
            payload = from_ble(data)
        if not payload or not self.drones.hear(mac, payload, TRANSPORTS[f[1]], rssi):
            return False
        if self.state['esp32'][0] != 'ok':
            self.state['esp32'] = ('ok', 'listening')
        return True

    # ---- Wi-Fi adapter in monitor mode
    def _wifi(self, want):
        try:
            with open('/sys/class/net/%s/type' % os.path.basename(want)) as f:
                kind = f.read().strip()
        except OSError:
            raise OSError('%s is not plugged in' % want) from None
        if kind != '803':
            raise OSError('%s is not in monitor mode' % want)
        s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3))
        try:
            only_management(s)
            s.bind((want, 0))
            s.settimeout(2)
            self.state['wifi'] = ('waiting', 'connected, no Wi-Fi heard yet')
            last = time.time()
            while self._want('wifi') == want:
                try:
                    pkt = s.recv(4096)
                except socket.timeout:
                    if time.time() - last > 30:
                        self.state['wifi'] = ('waiting', 'no Wi-Fi heard for 30 seconds')
                    continue
                last = time.time()
                self.state['wifi'] = ('ok', 'listening on ' + want)
                self.packet(pkt)
        finally:
            s.close()

    def packet(self, pkt):
        """One packet from a monitor-mode adapter."""
        r = radiotap(pkt)
        hit = r and from_wifi(r[0])
        return bool(hit) and self.drones.hear(hit[0], hit[1], 'wifi', r[1])


def only_management(s):
    """Have the kernel pass on only beacons and action frames, so a busy channel costs the Pi very little."""
    prog = [(0x30, 0, 0, 2), (0x07, 0, 0, 0),            # skip the radiotap header (its length is in byte 2)
            (0x50, 0, 0, 0),                             # first byte of the 802.11 frame
            (0x15, 1, 0, 0x80), (0x15, 0, 1, 0xD0),      # beacon, or action
            (0x06, 0, 0, 0xFFFF), (0x06, 0, 0, 0)]
    code = ctypes.create_string_buffer(b''.join(struct.pack('HBBI', *i) for i in prog))
    s.setsockopt(socket.SOL_SOCKET, 26, struct.pack('HP', len(prog), ctypes.addressof(code)))   # 26: SO_ATTACH_FILTER


def main():
    import argparse
    import json
    ap = argparse.ArgumentParser(description='Print the drones a Remote ID receiver hears.')
    ap.add_argument('--esp32', default='', metavar='PORT', help='"auto", or a port such as /dev/ttyACM0')
    ap.add_argument('--wifi', default='', metavar='IFACE', help='a Wi-Fi adapter already in monitor mode')
    a = ap.parse_args()
    if not a.esp32 and not a.wifi:
        a.esp32 = 'auto'
    rx = Receiver(lambda: {'enabled': True, 'esp32': a.esp32, 'wifi': a.wifi})
    rx.start()
    while True:
        time.sleep(2)
        print(time.strftime('%H:%M:%S'), rx.status()['detail'], flush=True)
        for d in rx.snapshot():
            print('  ' + json.dumps(d), flush=True)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
