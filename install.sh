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
#     curl -sSL -o install.sh https://raw.githubusercontent.com/WA7JH/pi-skyharbor/main/install.sh
#     sudo bash install.sh
#
#  Safe to run again: it re-applies settings and skips work that is done.
#  It only uses each network's own official installer.
# =============================================================================
set -u

SKYHARBOR_VERSION=2.13.0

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
# Keep the answers for the next run. %q quotes each one, so a name like O'Brien can be read back.
save_answers() {
  local v
  ( umask 077
    for v in LAT LON ALT_FT NAME DO_ADSB DO_FR24 DO_FA DO_ADSBX DO_AIS FR24_KEY AIS_KEY NTFY_TOPIC; do
      printf '%s=%q\n' "$v" "${!v:-}"
    done > "$STATE" )
  chmod 600 "$STATE"
}

# A Pi left on UTC starts SkyHarbor's "today" records and its log times at the wrong hour. Raspberry Pi
# Imager normally sets the time zone, so only ask when it's still UTC.
check_timezone() {
  local tz new matches
  tz=$(timedatectl show -p Timezone --value 2>/dev/null)
  case "$tz" in
    ""|UTC|Etc/UTC|UCT|Etc/UCT|Universal|Etc/Universal|Zulu|Etc/Zulu|GMT|Etc/GMT) ;;
    *) ok "Time zone: $tz"; return 0 ;;
  esac
  echo "  This Pi's clock is on UTC, so \"today\" on the Status page would start at the wrong hour."
  echo "  Enter your time zone, such as America/Los_Angeles, or a nearby big city to search for."
  while true; do
    ask new "Time zone (leave blank to stay on UTC)" ""
    new="${new// /_}"
    [ -z "$new" ] && { ok "Time zone: staying on UTC."; return 0; }
    matches=$(timedatectl list-timezones 2>/dev/null | grep -iF -- "$new")
    # The whole name, whatever its capitals, or the only one that fits
    tz=$(grep -ixF -- "$new" <<< "$matches" || true)
    [ -z "$tz" ] && [ -n "$matches" ] && [ "$(wc -l <<< "$matches")" -eq 1 ] && tz="$matches"
    if [ -n "$tz" ]; then
      if run timedatectl set-timezone "$tz"; then ok "Time zone: $tz"
      else warn "Could not set the time zone. Later, run:  sudo timedatectl set-timezone $tz"; fi
      return 0
    elif [ -n "$matches" ]; then
      echo "  Which one? Enter it in full:"; head -12 <<< "$matches" | sed 's/^/    /'
    else
      echo "  No time zone matches that. Try the nearest big city."
    fi
  done
}

# AIS-catcher: every install gets this version, checked against these SHA-256 sums.
# To move to a newer one, change them all together and test it on a Pi first.
AIS_VERSION=v0.70
AIS_COMMIT=8833c64b3da0c42e9a724b9bd13eaab2fffadcca       # what v0.70 is, in case the tag is ever moved
AIS_SCRIPT_SHA=2b231f72e12c09b09d365ec679d1a4f741ffd3d1e1b073c16bcf647c4d0bedb3
ais_package_sha() {   # ais_package_sha bookworm_arm64  -> prints the package's sum, or nothing if there isn't one
  case "$1" in
    bookworm_arm64) echo 6828911344adb50d7d72c607fe020692efd26867613323fecabd3a2e64838782 ;;
    bookworm_armhf) echo 87f6686469ceeecec25f338b528d51a8d0a9ba4ec880e33e7e9bb53975061766 ;;
    trixie_arm64)   echo bae57565b6597667b2b4864ddc9b623948879b41b00b8c66cee47e4e3ac708cd ;;
    trixie_armhf)   echo 21194741d2b946e3e1471999992be935a1765e0744aebafcc956a1d74a396bdb ;;
  esac
}
fetch_checked() {   # fetch_checked URL SHA256 FILE
  curl -fsSL --retry 2 -o "$3" "$1" || { echo "Could not download $1"; return 1; }
  echo "$2  $3" | sha256sum -c --quiet - || { echo "Not the expected file: $1"; return 1; }
}
install_aiscatcher() {
  local dir system sum package rc
  local repo=https://github.com/jvde-github/AIS-catcher
  dir=$(mktemp -d) || return 1
  system="${VERSION_CODENAME:-unknown}_$(dpkg --print-architecture)"
  sum=$(ais_package_sha "$system")
  echo "AIS-catcher $AIS_VERSION for $system"
  fetch_checked "https://raw.githubusercontent.com/jvde-github/AIS-catcher/$AIS_COMMIT/scripts/aiscatcher-install" \
    "$AIS_SCRIPT_SHA" "$dir/install" || { rm -rf "$dir"; return 1; }
  if [ -n "$sum" ]; then
    package="ais-catcher_debian_$system.deb"
    fetch_checked "$repo/releases/download/$AIS_VERSION/$package" "$sum" "$dir/$package" || { rm -rf "$dir"; return 1; }
    # Its installer always downloads the newest test build. Give it the file just checked instead.
    sed -i "s#$repo/releases/download/Edge/#file://$dir/#" "$dir/install"
    grep -q "file://$dir/" "$dir/install" || { rm -rf "$dir"; return 1; }
    bash "$dir/install" -p -b "$AIS_VERSION" < /dev/null; rc=$?      # -b: what it builds if the package won't install
  else
    bash "$dir/install" -b "$AIS_VERSION" < /dev/null; rc=$?         # no package for this system, so build that version
  fi
  rm -rf "$dir"
  return "$rc"
}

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
check_timezone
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
echo "  Phone alerts (optional): SkyHarbor can tell your phone when a radio drops off,"
echo "  stops or goes silent. It shows a QR code for your phone at the end."
# A topic from an earlier install stays. SkyHarbor picks one if there isn't any.
NTFY_TOPIC="${NTFY_TOPIC//[^A-Za-z0-9_-]/}"
if grep -qs '^NTFY_TOPIC=.' /etc/skyharbor-watchdog.conf; then
  yesno "Phone alerts are already set up. Add another phone?" n && DO_PHONE=y || DO_PHONE=n
else
  yesno "Set up phone alerts?" y && DO_PHONE=y || DO_PHONE=n
fi

save_answers
ok "Answers saved (re-running the installer will offer them as defaults)."

# ---- 2. base packages ---------------------------------------------------------
say "Step 2 of 7: updating the system (this can take a while)"
run apt-get update || die "apt update failed."
run env DEBIAN_FRONTEND=noninteractive apt-get -y full-upgrade || warn "Upgrade had problems; continuing."
run env DEBIAN_FRONTEND=noninteractive apt-get -y install rtl-sdr curl wget python3 ca-certificates uhubctl \
  || die "Could not install base packages."
ok "System up to date."

# ---- 3. label the dongles ------------------------------------------------------
# The status page program does the labelling, so it's downloaded here. It tells dongles apart
# by USB port, so they can all be plugged in at once even if they share a serial.
SDR_STATUS=/opt/sdr-status/sdr_status.py

say "Step 3 of 7: labelling your SDR dongles"
mkdir -p /opt/sdr-status
curl -fsSL -o "$SDR_STATUS" \
  https://raw.githubusercontent.com/WA7JH/pi-skyharbor/main/sdr_status.py \
  || die "Could not download the status page."
# Linux's TV-tuner driver grabs RTL-SDRs that are plugged in; keep it away from them.
printf 'blacklist %s\n' dvb_usb_rtl28xxu rtl2832 rtl2830 rtl2832_sdr > /etc/modprobe.d/skyharbor-rtl-blacklist.conf
for m in rtl2832_sdr dvb_usb_rtl28xxu rtl2832 rtl2830; do modprobe -r "$m" >/dev/null 2>&1; done
# On a re-run, keep the watchdog away while dongles are unplugged (the setup in step 6 turns it back on).
systemctl stop skyharbor-watchdog.timer skyharbor-watchdog.service >/dev/null 2>&1
# Before stopping anything: a radio that's already doing its job keeps its serial.
python3 "$SDR_STATUS" --number-radios >> "$LOG" 2>&1
for s in dump1090-fa ais-catcher fr24feed; do systemctl stop "$s" >/dev/null 2>&1; done
cat <<EOF
  Each dongle gets a permanent serial number so the software always picks
  the right one, no matter which USB port it is in:
     ADS-B (1090 MHz) = $ADSB_SERIAL      AIS (162 MHz) = $AIS_SERIAL
EOF
JOBS=()
[ "$DO_ADSB" = y ] && JOBS+=(1090)
[ "$DO_AIS" = y ] && JOBS+=(ais)
python3 "$SDR_STATUS" --assign-radios "${JOBS[@]}" < /dev/tty || die "The dongles aren't all labelled. Run the installer again."
ok "Dongles labelled."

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
      FR24_KEY="$key"; save_answers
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
      # Already installed: keep its settings, but pass on a new location or height.
      python3 "$SDR_STATUS" --set-adsbx-location "$LAT" "$LON" "$ALT_FT" >> "$LOG" 2>&1
      case $? in
        0) ok "ADS-B Exchange already installed. Its location is up to date." ;;
        3) systemctl restart adsbexchange-feed adsbexchange-mlat >> "$LOG" 2>&1 \
             && ok "ADS-B Exchange now has your new location." \
             || warn "ADS-B Exchange has your new location, but didn't restart. See $LOG" ;;
        *) warn "ADS-B Exchange's location could not be checked. See $LOG" ;;
      esac
    fi
  fi
else
  say "Step 4 of 7: aircraft - skipped"
fi

# ---- 5. ships: AIS-catcher -----------------------------------------------------
if [ "$DO_AIS" = y ]; then
  say "Step 5 of 7: ship decoder (AIS-catcher)"
  if ! command -v AIS-catcher >/dev/null 2>&1; then
    install_aiscatcher >> "$LOG" 2>&1 || die "AIS-catcher install failed. See $LOG"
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
# Radios added later (UAT, APRS) stay on the list.
python3 "$SDR_STATUS" --set-radios "${JOBS[@]}" >> "$LOG" 2>&1 || die "Could not write the list of radios. See $LOG"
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
# Only fill in a topic, never replace or clear one: that would turn alerts off.
if [ -n "${NTFY_TOPIC:-}" ] && grep -qs '^NTFY_TOPIC=$' /etc/skyharbor-watchdog.conf; then
  sed -i "s/^NTFY_TOPIC=$/NTFY_TOPIC=$NTFY_TOPIC/" /etc/skyharbor-watchdog.conf
fi
systemctl daemon-reload
systemctl enable sdr-status >/dev/null 2>&1; systemctl restart sdr-status
ok "SkyHarbor map and status page on port 8095."
# Home page at http://<pi>/ (lighttpd's web root comes with dump1090-fa). Never overwrite
# someone else's index.html; only a missing one or an earlier SkyHarbor one.
if [ -d /var/www/html ]; then
  if [ ! -e /var/www/html/index.html ] || grep -q SkyHarbor /var/www/html/index.html; then
    curl -fsSL -o /var/www/html/index.html \
      https://raw.githubusercontent.com/WA7JH/pi-skyharbor/main/www/index.html \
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
  fid=""; for _ in 1 2 3 4 5 6; do fid=$(cat /var/cache/piaware/feeder_id 2>/dev/null) && [ -n "$fid" ] && break; sleep 10; done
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
echo "  Settings: /etc/skyharbor-watchdog.conf"
echo "  Phone alerts, or another phone: sudo python3 /opt/sdr-status/sdr_status.py --add-phone"
echo
echo "Keep this file. It is saved at $SUMMARY"
} | tee "$SUMMARY"
if [ "$DO_PHONE" = y ]; then
  echo
  say "Phone alerts"
  python3 /opt/sdr-status/sdr_status.py --add-phone || warn "Phone alerts could not be set up. Try again later with:  sudo python3 /opt/sdr-status/sdr_status.py --add-phone"
fi
echo
say "Step 7 of 7: reboot"
echo "  After the reboot, open http://$IP/ for the SkyHarbor map. The radio buttons in its"
echo "  top bar should turn green within a minute."
if yesno "Reboot now?" y; then reboot; fi
