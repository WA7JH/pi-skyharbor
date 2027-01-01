<p align="center"><img src="assets/skyharbor-logo.svg" width="160" alt="SkyHarbor logo"></p>

# Pi SkyHarbor Feeder

*Imagined by WA7JH · Built by Claude*

**One command turns a Raspberry Pi into an aircraft and ship tracking station.**

One cheap USB radio on 1090 MHz feeds **Flightradar24, FlightAware and ADS-B Exchange** at the same time. Add a second radio on 162 MHz and it also tracks **ships (AIS)**. A built-in status page tells you which radio is which, which helps a lot when you're up a ladder swapping antennas.

```
1090 MHz dongle ─► dump1090-fa ─┬─► Flightradar24
                                ├─► FlightAware
                                ├─► ADS-B Exchange
                                └─► local aircraft map + data on port 30003

 162 MHz dongle ─► AIS-catcher ─┬─► aiscatcher.org
   (optional)                   └─► local ship map + NMEA data on port 10110
```

Each piece is optional. Pick the networks you want.

---

## What you need

| Item | Notes |
|---|---|
| Raspberry Pi 3, 4 or 5 | with a good power supply |
| microSD card | 16 GB or larger |
| RTL-SDR dongle for aircraft | a 1090 MHz ADS-B stick (FlightAware Pro Stick, Nooelec, RTL-SDR Blog V4…) |
| 1090 MHz antenna | as high as you can get it |
| *Optional:* second RTL-SDR for ships | any RTL-SDR |
| *Optional:* marine VHF antenna | a marine VHF whip, or a 2 m ham vertical works well |
| Your location | latitude and longitude (right-click your house in Google Maps) |
| Antenna height above **sea level** | ground elevation + height of the antenna above ground, in feet |

---

## Setup: three steps

### 1. Flash the SD card

1. Install **Raspberry Pi Imager** from raspberrypi.com/software.
2. Choose your Pi model. For the operating system, choose **Raspberry Pi OS (other)**, then **Raspberry Pi OS (Legacy, 64-bit) Lite**. Its description says **Bookworm**.
   - **Why not the newest version (Trixie)?** FlightAware hasn't released its aircraft software for Trixie yet, so the aircraft part can't be installed on it. If you run the installer on Trixie anyway, it stops before changing anything and explains your options. It can still install ships (AIS) only. Bookworm still gets security updates, and SkyHarbor will support Trixie once FlightAware does.
3. Click **Edit settings** and set a username, password, Wi-Fi (if not using Ethernet), and **turn on SSH**.
4. Write the card, put it in the Pi, plug in your dongle(s), and power it on.

### 2. Connect to the Pi

From your computer (Terminal on Mac/Linux, PowerShell or PuTTY on Windows):

```
ssh yourusername@raspberrypi.local
```

### 3. Run the installer

```
curl -sSL -o install.sh https://raw.githubusercontent.com/WA7JH/pi-skyharbor/main/install.sh
sudo bash install.sh
```

Then answer the questions. The installer:

- asks for your location, antenna height, and which networks you want (and your time zone, if the Pi is still on UTC)
- **labels your dongles**: plug them all in at once (a powered USB hub is fine, and it doesn't matter if they share a serial number). It asks you to unplug the one for each job so it knows which is which, and writes a permanent ID into each, so the software always uses the right radio whichever USB port it's in
- installs each network's **official** software and connects them all to one decoder
- prints a summary with every link and ID you need, and saves it to `/root/pi-sdr-feeder-summary.txt`
- reboots

Takes about 20–30 minutes. Flightradar24's and ADS-B Exchange's own setup programs ask a few questions partway through, and the installer shows you exactly what to type before each one.

---

## After the reboot: claim your feeds

Each network needs one step on its website. The installer's summary gives you the exact links.

| Network | What to do |
|---|---|
| **FlightAware** | Open the claim link from the summary while signed in. Then on your stats page, open site settings, enter your antenna height, and turn on MLAT. |
| **ADS-B Exchange** | Create a free account and link the feeder ID from the summary. Check it at adsbexchange.com/myip. |
| **Flightradar24** | Your sharing key is linked to the email you signed up with. Sign in at flightradar24.com to see your stats. |
| **aiscatcher.org** | If you skipped the key, register at aiscatcher.org/addstation, then run the installer again and paste the key. |

Feeding usually gets you perks such as a free FlightAware Enterprise account and ad-free ADS-B Exchange. Check each site for current details.

---

## Your local pages

**Start at `http://PI/`**: it opens the SkyHarbor map. Replace `PI` with your Pi's address (shown at the end of the install).

| Page | Address |
|---|---|
| **SkyHarbor map**: aircraft (1090 and UAT 978) and ships together | `http://PI/` (or `http://PI:8095`) |
| **SkyHarbor status**: each radio, every page below, your networks, Restart buttons | `http://PI:8095/status` |
| GPS sky view and time server, if you've added a GPS | `http://PI:8095/gps` |
| Aircraft map (SkyAware) | `http://PI/skyaware/` |
| Flightradar24 feeder status | `http://PI:8754` |
| Ship map | `http://PI:8100` |
| Ship data for OpenCPN etc. (NMEA over TCP) | `PI` port `10110` |
| Aircraft data for other apps (BaseStation/SBS over TCP) | `PI` port `30003` |

Every SkyHarbor page has the same bar across the top: **Map · Status · Pages ▾**, then a small button for each radio (**1090**, **978**, **AIS**) that's green when it's hearing traffic, amber when it's plugged in but quiet, and red when it's unplugged. Tap one to jump to that radio's card. **Pages ▾** opens SkyAware, Flightradar24 and AIS-catcher inside SkyHarbor, under the same bar (at `http://PI:8095/view/...`), and has an **Open this page on its own** link.

### The SkyHarbor status page

Tap **Status** in the bar, or open `http://PI:8095/status`. Bookmark it on your phone before you go up on the roof. Below the radio cards it lists every page on your Pi, your networks with a link to your stats on each, and the data ports other apps connect to, each with a green or red dot showing whether it's answering.

- **Green (RECEIVING):** plugged in and hearing traffic.
- **Amber (no signal):** plugged in but hearing nothing. Check the antenna and cable.
- **Red (UNPLUGGED):** that dongle isn't connected. Unplug a USB cable and its card turns red within 2 seconds, which shows you which stick is which.

**How far you hear.** The 1090, 978 and AIS cards show the farthest aircraft or ship now, in the last hour and today, with its direction. Compare the numbers before and after you move an antenna, at a similar time of day. Only what your own antenna hears counts, and distances are in nautical miles from your station's location.

**Restart buttons.** Each radio card and each network has a **Restart** button for its program (dump1090-fa, dump978-fa, AIS-catcher, fr24feed, piaware or the ADS-B Exchange feeder). It asks first, and each one can be restarted once every 30 seconds. A small service on the Pi restarts only those programs. Anyone on your home network who can open the page can press them, so don't open port 8095 to the internet. If you installed before version 1.9.0, set the Restart and Update buttons up once with `sudo python3 /opt/sdr-status/sdr_status.py --setup` and then `sudo systemctl restart sdr-status`.

### USB ports: what's plugged in, data and power

The Status page has a picture of your Pi's four USB sockets with what's plugged into each. SkyHarbor reads which model it's on and draws that one: Pi 2 Model B, Pi 3 Model B or B+, Pi 4 Model B or Pi 5. The picture is as you look into the ports with the board flat.

**A USB hub** is drawn next to the Pi with all its sockets, and a cable to the port it's on. Its title says whether it's connected as USB 2 or USB 3. Either is fine for the radios, which are USB 2 themselves. The sockets are in the hub's own order. If they run the other way on yours, press **Flip**.

On a **Pi 4 Model B** there are two kinds of buttons, because disconnecting a stick and cutting its power are different things.

**Data On / Data Off** is on each port, and on each hub socket if the hub can switch them one at a time. It shuts out a failing stick without going up on the roof. Data On reconnects it and restarts its decoder.

- **Data Off doesn't cut the power.** The stick usually stays powered, and a shorted one can still affect the others.
- Data Off stays that way after a reboot, and the watchdog leaves that radio alone. Turn it back on before you run the installer again or use Radio setup for that stick.
- Turning off the port that a **hub** is on disconnects everything on the hub.
- A port with a USB drive or a network adapter on it can't be turned off.
- If something else has been plugged in since the page showed it, the port stays on and the page says so.
- If you move a radio from a port that's off to another one, the watchdog looks after it again.

**Pi USB power** cuts the power to all four of the Pi's sockets at once, because a Pi 4 has one power switch for them. That's what a hung stick needs.

- **If your hub has its own power supply, tick the box for it.** Its sticks only lose power when the Pi's USB and the hub's own supply are both off. After you press **Power off**, the page tells you to switch the hub off, wait 30 seconds, switch it on and press **Done**.
- Without a hub like that, the Pi turns USB off for 30 seconds and back on by itself.
- If you forget to press Done, USB comes back on by itself after 10 minutes. A reboot also turns it on.
- It isn't available if the Pi uses a USB drive or a USB network adapter.

Like the Restart buttons, anyone on your home network who can open the page can press these. Other models have no buttons. On a Pi 2 or 3, turning one port off can cut the power to all of them.

### Radio setup: replacing or adding a dongle

Open **Status → Radio setup** (or `http://PI:8095/radios`). Plug in the new dongle and it appears, highlighted, with buttons to make it the **Aircraft 1090**, **UAT 978** or **Ships AIS** radio. SkyHarbor asks first, writes the dongle's serial number, then tells you to unplug it and plug it back in (or offers to reboot the Pi). It also sets that job's program to start whenever the Pi boots. It won't change a dongle that's doing a job.

**Moving a spare dongle to another job?** If it has the same serial as a working radio, it's listed as **Idle**, and you can choose its new job right there.

**Several new dongles at once?** Plug them all in. New ones often share the serial `00000001`, so press **Give each its own number** and they become `SKY00001`, `SKY00002` and so on. Then choose a job for each, and unplug and replug them all once at the end. On a powered hub, unplug the hub from the Pi **and** from its own power for 5 seconds; a reboot isn't enough, because the hub keeps the dongles powered.

### Optional: APRS receive (144.39 MHz)

If you have a spare dongle and a 2 m antenna, SkyHarbor can show local APRS stations on its map. It's **receive only and local only**: nothing is transmitted, digipeated or sent to APRS-IS, so no callsign or passcode is needed.

1. `sudo python3 /opt/sdr-status/sdr_status.py --setup-aprs` (installs Dire Wolf and SkyHarbor's receive-only setup)
2. Plug in the dongle, open **Radio setup**, and make it the **APRS** radio.

APRS stations then appear as their own layer on the map, with an APRS card on the Status page.

### Optional: drones (FAA Remote ID)

Most drones that must be registered with the FAA broadcast their ID, position and altitude. With an **ESP32-S3** board on USB (for example a Seeed XIAO ESP32-S3, about $10, and a USB **data** cable), SkyHarbor shows them on its map. It's **receive only and local only**.

1. `sudo python3 /opt/sdr-status/sdr_status.py --setup-drones`
2. Plug the board into the Pi by its own USB port, with its antenna attached.
3. Open **Status**. After about 20 seconds the **Drones** card offers **Set up as drone receiver**. Press it and wait about a minute. **This erases whatever program is on the board**, so don't use one that's doing another job, such as a mesh radio.

Good to know:

- **Range is short**, often a few hundred metres, so height and a clear view matter.
- **No drone on the map doesn't mean no drone.** Some don't have to broadcast, and some don't comply. Wi-Fi Remote ID is heard on channel 6 only.
- **It isn't verified:** what you see is what the drone says about itself.
- **Pilot positions are hidden** unless you turn on **Show pilot positions** on the Drones card. Anyone who can open the page can then see them.
- Plug in only one ESP32-S3. With two, SkyHarbor won't guess which is the receiver.

### Optional: GPS and a time server (NTP)

With a USB GPS receiver, SkyHarbor shows the satellites overhead in 3D and can give your local network the time, even when the internet is down.

1. Plug in the GPS where its antenna has a clear view of the sky.
2. `sudo python3 /opt/sdr-status/sdr_status.py --setup-gps`
3. Open **GPS** in the bar (`http://PI:8095/gps`). The first fix can take a few minutes.
4. To use the time, set the NTP server on your devices to the Pi's address.

Good to know:

- **How accurate:** treat a USB GPS as good to about a tenth of a second, because USB doesn't carry the GPS's precise pulse (PPS). Internet time is better, so the Pi goes by that while it's there, and by the GPS when it isn't. The page says which. A GPS with PPS wired to the Pi isn't supported yet.
- **Don't rely on it for 911 dispatch, logging or other critical systems.** Those need a proper master clock.
- **Only your local network can use it** (private addresses such as 192.168.x.x). Turn it off on the GPS page. Don't forward port 123 to the Pi.
- **Which GPS:** one that says it's a GPS, such as a u-blox, is found by itself. For any other, setup lists the USB serial devices and asks. **Only choose one you're sure of:** opening the wrong one can reset a mesh radio or key a transmitter.
- **Blocked sky** marks where satellites are hardly heard, often a building, trees or a hill. It takes an hour or more, and helps you pick a spot for an antenna.
- **Unplugged, or USB power switched off by the watchdog?** It starts again by itself.
- Setup installs `chrony` in place of the Pi's usual time program. `sudo python3 /opt/sdr-status/sdr_status.py --remove-gps` undoes the rest and leaves chrony keeping the clock right from the internet.
- **It doesn't change your feeds.** Your station's location and MLAT stay as you set them.

### Updates

SkyHarbor can update itself. The **Updates** section at the bottom of the Status page shows your version and the newest one, with **Check now** and **Update now** buttons and a list of what's new. Turn on **Install updates automatically** and it installs new versions by itself (it checks GitHub twice a day). Updates only replace SkyHarbor's own program, never the feeders, and if a new version doesn't start, the previous one is put back automatically.

### Watchdog

SkyHarbor checks every radio once a minute. If one drops off USB, it turns the Pi's USB power off for 20 seconds and back on, then restarts the decoders. That's usually what a stuck radio needs, and on a Pi 4 a reboot doesn't do it, because the USB ports stay powered through a reboot. It also restarts a decoder that has stopped while its radio is still plugged in.

- **On a hub with its own power supply** (the box is ticked under USB ports on the Status page), the Pi can't cut a radio's power, so the watchdog leaves the Pi's USB power alone. It resets only the socket of the radio that dropped, if the hub can switch single sockets, and your other radios keep running. If that doesn't bring it back, the alert tells you to switch the hub's own power off and on. A Pi with a hub like that and a radio plugged straight into it gets the single-socket reset first for that radio, and the full power cycle after that. This works on a Pi 4; on other models the watchdog still switches the Pi's USB power.
- It waits 10 minutes between tries and stops after 3. Then it tells you the radio needs a hands-on check: the stick, its cable, or USB power.
- Every drop, power cycle and restart is listed in the **Watchdog** section of the Status page and in `/var/log/skyharbor-watchdog.log`, with the Pi's temperature and power flag at that moment.
- **Phone alerts:** run `sudo python3 /opt/sdr-status/sdr_status.py --add-phone` and scan the QR code with your phone. The page it opens walks you through the free ntfy app and a test. The installer offers this too. Your phone needs to be on the same home network for the setup, but not to get alerts. Run it again for another phone.
- **Keep your ntfy topic private.** Anyone who has it can read your alerts or send fake ones. It's in `/etc/skyharbor-watchdog.conf`.
- **The Alerts section of the Status page** shows what each radio sends alerts about, how it's doing and the last alert. **Send test alert** checks that they reach your phone.
- **Name your site** in the same section, for example Home or Work. Alerts then start with "Home Sky Harbor:", and the name is at the top of every page. If you have more than one Pi, give each a name. Alerts pass through ntfy's server, so don't use a street address.
- **What sends an alert, for every radio:** it drops off USB, its program won't stay running, or it stops hearing anything. You get another when it's working again. A drone receiver has the first two, but not silence. The time before a silent radio counts differs: 30 minutes for 1090, 3 hours for ships, 6 hours for APRS and 24 hours for UAT. Time that a radio is off or unplugged doesn't count, and a radio that has never heard anything doesn't send this one. Change them with `QUIET_ALERT_MINUTES_1090`, `QUIET_ALERT_MINUTES_AIS`, `QUIET_ALERT_MINUTES_APRS` and `QUIET_ALERT_MINUTES_978` in the same file (0 = never).
- Turn it off with `ENABLED=0` in the same file.
- **Radios that share a serial number:** if two have the same number as one of your jobs, it tells you once, and again if one of them drops off. It can't tell which is which, so it doesn't switch USB power for that. Give each its own number in Radio setup.
- **Its limits:** a hub with its own power supply keeps its dongles powered. To really cut their power, use **Pi USB power** on the Status page together with the hub's own switch. If the Pi runs from a USB drive or has a USB network adapter turned on, the watchdog never switches USB power, so it can't cut the Pi off. Anything else on the Pi's USB ports also loses power for those 20 seconds.
- It stays out of the way while Radio setup or the installer is writing to a dongle.

If the same radio keeps dropping, or several drop together, the usual cause is power: the Pi 4 shares about 1.2 A across all its USB ports, and an amplified stick or an LNA powered through the coax can push it over. A **powered USB hub** is the fix. Also check that stick's coax and connectors for water.

### The SkyHarbor map

Open `http://PI/`, or tap **Map** in the bar. One map shows everything your Pi hears, updated every 2 seconds:

- **Aircraft** are drawn by type, such as airliners, light aircraft and helicopters, in their airline's color. **UAT** in the label means it was heard on 978 MHz.
- **Large red aircraft with a ring:** aircraft squawking 7500 (hijacking), 7600 (radio failure) or 7700 (emergency), or sending an emergency without one of those codes: emergency, hijacking, radio failure, medical emergency, minimum fuel or downed aircraft. A red banner names them too. An aircraft goes back to normal as soon as it stops sending the emergency. **They show only while their layer is on.** With **Aircraft 1090** or **Aircraft UAT 978** unticked, the map gives no warning of an emergency heard only on that receiver. With both unticked, it gives no warning of any aircraft emergency.
- **Ships** are drawn by kind and turn to their heading.
- **Buoys** have their own shape, color and flashing light. They and AIS base stations (purple diamonds) are off by default.
- **APRS stations** and **purple drones,** if you've added those receivers.

The symbols are [CommsUnit](https://github.com/WA7JH/commsunit)'s. Turn off **Lights and motion** in the legend for a still map.

Tap any plane or ship for details and links to ADS-B Exchange, FlightAware or MarineTraffic. The checkboxes hide or show each kind, and your phone remembers your choice. The map only reads what your decoders already publish, so it doesn't change anything you feed.

**How old is it?** The bottom of the legend shows the age of each receiver's data, normally a second or two for aircraft. For ships it's the time since the last message, which can be many minutes when it's quiet. A ship fades after 10 minutes without a message and comes off the map after 30. If a decoder stops for more than 30 seconds, its aircraft come off the map and a message says which one. If the map loses contact with the Pi, everything turns gray and it says how long ago things were there.

**The map works without internet.** The Pi saves the map software and every piece of background map anyone looks at (in `/var/cache/sdr-status`, up to 500 MB, oldest removed first). After an area has been viewed once, it shows up even if your internet is down, and phones only need to reach the Pi. The legend shows how much is saved. Saved map pieces are refreshed after 30 days when the internet is available.

---

## Running it again

Running the installer again is safe. It offers your previous answers as defaults, re-applies settings, and skips anything already done. Use it to add a network later, add your aiscatcher.org key, or change your location. Radios you added later, such as UAT or APRS, stay as they are. FlightAware keeps your location on its website, so change it there too.

## Troubleshooting

| Problem | Try |
|---|---|
| The installer finds fewer dongles than you plugged in | Check the USB cables and the hub's power supply, then press Enter to look again. |
| A dongle still shows its old serial | It hasn't lost power. On a powered hub, unplug the hub from the Pi and from its own power for 5 seconds. |
| **Decoder not updating** on the map or a status card | That decoder has stopped, so its aircraft are left off the map. Press **Restart** on its card on the Status page. |
| "Farthest today" starts over at an odd hour, or log times are off | The Pi is in the wrong time zone. Run `sudo timedatectl set-timezone America/Los_Angeles` (with your own zone), then `sudo systemctl restart sdr-status`. |
| Radios keep dropping and coming back | See the Watchdog section of the Status page for when. Several radios dropping at once usually means USB power: use a powered USB hub, and check the coax and LNA of the radio that drops first. |
| A card on the status page stays red | That dongle isn't detected. Reseat the USB cable or try another port. A powered USB hub helps on a Pi 3. |
| Amber "no signal" for aircraft | Check the antenna connection. Aircraft are almost always in range, so this usually means a cable or antenna problem. |
| Amber "no signal" for ships | Normal if you're far from water or it's quiet. AIS traffic comes in bursts. |
| "Unknown name for this Pi" | SkyHarbor answers only to the Pi's IP address and home network names such as `raspberrypi.local`, so web sites can't use it through your browser. Use the IP address, or add your own name on a line of its own to `/etc/skyharbor/hosts`. |
| "Log space is nearly full" on the Status page, or `No space left on device` for a file in `/var/log` | Some Pis keep `/var/log` in a small space in memory. See what's using it with `sudo du -ah /var/log \| sort -h \| tail`. `sudo journalctl --rotate` and then `sudo journalctl --vacuum-size=10M` clear old system logs. Rotated logs, with names that end in `.1` or `.gz`, can be deleted too. |
| Something else | The full install log is in `/var/log/pi-sdr-feeder.log`. Check a service with `systemctl status dump1090-fa` (or `fr24feed`, `piaware`, `adsbexchange-feed`, `ais-catcher`, `sdr-status`). |

## Report a problem or ask for a feature

[Fill in a form on GitHub](https://github.com/WA7JH/pi-skyharbor/issues/new/choose). You need a free GitHub account. **Reports are public,** so leave out your location, sharing keys, feeder IDs, ntfy topic and IP addresses. For a security problem, [report it privately](https://github.com/WA7JH/pi-skyharbor/security/advisories/new) instead.

## Good to know

- **Flightradar24 MLAT is turned off.** Flightradar24 asks for this when you also feed other networks. FlightAware and ADS-B Exchange still do MLAT for your station.
- **Use a fresh SD card.** Old Pi24 (Flightradar24) images have a boot-partition problem that breaks system updates, and the installer warns you if it detects one.
- The installer stores your answers in `/etc/pi-sdr-feeder.conf` (readable by root only).
- **Works worldwide.** Flightradar24, FlightAware, ADS-B Exchange, AIS-catcher, aiscatcher.org and the OpenStreetMap background all work in any country, and the SkyHarbor map opens on your own station. 978 MHz UAT is used only in the United States.
- **Check your local rules.** Receiving ADS-B and AIS is legal in most countries, but a few restrict listening to these signals or sharing what you receive. You're responsible for following the rules where you live.

## Credits

This project glues together other people's work:
[dump1090-fa & PiAware](https://flightaware.com/adsb/piaware/) (FlightAware),
[fr24feed](https://www.flightradar24.com/share-your-data) (Flightradar24),
[ADS-B Exchange feed client](https://www.adsbexchange.com/),
[AIS-catcher](https://github.com/jvde-github/AIS-catcher) (jvde-github),
[Dire Wolf](https://github.com/wb2osz/direwolf) (WB2OSZ) for the optional APRS receive,
[ESP-IDF and esptool](https://github.com/espressif) (Espressif) for the optional drone receiver.
The SkyHarbor map uses [CommsUnit](https://github.com/WA7JH/commsunit)'s symbols and [Leaflet](https://leafletjs.com/) with the [OpenStreetMap](https://www.openstreetmap.org/copyright) map.
It downloads each one from its official source at install time. This project isn't affiliated with any of those networks.
The SkyHarbor logo's letters are drawn from [Space Grotesk](https://github.com/floriankarsten/space-grotesk) (SIL Open Font License).

Pi SkyHarbor Feeder is an independent hobby project. It isn't affiliated with Phoenix Sky Harbor International Airport or with any of the tracking networks above.

Imagined by WA7JH · Built by Claude. MIT license, except the drone receiver's firmware in `firmware/` and the map symbols and sky view in `symbols/`, which are GPL v3. The APRS symbol images are the [aprs.fi symbol set](https://github.com/hessu/aprs-symbols) by Heikki Hannikainen, OH7LZB, with their own terms.
