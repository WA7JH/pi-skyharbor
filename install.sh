#!/usr/bin/env bash
# =============================================================================
#  Pi SkyHarbor Feeder - one-command ADS-B + AIS feeder for Raspberry Pi
#  Imagined by WA7JH · Built by Claude
#
#  One RTL-SDR on 1090 MHz feeds Flightradar24, FlightAware and ADS-B Exchange
#  through a single decoder (dump1090-fa). An optional second RTL-SDR on
#  162 MHz runs AIS-catcher for ships. A small status page shows which dongle
#  is which and whether each one is receiving.
#
#  Usage (on a fresh Raspberry Pi OS Lite 64-bit, Bookworm):
#     curl -sSL -o install.sh https://raw.githubusercontent.com/WA7JH/pi-skyharbor-feeder/main/install.sh
#     sudo bash install.sh
#
#  Safe to run again: it re-applies settings and skips work that is done.
#  It only uses each network's own official installer.
# =============================================================================
set -u

SKYHARBOR_VERSION=1.10.0

LOG=/var/log/pi-sdr-feeder.log
STATE=/etc/pi-sdr-feeder.conf
ADSB_SERIAL=00001090
AIS_SERIAL=00000162

# ---- output helpers ---------------------------------------------------------
if [ -t 1 ]; then
  B=$'\e[1m'; G=$'\e[32m'; Y=$'\e[33m'; R=$'\e[31m'; C=$'\e[36m'; N=$'\e[0m'
else
  B=""; G=""; Y=""; R=""; C=""; N=""
fi
say()   { echo "${C}==>${N} ${B}$*${N}"; }
ok()    { echo "  ${G}OK${N}  $*"; }
warn()  { echo "  ${Y}!!${N}  $*"; }
die()   { echo; echo "${R}ERROR:${N} $*"; echo "Log: $LOG"; exit 1; }
# Prompts read from the keyboard even if this script was piped in.
ask() {   # ask VAR "Question" "default"
  local __v="$1" __q="$2" __d="${3:-}" __a
  if [ -n "$__d" ]; then read -r -p "  $__q [$__d]: " __a < /dev/tty; else read -r -p "  $__q: " __a < /dev/tty; fi
  [ -z "$__a" ] && __a="$__d"
  printf -v "$__v" '%s' "$__a"
}
yesno() { # yesno "Question" y|n  -> returns 0 for yes
  local __a __d="${2:-y}"
  read -r -p "  $1 [$([ "$__d" = y ] && echo Y/n || echo y/N)]: " __a < /dev/tty
  __a="${__a:-$__d}"; [[ "$__a" =~ ^[Yy] ]]
}
pause() { read -r -p "  $1  (press Enter) " _ < /dev/tty; }
run()   { echo "+ $*" >> "$LOG"; "$@" >> "$LOG" 2>&1; }

# ---- 0. checks ---------------------------------------------------------------
[ "$(id -u)" -eq 0 ] || { echo "Please run with sudo:  sudo bash install.sh"; exit 1; }
touch "$LOG" 2>/dev/null || LOG=/tmp/pi-sdr-feeder.log
echo "=== Pi SkyHarbor Feeder $SKYHARBOR_VERSION $(date) ===" >> "$LOG"

clear 2>/dev/null || true
cat <<EOF
${B}Pi SkyHarbor Feeder ${SKYHARBOR_VERSION}${N}   (Imagined by WA7JH · Built by Claude)
Turns this Raspberry Pi into a flight (ADS-B) and ship (AIS) feeder.

You will need:
  - one RTL-SDR dongle + 1090 MHz antenna for aircraft
  - optionally a second RTL-SDR + marine VHF antenna for ships
  - your location, and your antenna height above sea level
  - about 20-30 minutes; the Pi reboots at the end

Nothing is sent anywhere until the end, and every feed is optional.
EOF
echo

. /etc/os-release 2>/dev/null || true
# Which Raspberry Pi OS? FlightAware (dump1090-fa, PiAware) only publishes packages for
# Bookworm and older, so on Trixie the aircraft part can't be installed yet. Stop before
# changing anything and explain, rather than failing halfway. Testers can skip this check
# with:  sudo SKYHARBOR_ANY_OS=1 bash install.sh
AIS_ONLY=n
case "${VERSION_CODENAME:-unknown}" in
  bookworm) ;;
  trixie|forky|duke)
    if [ "${SKYHARBOR_ANY_OS:-0}" != 1 ]; then
      cat <<OSMSG
${Y}This Pi is running ${PRETTY_NAME:-a newer Raspberry Pi OS (${VERSION_CODENAME})}.${N}

FlightAware hasn't released its aircraft software (dump1090-fa and PiAware) for
this version yet, so the aircraft part of SkyHarbor can't be installed on it.

  ${B}For aircraft (and ships):${N} re-flash the SD card with the Bookworm version:
    Raspberry Pi Imager > Choose OS > Raspberry Pi OS (other)
      > ${B}Raspberry Pi OS (Legacy, 64-bit) Lite${N}   (its description says Bookworm)
    then run this installer again. Bookworm still gets security updates.

  ${B}For ships only (AIS):${N} that part works on this version, so you can carry on now.

Nothing has been changed on this Pi yet.
OSMSG
      echo
      yesno "Install ships (AIS) only on this version?" n || exit 0
      AIS_ONLY=y
    fi ;;
  *)
    warn "SkyHarbor is tested on Raspberry Pi OS Bookworm. You have: ${PRETTY_NAME:-unknown}."
    warn "For the smoothest install use Raspberry Pi OS (Legacy, 64-bit) Lite, which is Bookworm."
    yesno "Continue anyway?" n || exit 1 ;;
esac
if [ -f /etc/fr24feed.ini ] && grep -q '^receiver="dvbt"' /etc/fr24feed.ini 2>/dev/null && [ ! -f "$STATE" ]; then
  warn "This looks like a Pi24 (Flightradar24) image. Those have a known boot-partition"
  warn "problem that breaks updates. A fresh Raspberry Pi OS Lite card is strongly recommended."
  yesno "Continue anyway?" n || exit 1
fi
ping -c1 -W3 deb.debian.org >/dev/null 2>&1 || die "No internet connection."

# ---- 1. questions ------------------------------------------------------------
# Re-use answers from a previous run.
# shellcheck disable=SC1090
[ -f "$STATE" ] && . "$STATE"
say "Step 1 of 7: a few questions"
echo "  Find your coordinates by right-clicking your house in Google Maps."
ask LAT  "Latitude  (e.g. 47.6272)"   "${LAT:-}"
ask LON  "Longitude (e.g. -122.6193)" "${LON:-}"
ask ALT_FT "Antenna height above SEA LEVEL in feet (ground elevation + mast)" "${ALT_FT:-}"
ask NAME "Station name, no spaces (e.g. YOURCALL-Town)" "${NAME:-}"
NAME="${NAME// /-}"
[[ "$LAT" =~ ^-?[0-9]+(\.[0-9]+)?$ && "$LON" =~ ^-?[0-9]+(\.[0-9]+)?$ && "$ALT_FT" =~ ^-?[0-9]+$ ]] \
  || die "Latitude/longitude must be decimal numbers and height a whole number of feet."
echo
echo "  Which feeds do you want?"
if [ "$AIS_ONLY" = y ]; then
  DO_ADSB=n; echo "  Aircraft (ADS-B): not available on this OS version yet - skipped."
else
  yesno "Aircraft (ADS-B) - needs a 1090 MHz dongle?" "${DO_ADSB:-y}" && DO_ADSB=y || DO_ADSB=n
fi
if [ "$DO_ADSB" = y ]; then
  yesno "  ...share with Flightradar24?"  "${DO_FR24:-y}" && DO_FR24=y || DO_FR24=n
  yesno "  ...share with FlightAware?"    "${DO_FA:-y}"   && DO_FA=y   || DO_FA=n
  yesno "  ...share with ADS-B Exchange?" "${DO_ADSBX:-y}" && DO_ADSBX=y || DO_ADSBX=n
  if [ "$DO_FR24" = y ]; then
    echo "  If you already have a Flightradar24 sharing key, enter it. Otherwise leave blank"
    echo "  and Flightradar24's own setup will create one with your email address."
    ask FR24_KEY "Flightradar24 sharing key (optional)" "${FR24_KEY:-}"
  fi
else DO_FR24=n; DO_FA=n; DO_ADSBX=n; fi
if [ "$AIS_ONLY" = y ]; then
  DO_AIS=y
else
  yesno "Ships (AIS) - needs a second dongle on 162 MHz?" "${DO_AIS:-n}" && DO_AIS=y || DO_AIS=n
fi
if [ "$DO_AIS" = y ]; then
  echo "  Optional: register at https://www.aiscatcher.org/addstation for a sharing key."
  ask AIS_KEY "aiscatcher.org sharing key (optional)" "${AIS_KEY:-}"
fi
[ "$DO_ADSB" = y ] || [ "$DO_AIS" = y ] || die "Nothing selected."
echo
echo "  Phone alerts (optional): SkyHarbor's watchdog can tell your phone when a radio drops."
echo "  Install the free ntfy app, subscribe to a topic name nobody could guess"
echo "  (e.g. skyharbor-yourcall-x7k2q9), and enter it here. Leave blank for no alerts."
ask NTFY_TOPIC "ntfy topic (optional)" "${NTFY_TOPIC:-}"
NTFY_TOPIC="${NTFY_TOPIC//[^A-Za-z0-9_-]/}"

cat > "$STATE" <<EOF
LAT='$LAT'
LON='$LON'
ALT_FT='$ALT_FT'
NAME='$NAME'
DO_ADSB='$DO_ADSB'
DO_FR24='$DO_FR24'
DO_FA='$DO_FA'
DO_ADSBX='$DO_ADSBX'
DO_AIS='$DO_AIS'
FR24_KEY='${FR24_KEY:-}'
AIS_KEY='${AIS_KEY:-}'
NTFY_TOPIC='${NTFY_TOPIC:-}'
EOF
chmod 600 "$STATE"
ok "Answers saved (re-running the installer will offer them as defaults)."

# ---- 2. base packages ---------------------------------------------------------
say "Step 2 of 7: updating the system (this can take a while)"
run apt-get update || die "apt update failed."
run env DEBIAN_FRONTEND=noninteractive apt-get -y full-upgrade || warn "Upgrade had problems; continuing."
run env DEBIAN_FRONTEND=noninteractive apt-get -y install rtl-sdr curl wget python3 ca-certificates uhubctl \
  || die "Could not install base packages."
ok "System up to date."

# ---- 3. label the dongles ------------------------------------------------------
dongle_serials() { rtl_test -t 2>&1 | sed -n 's/^ *\([0-9]*\): .*SN: *\([0-9A-Za-z]*\).*/\1 \2/p'; }
count_dongles()  { dongle_serials | wc -l; }
has_serial()     { dongle_serials | awk '{print $2}' | grep -qx "$1"; }

say "Step 3 of 7: labelling your SDR dongles"
for s in dump1090-fa ais-catcher fr24feed; do systemctl stop "$s" >/dev/null 2>&1; done
need_adsb=$([ "$DO_ADSB" = y ] && ! has_serial "$ADSB_SERIAL" && echo y || echo n)
need_ais=$([ "$DO_AIS" = y ] && ! has_serial "$AIS_SERIAL" && echo y || echo n)
if [ "$need_adsb" = n ] && [ "$need_ais" = n ]; then
  ok "Dongles already labelled - skipping."
else
  cat <<EOF
  Each dongle gets a permanent serial number so the software always picks
  the right one, no matter which USB port it is in:
     ADS-B (1090 MHz) = $ADSB_SERIAL      AIS (162 MHz) = $AIS_SERIAL
EOF
  if [ "$need_adsb" = y ]; then
    pause "UNPLUG every SDR dongle from the Pi."
    pause "Now plug in ONLY your ADS-B (1090 MHz) dongle."
    sleep 3
    [ "$(count_dongles)" -eq 1 ] || die "Expected exactly 1 dongle, found $(count_dongles). Run the installer again."
    echo y | rtl_eeprom -d 0 -s "$ADSB_SERIAL" >> "$LOG" 2>&1 || die "Could not write the serial number."
    pause "Unplug the ADS-B dongle, wait 5 seconds, and plug it back in."
    sleep 3
    has_serial "$ADSB_SERIAL" || die "The ADS-B dongle did not take the new serial. Run the installer again."
    ok "ADS-B dongle labelled $ADSB_SERIAL."
  fi
  if [ "$need_ais" = y ]; then
    if [ "$DO_ADSB" = y ]; then
      pause "Leave the ADS-B dongle plugged in, and now ALSO plug in your AIS (162 MHz) dongle."
    else
      pause "UNPLUG every SDR, then plug in ONLY your AIS (162 MHz) dongle."
    fi
    sleep 3
    idx=$(dongle_serials | awk -v a="$ADSB_SERIAL" '$2!=a {print $1; exit}')
    [ -n "$idx" ] || die "Could not find the AIS dongle. Run the installer again."
    echo y | rtl_eeprom -d "$idx" -s "$AIS_SERIAL" >> "$LOG" 2>&1 || die "Could not write the serial number."
    ok "AIS dongle labelled $AIS_SERIAL."
  fi
  pause "Unplug ALL dongles, wait 5 seconds, and plug them back in (any ports)."
  sleep 3
  dongle_serials | while read -r i s; do ok "Found dongle $i with serial $s"; done
fi

# ---- 4. aircraft: dump1090-fa + feeders ----------------------------------------
if [ "$DO_ADSB" = y ]; then
  say "Step 4 of 7: aircraft decoder (dump1090-fa)"
  if ! dpkg -s flightaware-apt-repository >/dev/null 2>&1; then
    run wget -q -O /tmp/fa-repo.deb \
      https://www.flightaware.com/adsb/piaware/files/packages/pool/piaware/f/flightaware-apt-repository/flightaware-apt-repository_1.3_all.deb \
      || die "Could not download the FlightAware repository package."
    run dpkg -i /tmp/fa-repo.deb || die "Could not install the FlightAware repository."
    run apt-get update
  fi
  run env DEBIAN_FRONTEND=noninteractive apt-get -y install dump1090-fa || die "Could not install dump1090-fa."
  sed -i -e "s/^RECEIVER_SERIAL=.*/RECEIVER_SERIAL=$ADSB_SERIAL/" \
         -e "s/^RECEIVER_LAT=.*/RECEIVER_LAT=$LAT/" \
         -e "s/^RECEIVER_LON=.*/RECEIVER_LON=$LON/" /etc/default/dump1090-fa
  systemctl enable dump1090-fa >/dev/null 2>&1; systemctl restart dump1090-fa
  ok "dump1090-fa running on the $ADSB_SERIAL dongle. Map: /skyaware/"

  if [ "$DO_FA" = y ]; then
    say "        FlightAware (PiAware)"
    run env DEBIAN_FRONTEND=noninteractive apt-get -y install piaware || die "Could not install PiAware."
    systemctl enable piaware >/dev/null 2>&1; systemctl restart piaware
    ok "PiAware installed."
  fi

  if [ "$DO_FR24" = y ]; then
    say "        Flightradar24"
    if ! command -v fr24feed >/dev/null 2>&1; then
      cat <<EOF
  Flightradar24's own setup runs next and may ask you questions:
    - email address / sharing key:  ${FR24_KEY:-your email, to get a new key}
    - receiver type: pick "ModeS Beast (TCP)" if offered, host 127.0.0.1, port 30005
    - MLAT: no
  Don't worry about the other answers - this installer fixes them afterwards.
EOF
      pause "Ready?"
      wget -q -O /tmp/fr24-install.sh https://fr24.com/install.sh || die "Could not download the Flightradar24 installer."
      bash /tmp/fr24-install.sh < /dev/tty || warn "Flightradar24's installer reported a problem."
    fi
    # FR24's installer can bring its own decoder; dump1090-fa owns the dongle instead.
    systemctl disable --now dump1090-mutability >/dev/null 2>&1 || true
    key="${FR24_KEY:-}"
    [ -z "$key" ] && key=$(sed -n 's/^fr24key="\{0,1\}\([^"]*\)"\{0,1\}/\1/p' /etc/fr24feed.ini 2>/dev/null | head -1)
    if [ -z "$key" ]; then
      warn "No Flightradar24 key yet. Run:  sudo fr24feed --signup   then run this installer again."
    else
      [ -f /etc/fr24feed.ini ] && cp /etc/fr24feed.ini /etc/fr24feed.ini.bak
      cat > /etc/fr24feed.ini <<EOF
receiver="beast-tcp"
fr24key="$key"
host="127.0.0.1:30005"
bs="no"
raw="no"
mlat="no"
mlat-without-gps="no"
EOF
      sed -i "s/^FR24_KEY=.*/FR24_KEY='$key'/" "$STATE"
      systemctl enable fr24feed >/dev/null 2>&1; systemctl restart fr24feed
      ok "Flightradar24 reads from dump1090-fa. MLAT off (required when feeding other networks)."
    fi
  fi

  if [ "$DO_ADSBX" = y ]; then
    say "        ADS-B Exchange"
    if [ ! -f /etc/default/adsbexchange ]; then
      cat <<EOF
  ADS-B Exchange's setup runs next and asks you questions. Answer:
    - name:       $NAME
    - latitude:   $LAT
    - longitude:  $LON
    - altitude:   ${ALT_FT}ft      (type the "ft")
    - input:      127.0.0.1:30005  (the default)
EOF
      pause "Ready?"
      curl -sSL -o /tmp/axfeed.sh https://www.adsbexchange.com/feed.sh || die "Could not download the ADS-B Exchange installer."
      bash /tmp/axfeed.sh < /dev/tty || warn "ADS-B Exchange's installer reported a problem."
    else
      ok "ADS-B Exchange already installed - keeping its settings."
    fi
  fi
else
  say "Step 4 of 7: aircraft - skipped"
fi

# ---- 5. ships: AIS-catcher -----------------------------------------------------
if [ "$DO_AIS" = y ]; then
  say "Step 5 of 7: ship decoder (AIS-catcher)"
  if ! command -v AIS-catcher >/dev/null 2>&1; then
    bash -c "$(curl -fsSL https://raw.githubusercontent.com/jvde-github/AIS-catcher/main/scripts/aiscatcher-install) _ -p" >> "$LOG" 2>&1 \
      || die "AIS-catcher install failed. See $LOG"
  fi
  [ -f /etc/AIS-catcher/config.json ] || die "AIS-catcher config not found."
  cp -n /etc/AIS-catcher/config.json /etc/AIS-catcher/config.json.orig 2>/dev/null
  python3 - "$AIS_SERIAL" "$LAT" "$LON" "${AIS_KEY:-}" "$NAME" <<'PY' || die "Could not configure AIS-catcher."
import json, sys
serial, lat, lon, key, name = sys.argv[1:6]
p = "/etc/AIS-catcher/config.json"
c = json.load(open(p))
c["input"] = "rtlsdr"
c["serial"] = serial
s = c.get("server")
if isinstance(s, list):
    s = s[0] if s else {}
    c["server"] = [s]
elif not isinstance(s, dict):
    s = {}
    c["server"] = s
s.update({"active": True, "port": s.get("port", 8100), "lat": float(lat), "lon": float(lon),
          "share_loc": True, "station": name})
c["sharing"] = True
if key:
    c["sharing_key"] = key
c["tcp_listener"] = [{"port": 10110, "msgformat": "NMEA", "timeout": 0}]
json.dump(c, open(p, "w"), indent=2)
PY
  mkdir -p /etc/systemd/system/ais-catcher.service.d
  printf '[Service]\nRestart=always\nRestartSec=10\n' > /etc/systemd/system/ais-catcher.service.d/restart.conf
  systemctl daemon-reload
  systemctl enable ais-catcher >/dev/null 2>&1; systemctl restart ais-catcher
  ok "AIS-catcher running on the $AIS_SERIAL dongle. Map on port 8100, NMEA on port 10110."
else
  say "Step 5 of 7: ships - skipped"
fi

# ---- 6. status page -------------------------------------------------------------
say "Step 6 of 7: SDR status page"
mkdir -p /opt/sdr-status
curl -fsSL -o /opt/sdr-status/sdr_status.py \
  https://raw.githubusercontent.com/WA7JH/pi-skyharbor-feeder/main/sdr_status.py \
  || die "Could not download the status page."
python3 - "$DO_ADSB" "$DO_AIS" "$ADSB_SERIAL" "$AIS_SERIAL" <<'PY'
import json, sys
adsb, ais, a_ser, s_ser = sys.argv[1:5]
d = []
if adsb == "y":
    d.append({"serial": a_ser, "name": "ADS-B", "band": "1090 MHz", "service": "dump1090-fa",
              "feed_port": 30003, "quiet_after": 30, "aircraft_json": "/run/dump1090-fa/aircraft.json"})
if ais == "y":
    d.append({"serial": s_ser, "name": "AIS", "band": "162 MHz marine VHF", "service": "ais-catcher",
              "feed_port": 10110, "quiet_after": 180, "aircraft_json": None})
json.dump(d, open("/opt/sdr-status/dongles.json", "w"), indent=2)
PY
cat > /etc/systemd/system/sdr-status.service <<'EOF'
[Unit]
Description=SDR status page (port 8095)
After=network.target

[Service]
ExecStart=/usr/bin/python3 /opt/sdr-status/sdr_status.py
DynamicUser=yes
# /var/cache/sdr-status: the Pi's saved copy of the SkyHarbor map
CacheDirectory=sdr-status
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
# AIS-catcher's settings are readable only by its own group (they hold sharing keys).
# Joining that group lets the home page see which ship networks are set up.
if getent group aiscatcher >/dev/null 2>&1; then
  mkdir -p /etc/systemd/system/sdr-status.service.d
  printf '[Service]\nSupplementaryGroups=aiscatcher\n' > /etc/systemd/system/sdr-status.service.d/ais-read.conf
fi
# Restart buttons on the status page: a small root service that restarts only the
# SkyHarbor feeder services when the page asks (see sdr_status.py --setup).
# The same setup turns on the watchdog: once a minute it checks every radio, power-cycles
# USB if one drops off, restarts stopped decoders, and logs it all.
python3 /opt/sdr-status/sdr_status.py --setup >/dev/null || warn "Restart buttons and watchdog could not be set up."
if [ -f /etc/skyharbor-watchdog.conf ]; then
  sed -i "s/^NTFY_TOPIC=.*/NTFY_TOPIC=${NTFY_TOPIC:-}/" /etc/skyharbor-watchdog.conf
  [ -n "${NTFY_TOPIC:-}" ] && ok "Watchdog phone alerts go to ntfy topic $NTFY_TOPIC."
fi
systemctl daemon-reload
systemctl enable sdr-status >/dev/null 2>&1; systemctl restart sdr-status
ok "SkyHarbor map and status page on port 8095."
# Home page at http://<pi>/ (lighttpd's web root comes with dump1090-fa). Never overwrite
# someone else's index.html; only a missing one or an earlier SkyHarbor one.
if [ -d /var/www/html ]; then
  if [ ! -e /var/www/html/index.html ] || grep -q SkyHarbor /var/www/html/index.html; then
    curl -fsSL -o /var/www/html/index.html \
      https://raw.githubusercontent.com/WA7JH/pi-skyharbor-feeder/main/www/index.html \
      && ok "SkyHarbor map at http://<this Pi>/"
  else
    warn "/var/www/html/index.html already exists, so it was left alone. SkyHarbor is on port 8095."
  fi
fi

# ---- 7. summary ----------------------------------------------------------------
IP=$(hostname -I 2>/dev/null | awk '{print $1}')
SUMMARY=/root/pi-sdr-feeder-summary.txt
{
echo "Pi SkyHarbor Feeder $SKYHARBOR_VERSION setup summary  ($(date))"
echo
echo "LOCAL PAGES (from any device on your network)"
echo "  SkyHarbor map:   http://$IP/   (also http://$IP:8095)"
echo "  SkyHarbor status: http://$IP:8095/status   (radios, every page, restart buttons)"
[ "$DO_ADSB" = y ]  && echo "  Aircraft map:    http://$IP/skyaware/"
[ "$DO_FR24" = y ]  && echo "  Flightradar24:   http://$IP:8754"
[ "$DO_AIS" = y ]   && echo "  Ship map:        http://$IP:8100"
[ "$DO_AIS" = y ]   && echo "  Ship data (NMEA, e.g. OpenCPN): $IP port 10110 (TCP)"
[ "$DO_ADSB" = y ]  && echo "  Aircraft data (BaseStation/SBS): $IP port 30003 (TCP)"
echo
echo "FINISH ON EACH WEBSITE (sign in first)"
if [ "$DO_FA" = y ]; then
  fid=""; for i in 1 2 3 4 5 6; do fid=$(cat /var/cache/piaware/feeder_id 2>/dev/null) && [ -n "$fid" ] && break; sleep 10; done
  if [ -n "$fid" ]; then
    echo "  FlightAware:  https://www.flightaware.com/adsb/piaware/claim/$fid"
  else
    echo "  FlightAware:  after reboot run  cat /var/cache/piaware/feeder_id  and open"
    echo "                https://www.flightaware.com/adsb/piaware/claim/<that id>"
  fi
  echo "                then in site settings set height ${ALT_FT} ft and turn MLAT on."
fi
if [ "$DO_ADSBX" = y ]; then
  axid=$(cat /usr/local/share/adsbexchange/adsbx-uuid 2>/dev/null)
  echo "  ADS-B Exchange: create a free account and link feeder ID ${axid:-<see /usr/local/share/adsbexchange/adsbx-uuid>}"
  echo "                  check it at https://www.adsbexchange.com/myip/"
fi
if [ "$DO_FR24" = y ]; then
  echo "  Flightradar24: your sharing key is in /etc/fr24feed.ini; it links to the email you signed up with."
fi
if [ "$DO_AIS" = y ]; then
  if [ -n "${AIS_KEY:-}" ]; then echo "  aiscatcher.org: sharing with your station key."
  else echo "  aiscatcher.org: sharing anonymously. Register at https://www.aiscatcher.org/addstation"
       echo "                  and run this installer again to add your key."; fi
fi
echo
echo "WATCHDOG"
echo "  Checks the radios every minute and power-cycles USB if one drops."
echo "  Events: Status page, Watchdog section, and /var/log/skyharbor-watchdog.log"
echo "  Settings (phone alerts etc.): /etc/skyharbor-watchdog.conf"
echo
echo "Keep this file. It is saved at $SUMMARY"
} | tee "$SUMMARY"
echo
say "Step 7 of 7: reboot"
echo "  After the reboot, open http://$IP/ for the SkyHarbor map. The radio buttons in its"
echo "  top bar should turn green within a minute."
if yesno "Reboot now?" y; then reboot; fi
