# Changelog

All notable changes to Pi SkyHarbor Feeder (formerly pi-sdr-feeder). Newest first.

## 2.16.6 — 2027-01-01

- **More Coast Guard ships are drawn as Coast Guard.** A ship whose name starts with CG now also counts when its AIS type is "other" (90 or higher), or when its name is one of the cutters CommsUnit lists. CG HEALY, which sends "other", was drawn as an ordinary vessel.
- The map's drawing code is now CommsUnit 3.95.2's (it was 3.95.0). The Pi downloads it once after the update. Until it has, the map shows simple shapes, then reloads by itself.
- Tested with simulated ships in Chrome, not on a real Pi.

## 2.16.5 — 2027-01-01

- **The map draws ships and the rest with CommsUnit 3.95.0's code** (it was 3.67.0).
- **Wing in ground craft have their own symbol,** with a wake, and a flashing red light above 30 knots. They were drawn as an ordinary vessel.
- **Ships hold still if your device is set to reduce motion:** that now covers all the color changes on their hulls.
- The Pi downloads the new drawing code once after the update. Until it has, the map shows simple shapes, then reloads by itself.
- Tested with simulated ships, aircraft and APRS stations in Chrome, not on a real Pi.

## 2.16.4 — 2026-12-31

- **Ships on the map fade after 10 minutes without a message,** so an old position doesn't look current. They return to full brightness when heard again, and still come off the map after 30 minutes. Buoys and base stations don't fade.
- Tested with simulated ships in Chrome, not on a real Pi.

## 2.16.3 — 2026-12-31

- **The USB ports picture shows a GPS as "GPS",** with its satellites in use or "No fix". It said "Device".
- **Turning off some other USB device no longer pauses the GPS's phone alerts.** Turning off the GPS's own socket, or its hub, still does.
- Tested with a simulated hub and GPS, not on a real Pi.

## 2.16.2 — 2026-12-31

**The Pi's logs no longer fill a small log space**

- **SkyHarbor let the system journal grow to 200 MB,** even on a Pi that keeps its logs in a 50 MB space in memory. That could fill up, and other programs then couldn't write their logs. The limit is now a third of the space there is, up to 200 MB.
- **A warning at the top of the Status page** when the log space or the Pi's card is nearly full.
- **Less noise:** the watchdog runs every minute, and the system log no longer records each start and finish. What it finds is still logged.
- Tested with simulated disks and the page in Chrome, not on a real Pi.

## 2.16.1 — 2026-12-29

**The watchdog leaves a powered hub's other radios alone**

- **It ignored the "has its own power supply" box.** When a radio on such a hub dropped off, it switched the Pi's USB power off for 20 seconds. That disconnected every radio on the hub, but the hub kept them powered, so the stuck one didn't get a power cut anyway.
- **Now it resets only the socket of the radio that dropped,** if the hub can switch single sockets. The others keep running.
- **If that doesn't help, or the hub can't do it,** your phone gets an alert that says to switch the hub's own power off and on, and how.
- **Check the box is right** under USB ports on the Status page. Until you change it, it shows what the hub says about itself, and some hubs are wrong. If it's ticked for a hub without its own supply, the watchdog no longer cuts that hub's power.
- Without a powered hub, and on Pis other than the Pi 4, nothing changes.
- Tested with a simulated Pi 4 and hub, not on a real one.

## 2.16.0 — 2026-12-29

**Add a USB GPS (optional)**

- **A GPS page with CommsUnit's 3D sky view:** Sky dome, From space and Flat, signal strength, Replay, Paths and Blocked sky, plus your position, grid square and height.
- **A time server (NTP) for your local network.** The Pi goes by internet time while there is any and by the GPS when there isn't. The page shows which, how accurate it is and which devices have asked, and has a switch to turn it off.
- **USB only for now, so the GPS's time is approximate:** treat it as good to about a tenth of a second. SkyHarbor measures the receiver's delay against internet time and takes it out.
- **Phone alerts** if a GPS that was working is unplugged, stops, or has no fix for 30 minutes.
- **To add it:** `sudo python3 /opt/sdr-status/sdr_status.py --setup-gps`. To undo it: `--remove-gps`. Without it, nothing changes on your Pi except one small file it downloads for the sky view.
- Tested with a pretend GPS, the real chrony time program and Chrome on a PC. Not tested on a real Pi or with a real GPS, and the setup command was only tested with pretend system commands. Try it first on a Pi you can reach.

## 2.15.0 — 2026-12-25

- **126 new APRS symbols on the map,** drawn by CommsUnit 3.67.0 in the same style as the aircraft and ships: buildings, services, weather, signs and more. Symbols without a new drawing look as before.
- **Hospitals, houses, schools and other buildings light their windows at night,** and campfires flicker. **Lights and motion** in the map's legend stops the flicker.
- Overlay letters, such as the F on a shelter, are drawn on the new symbols.
- The Pi downloads the new drawing code once after the update. Until it has, the map shows simple shapes, then reloads by itself.
- Tested with pretend APRS stations in Chrome, not on a real Pi or with a real APRS radio.

## 2.14.0 — 2026-12-24

- **Name your site.** Type a name such as Home, Work or the site's own name under **Alerts** on the Status page. Phone alerts then start with "Home Sky Harbor:" instead of the Pi's computer name.
- **The name is at the top of every page** and in the browser tab, so two Pis are easy to tell apart. A phone you set up afterward lists its alerts under that name (Android; on an iPhone, ntfy names them itself).
- **Without a name, alerts start with "Sky Harbor:"** and no longer include the Pi's computer name. If you have more than one Pi, give each a name.
- The station name that your feeder networks use doesn't change. Alerts pass through ntfy's server, so don't use a street address.
- Tested with a pretend ntfy server and the pages in Chrome, not on a real Pi or phone.

## 2.13.1 — 2026-12-24

- **The mouse wheel zooms the map one level per notch.** One notch used to jump 2 levels, and 3 or 4 on some mice. Turning the wheel further still keeps zooming.
- Tested in Chrome with the real map software and pretend wheel turns, not with a real mouse.

## 2.13.0 — 2026-12-24

**Alerts you can see and test**

- **The Status page has an Alerts section.** It lists each radio with what sets off a phone alert and how it's doing now, and shows the last alert and whether ntfy accepted it.
- **Send test alert** sends a message to your phone, and says why if it couldn't. ntfy accepting it doesn't prove it reached your phone, so check there.
- Your ntfy topic isn't shown, because anyone who has it can read your alerts.

**Set up a phone with a QR code**

- **The installer shows a QR code** that opens a setup page on the Pi: get the ntfy app, add SkyHarbor and send a test. On Android, one tap adds it. On an iPhone, you copy the topic and paste it into ntfy.
- **SkyHarbor picks a topic name that's hard to guess.** If you already have one, it stays.
- **To add a phone later,** run `sudo python3 /opt/sdr-status/sdr_status.py --add-phone`. The code works for 15 minutes, and the phone must be on the same home network.
- **Running the installer again no longer turns alerts off.** Leaving the topic blank used to clear it.

**Drones**

- **Phone alerts now cover the drone receiver:** if it drops off USB or stops sending, and when it's back. Hearing no drones is normal, so that doesn't count.
- The Drones card says where the receiver is, such as "Hub, socket 7".
- Setting up a real ESP32-S3 board from the Status page has now worked on a Pi 4 with Bookworm. Hearing a real drone hasn't been tested yet.

**For other apps**

- There's a new `alerts.json`. In `status.json`, `drones` has a new `places` list. Nothing was renamed or removed.
- Tested with a pretend ntfy server and with the pages in Chrome, not on a real Pi or phone. The QR codes were compared with another program's.

## 2.12.3 — 2026-12-24

- **Drone setup works on Raspberry Pi OS Bookworm.** `--setup-drones` stopped with "Unable to locate package esptool", because Bookworm doesn't have that program. SkyHarbor now installs its own copy, version 4.8.1, in `/opt/sdr-status/esptool`.
- If something can't be installed, it says what in plain words.
- The new install step was run on a PC, not on a Pi. Writing to a real board hasn't been tried yet.

## 2.12.2 — 2026-12-24

Fixes to the watchdog and phone alerts.

- **The watchdog no longer switches USB power if the Pi has a USB network adapter turned on.** That could have cut the Pi off from your network. It logs why, and tells you the radio needs a hands-on check. The built-in network port on a Pi 2 or 3 doesn't count.
- **No more false "hears nothing" alert when a radio comes back.** If a radio had been off or unplugged for hours, that time counted as silence. Now its silence is counted from when it's back. The same goes for the automatic restart of dump1090-fa.
- **A program that keeps crashing now sends an alert.** Because it was started again each time, a check could find it running and never count it as down. Three crashes in 15 minutes are now enough.
- **A radio that goes silent around a restart now sends an alert too.** SkyHarbor remembers which radios have ever heard something. Before, it only knew since the Status page last started.
- Tested with simulated radios, not on a real Pi.

## 2.12.1 — 2026-12-24

- **The Status page says whether a hub is connected as USB 2 or USB 3,** and only draws blue sockets for USB 3. A USB 3 hub on one of the Pi's black ports runs as USB 2, so it says that.
- In `ports.json`, each entry in `hubs` has a new `usb` field, 2 or 3. Nothing was renamed or removed.
- Tested with a simulated hub and with the page in Chrome, not on a real Pi.

## 2.12.0 — 2026-12-24

**A USB hub on the Status page**

- **A hub plugged into the Pi is drawn next to it,** with all its sockets and what's in each, and a cable to the Pi port it's on. Move the hub or a stick and the picture follows within seconds. A 7-port hub made of two chips is shown as one hub.
- **The radio cards say where each stick is,** such as "Hub, socket 3", instead of "1-1.2.1.3".
- **Flip** turns the hub's sockets around if they run the other way on yours. SkyHarbor remembers that for the hub, whichever port it's on.

**Data and power are now separate**

- **Each port has a green Data On or red Data Off button.** This was "Turn off". Data Off disconnects a stick, but it usually stays powered. Sockets on a hub have the button too, if the hub can switch them one at a time.
- **Pi USB power: a Power off button that really cuts the power,** to all four of the Pi's ports at once, for a stick that's hung. If your hub has its own power supply, it tells you when to switch that off and on. If not, the Pi does it all by itself. Then it says which radios came back.
- **USB can't stay off by accident.** It comes back on after 10 minutes by itself, and the watchdog checks that too. It's also on after a reboot. The button isn't offered if a USB drive or a network adapter is plugged in.
- The buttons work on a Pi 4 Model B. Other models show the picture only.
- **If all the radios are gone and a port is set to Data Off,** the page asks whether you moved the hub there.

**Phone alerts for every radio**

- **You now get an alert if any radio goes silent, or its program won't stay running,** and another when it's working again. Before, alerts came only when a radio dropped off USB, and only 1090 was checked for silence, without an alert.
- Each radio has its own limit: 30 minutes for 1090, 3 hours for ships, 6 hours for APRS and 24 hours for UAT. Change them with `QUIET_ALERT_MINUTES_1090`, `_AIS`, `_APRS` and `_978` in `/etc/skyharbor-watchdog.conf`, where 0 means never. A radio that hasn't heard anything since the Status page started isn't counted.

**For other apps**

- `ports.json` has new `hubs`, `power` and `hint` entries. In `status.json`, each radio has `usb_place` and `power_off`. Nothing was renamed or removed, but a radio whose port is off now has the label **USB DATA TURNED OFF** (it was **USB PORT TURNED OFF**), and there's a new one, **USB POWER IS OFF**.
- Tested with a simulated Pi 4 and hub, and with the page in Chrome. The buttons haven't been tried on a real Pi yet.

## 2.11.0 — 2026-12-24

Radio setup, for when two dongles share a serial number.

- **Every dongle that's plugged in now has its own row.** One that shared a serial with a working radio used to show up only in the red warning. Now it's listed as **Idle**, with its USB port and the job whose serial it has.
- **An idle dongle can be given a job in one step.** Before, you had to give it its own number first. If none of the dongles with that serial is in use, SkyHarbor can't tell which one has the job, so it lists them but won't change either that way.
- **The working dongle is now the one shown with the job.** When two shared a serial, the page could show the idle one's USB port.
- **Choosing a job also sets its programs to start when the Pi boots.** If UAT had been turned off, it used to stay off after the next reboot, and the watchdog left it alone. If a program isn't installed, the page says so.
- `radios.json` has a new `spare` list. Nothing was renamed or removed.
- Tested with simulated radios and with the page in Chrome, not on a Pi.

## 2.10.1 — 2026-12-24

Fixes from a review of 2.10.0.

- **The Status page now shows when the Pi stops answering.** After 10 seconds its cards turn gray and say how things **were**, and so do the radio buttons in the top bar on every page. Before, they stayed green.
- **UAT with no aircraft list no longer says RECEIVING.** If `skyaware978`, which writes the list, has stopped, the card says **decoder not updating** after 30 seconds.
- **UAT's Restart button also restarts `skyaware978`.** If that program had frozen, restarting only the decoder didn't help.
- **Setting the Pi's clock back no longer freezes the ships,** or makes a silent radio look like it's receiving.
- **Ship ages keep counting** if AIS-catcher stops.
- **For ships, the map's data age is now the time since the last message heard.** It used to be when AIS-catcher last answered, which looked fresh even if the radio heard nothing. Quiet spells are normal for ships, so a long one isn't marked as a fault.
- **The emergency banner says how long ago it was heard** if the map loses contact with the Pi.
- In `map.json`, the AIS entry in `sources` has a new `heard` field. Nothing was renamed or removed.
- Tested with simulated radios and decoders, with the pages in Chrome. AIS-catcher 0.70 itself was run without a radio.

## 2.10.0 — 2026-12-24

- **Old aircraft no longer show as current.** If a decoder stopped, the map kept showing the last aircraft it heard, for hours. Now, when a decoder's list is more than 30 seconds old, its aircraft come off the map and it says **decoder not updating**. The Status page says so too, and leaves out the old counts. 1090 and UAT are checked separately, and old aircraft no longer count toward the range records.
- **The map shows how old its data is,** for each receiver, at the bottom of the legend.
- **It's obvious when updates stop.** If the map hears nothing from the Pi for 10 seconds, everything on it turns gray and it says how long ago things were there. On a phone, the old message was hidden behind the top bar.
- **Pages, scripts and map data are compressed** when the browser or app can read that. The map's drawing code goes from 92 KB to 28 KB, which helps most on a slow connection.
- **New installs all get the same AIS-catcher, v0.70,** and the installer checks that it's exactly the expected file. Before, it installed whatever test build was newest that day. A Pi that already has AIS-catcher keeps the one it has.
- **The installer checks the Pi's time zone.** If it's still on UTC, it offers to set it, because "Farthest today" and the watchdog log go by the Pi's clock. To fix a Pi you've already set up, run `sudo timedatectl set-timezone America/Los_Angeles` (with your own zone), then `sudo systemctl restart sdr-status`.
- In `map.json` there's a new `sources` list, and in `status.json` each radio has `data_age` and `not_updating`. Nothing was renamed or removed.
- Tested with simulated decoders and radios in a desktop browser. AIS-catcher's install was tested on a PC, not on a Pi.

## 2.9.5 — 2026-12-24

- **The GitHub repository is now `WA7JH/pi-skyharbor`** (it was `pi-skyharbor-feeder`). The installer, updates and links use the new name. The old one still forwards, so a Pi on an earlier version can update as usual. The project is still called Pi SkyHarbor Feeder.
- **Security problems can be reported privately** on GitHub, with a link on the page where you choose a form.
- Nothing else changed.

## 2.9.4 — 2026-12-24

- **Running the installer again no longer drops UAT and APRS.** It used to rebuild the list of radios with only 1090 and AIS, so the others lost their status cards and the watchdog stopped looking after them. If that happened to you, run the installer again with that dongle plugged in and it's put back.
- **A new location now reaches ADS-B Exchange.** Run the installer again and it updates the latitude, longitude and height there too, then restarts that feeder. Its other settings aren't touched.
- **A station name with an apostrophe, like O'Brien, no longer breaks the saved answers.**
- **Web sites can no longer use SkyHarbor through your browser.** SkyHarbor now answers only to the Pi's IP address and home network names such as `raspberrypi.local`. **If you open it by a domain name of your own,** for example through a proxy, you'll see "Unknown name for this Pi". Use the IP address, or add the name on a line of its own to `/etc/skyharbor/hosts`.
- **New on GitHub:** forms to report a problem or ask for a feature, and SkyHarbor's tests now run on every change.
- Nothing changed in `status.json` or `map.json`, the ports or the SDR serial numbers.
- Tested with simulated radios and settings only.

## 2.9.3 — 2026-12-23

- **Updated the map's drawing code to CommsUnit 3.59.1's.** The map should look the same. The new code only adds support for a ship type picked by hand in CommsUnit, which SkyHarbor doesn't send.
- The Pi downloads the new file once. Until it has it, the map draws its simple shapes.
- Nothing changed in `status.json` or `map.json`.

## 2.9.2 — 2026-12-23

- **The Status page now warns when SDRs share a serial number,** with the USB ports they're on and a link to Radio setup, where **Give each its own number** fixes it.
- **The watchdog now notices when one of them drops off.** Before, it saw the other one and thought nothing was wrong. It logs and alerts for radios that share a job's serial: once when it first sees them, and again if one goes. It can't tell which is which, so it doesn't switch USB power for that.
- When two share a serial, the radio card shows the USB port of the one in use.
- Nothing is renumbered unless you press the button.
- In `status.json`, there's a new `shared` list. Nothing in it was renamed or removed.
- Tested with simulated radios only.

## 2.9.1 — 2026-12-23

Three fixes to the USB port buttons (Pi 4 Model B).

- **A radio moved off a port you turned off is watched again.** Before, if it later dropped off its new port, the watchdog ignored it and sent no alert.
- **A missing radio is no longer marked as turned off when something else is plugged in where it was.** That hid a real fault. It still counts as part of the port if nothing is there.
- **Turn off now only turns off what the page showed you.** If something else has been plugged in since, including on a hub, the port stays on and the page says so. An empty port can still be turned off, so a stick that keeps reconnecting can be shut out.
- In `ports.json`, each port has a new `id` field. Nothing in it was renamed or removed, and SDR serial numbers aren't touched.
- Tested with a simulated Pi 4 only.

## 2.9.0 — 2026-12-22

- **The USB ports picture now matches your Pi.** SkyHarbor reads the model and draws its sockets where they really are, with what's plugged into each: Pi 2 Model B, Pi 3 Model B and B+, Pi 4 Model B and Pi 5. The heading names the model.
- **Turning a port off still works on a Pi 4 Model B only.** The other models show the picture without buttons. On a Pi 2 or 3, turning one port off can cut the power to all of them.
- Port numbers now mean the same on every model: 1 and 2 are next to the network port (top, bottom), 3 and 4 are the other pair. A Pi 4's numbers haven't changed.
- The socket positions come from other people's published notes. Tested with simulated Pis only. Any other model, such as a Pi 400, doesn't show the section.

## 2.8.0 — 2026-12-22

- **New on the Status page: USB ports (Pi 4 Model B).** A picture of the Pi's four USB sockets shows what's plugged into each one, and each has a **Turn off** and **Turn on** button. Use it to shut out a stick that's failing when the Pi is hard to reach.
- **It asks first** when turning a port off would stop aircraft, ships or another device. Turning a port back on restarts its decoder.
- **A port you turn off stays off** after a reboot or a USB power cycle, and the watchdog doesn't treat its radio as dropped.
- **Off means disconnected, not unpowered.** A Pi 4 can only cut power to all four ports together, so a shorted stick can still affect the others.
- **A stick that's plugged in but doesn't answer** now shows as "Something that doesn't answer" instead of an empty port. The watchdog checks once a minute.
- A port with a USB drive or a network adapter on it can't be turned off.
- Tested with a simulated Pi 4 only, not a real one yet. Other Pi models don't show the section.

## 2.7.0 — 2026-12-22

- **The map now shows emergencies sent without an emergency squawk.** An aircraft can report an emergency, hijacking, radio failure, medical emergency, minimum fuel or a downed aircraft without squawking 7500, 7600 or 7700. It now gets the same large red symbol, ring and banner, on 1090 and UAT.
- **The label, banner and popup say what it means,** such as "Medical emergency", in place of the aircraft's ordinary squawk. If it also squawks 7500, 7600 or 7700, that code decides the wording.
- It clears when the aircraft stops sending it. As before, it shows only while its layer is on.
- **It's what the aircraft sends, not proof of an emergency.** A medical flight can send "Medical emergency" as routine.
- In `map.json`, each aircraft has a new `emergency` field, as the decoder gives it. Nothing in it was renamed or removed.

## 2.6.1 — 2026-12-22

- **Turning off an aircraft layer now hides its emergencies too,** as in CommsUnit 3.54.0. An aircraft sending 7500, 7600 or 7700 shows only while the layer it was heard on, **Aircraft 1090** or **Aircraft UAT 978**, is ticked. Before, it always showed.
- **With the layer off, there is no warning of an aircraft emergency:** no red aircraft and no banner. Your browser remembers an unticked box, so check the legend if you rely on the warning.
- An aircraft heard on both stays in the banner while either box is ticked. Ticking a box brings its emergencies and the banner back at once.
- With the layer on, nothing changes, and turning off labels still doesn't hide an emergency.

## 2.6.0 — 2026-12-22

- **The map now uses [CommsUnit](https://github.com/WA7JH/commsunit)'s symbols.** Aircraft are drawn by type, from a Cessna or a PC-12 to a helicopter with the right number of rotor blades, in their airline's color. Ships are drawn by kind, including Washington State Ferries, Kitsap Transit fast ferries and the Coast Guard. Drones and APRS stations have their own symbols too.
- **Buoys look like buoys,** with the right shape, color and flashing light for their kind. A buoy shows its kind after its next report, usually within 3 minutes. They're still off until you tick **Buoys & base stations**.
- **Strobes, beacons, landing lights, ship lights and contrails.** Turn off **Lights and motion** in the legend for a still map.
- **Aircraft types come from the list that FlightAware's decoder already keeps on the Pi,** so nothing is looked up online. An aircraft that isn't in it is drawn by the category it sends. The popup shows the type.
- An aircraft heard on 978 MHz still has UAT in its label, but it's no longer amber.
- **The symbols download once, in the background,** and stay on the Pi. If they can't be downloaded, the map uses the old shapes and tries again every minute.
- **License:** the symbols are in their own folder, `symbols/`, under GPL v3. The rest of SkyHarbor stays MIT, except the drone receiver's firmware.
- `map.json` has more about each aircraft and ship. Nothing in it was renamed or removed.

## 2.5.0 — 2026-12-22

- **Emergency squawks stand out on the map.** An aircraft sending 7500 (hijacking), 7600 (radio failure) or 7700 (emergency) turns red and larger, with a flashing ring and a label that says what the code means. Before, the code was only in the popup.
- **A red banner** at the top of the map names the aircraft. **Show on map** goes to it.
- An emergency always shows, even with its aircraft layer or the labels turned off.
- The code is what the aircraft sends. A pilot can set one by mistake, so it isn't proof of an emergency.

## 2.4.4 — 2026-12-22

- **CommsUnit can now show how fast a drone is climbing or descending** when it reads this feeder's drone list, `http://PI:8095/map.json`. Each drone has its climb rate (`vr`) in feet a minute, or null when the drone doesn't send one.
- The SkyHarbor map looks and works the same.

## 2.4.3 — 2026-12-22

- **Tidied the comments in the two drone files,** `remoteid.py` and the receiver's `main.c`. Nothing works differently.
- The drone receiver's program is the same, so boards don't need to be set up again.

## 2.4.2 — 2026-12-22

- **Raspberry Pi 2 and 3 (and the original Model B): the watchdog no longer risks the wired network.** If `uhubctl` wasn't installed, it reset the USB hub that also carries wired Ethernet. Now it leaves that hub alone and says so once in the event list (and by phone alert, if you use them). Its tries begin when `uhubctl` is installed, which setup normally does for you.
- **Each radio has its own count of power cycles.** Before, all radios shared one count, so a second radio dropping gave a dead one more tries, and the power kept being cut for the radios that still worked. Now a radio that has used its tries (`MAX_CYCLES`, normally 3) gets no more until it's back.
- **One bad position can't set a distance record.** The same report could still be listed 10 seconds later and confirm itself. Now two different reports have to agree. A ship counts once its position has changed at least slightly, so a moored one can take a few minutes to appear.
- A wrong record already set today stays until midnight on the Pi's clock.
- Added tests: `python3 -m unittest discover tests`.

## 2.4.1 — 2026-12-22

- **CommsUnit can now tell how old a drone's position is** when it reads this feeder's drone list, `http://PI:8095/map.json`. The list now has the Pi's time (`ts`), and each drone has the time its position was heard (`ts`), both in milliseconds since 1970. Before, a position up to a minute old looked new.
- The SkyHarbor map looks and works the same. Pilot positions and operator IDs still stay out of the list unless **Show pilot positions** is on.

## 2.4.0 — 2026-12-22

- **Optional drone tracking.** With an ESP32-S3 board on USB (such as a Seeed XIAO ESP32-S3, about $10), SkyHarbor shows drones that broadcast FAA Remote ID over Wi-Fi or Bluetooth. Install it with `sudo python3 /opt/sdr-status/sdr_status.py --setup-drones`.
- **Set the board up from the Status page:** plug it in and press **Set up as drone receiver** on the new Drones card. It asks first, because this erases whatever program is on the board, and it never does it by itself.
- **Drones on the map** as their own layer, with ID, type, altitude, height and speed, plus a **DRONE** button in the bar. A drone fades after 15 seconds without a new position and goes after a minute.
- **Pilot positions are hidden** until you turn on **Show pilot positions** on the Drones card. Until then the map page doesn't receive them at all.
- **Receive only, local only:** nothing is sent to a drone or to any network. Remote ID isn't verified, range is short, and not every drone broadcasts it, so an empty map doesn't mean no drones.
- Tested with a simulated receiver; not yet tried with a real board or a real drone.

## 2.3.0 — 2026-12-22

- **How far you hear.** The 1090, 978 and AIS cards on the Status page show the farthest aircraft or ship **now**, in the **last hour** and **today**, in nautical miles with its direction and name. Handy when you change an antenna or a filter.
- Only what your own antenna hears counts. Aircraft positions worked out by a network (MLAT) or repeated by a ground station (TIS-B, ADS-R) are left out, as are buoys and base stations. A position has to show up twice, close together, so one bad report can't set a record.
- Today's record is kept through restarts and updates, and starts again at midnight on the Pi's clock.
- Distances are measured from the station location in dump1090-fa (or AIS-catcher), so check that it's right.

## 2.2.1 — 2026-12-22

- **The watchdog is back.** Version 2.0.0 was built from an older copy and left out everything 1.10.0 added, so 2.0.0, 2.1.0 and 2.2.0 have no watchdog, no phone alerts and no Watchdog section. This release restores all of it. If you had it set up, your settings and ntfy topic are still in `/etc/skyharbor-watchdog.conf` and are used again.
- It now watches the **APRS** radio too.
- It waits while Radio setup or the installer is writing to a dongle, so it can't restart a decoder or cut the power partway through.
- **A Pi that runs from a USB drive never has its USB power switched**, because that would stop the Pi.
- **Raspberry Pi 2 and 3:** only the USB sockets are switched, so a wired network connection stays up. **Raspberry Pi 5:** its USB sockets are switched too.
- If the watchdog had given up on one dead radio and a different one drops, it tries again for the new one.
- On a hub with its own power supply, the watchdog can only reconnect the dongles, not cut their power. The event list says so.

## 2.2.0 — 2026-12-22

- **Plug in every dongle at once**, on a powered USB hub if you like, even if they all came with the same serial number (new ones are often all `00000001`). SkyHarbor now tells dongles apart by USB port instead of by serial.
- **Give each its own number:** when dongles share a serial, Radio setup offers one button that numbers them `SKY00001`, `SKY00002` and so on. A radio that's already doing its job keeps its serial and keeps running.
- **Set up several in one go:** choose a job for each dongle, then unplug and replug them once at the end. Radio setup shows which ones are still waiting for that.
- **The installer** no longer asks for dongles one at a time. Plug them all in; it numbers any that match, then asks you to unplug the one for each job so it knows which is which. Spare dongles are left numbered, ready for Radio setup.
- Every serial is read back from the dongle after it's written.
- "Other SDRs detected" on the Status page lists every spare dongle, even when they share a serial.
- On a powered hub, dongles stay powered while the Pi reboots, so a new serial needs the hub's own power unplugged too. The page and installer now say so.

## 2.1.0 — 2026-12-22

- **Optional APRS receive** on 144.39 MHz, for builders with a spare dongle and a 2 m antenna. Install it with `sudo python3 /opt/sdr-status/sdr_status.py --setup-aprs`, plug in the dongle, and make it the **APRS** radio on the Radio setup page.
- **Receive only, local only:** rtl_fm feeds Dire Wolf with a configuration that never transmits, digipeats or forwards anything to APRS-IS. No callsign or passcode is needed.
- **APRS stations on the SkyHarbor map**, as their own layer: callsigns, mobiles drawn as arrows along their course, and a popup with speed, course, altitude, comment, how long ago it was heard and the station that relayed it. Stations stay on the map for 2 hours after they were last heard. Every APRS position format is understood, including Mic-E from mobiles.
- An **APRS** card on the Status page (packets a minute, stations heard in the last hour, Restart button) and an **APRS** button in the bar.
- Dire Wolf's daily packet logs are kept in `/var/log/skyharbor-aprs` for two weeks.

## 2.0.0 — 2026-12-22

- **Radio setup page** (`http://PI:8095/radios`, linked from the Status page and the Pages menu): replace or add a dongle without the command line. It lists every RTL-SDR the Pi sees with its job, serial, USB port and state, and highlights a new, unlabelled one. When a job has lost its radio, it suggests the new dongle is the replacement.
- **One click to label it** for Aircraft 1090, UAT 978 or Ships AIS. SkyHarbor explains what it will do and asks first, then pauses that job's program, writes the serial number, and starts the program again. A checklist shows when to unplug and replug the dongle, with a **Reboot the Pi instead** button for receivers that are hard to reach.
- Safe by design: it only labels a dongle that isn't labelled yet, refuses while two dongles share a serial or the job already has a radio, and re-checks everything before writing. As with the Restart buttons, the page only passes the request to SkyHarbor's small root service.
- A job labelled for the first time (for example adding UAT 978) gets its own card on the Status page automatically.
- "Other SDRs detected" on the Status page links to Radio setup.

## 1.10.0 — 2026-12-21

- **Watchdog.** Once a minute SkyHarbor checks that every radio is still on USB and its decoder is running.
  - **A radio drops off USB** (missing for 2 checks in a row): it turns the Pi's USB power off for 20 seconds, back on, and restarts every decoder. It waits at least 10 minutes between tries and stops after 3, then tells you the radio needs a hands-on check. It starts again once every radio is back.
  - **A decoder stops** while its radio is plugged in: it restarts that decoder (at most every 5 minutes).
  - **The 1090 radio goes silent** for 15 minutes while plugged in: it restarts dump1090-fa (at most every 30 minutes).
  - **Every event is logged** with the time, the Pi's power flag (`vcgencmd get_throttled`) and its temperature, in `/var/log/skyharbor-watchdog.log` and in a new **Watchdog** section on the Status page. That shows whether drops line up with power dips, heat or cold nights.
  - **Phone alerts** through ntfy (free) when a radio drops, comes back, or needs a hands-on check. Put your topic in `/etc/skyharbor-watchdog.conf`; the installer asks for it.
  - Settings are in `/etc/skyharbor-watchdog.conf` (`ENABLED=0` turns it off). Setup never overwrites that file.
- **System log kept across reboots** (journald `Storage=persistent`, up to 200 MB), so what happened before a reboot can still be read with `journalctl -b -1`.
- **Hardware watchdog:** the Pi reboots itself if it locks up completely (`RuntimeWatchdogSec=15s`; takes effect after the next reboot).
- **uhubctl** is installed so the Pi can switch its USB power. On a Pi 4 all four ports are switched together, and a reboot alone doesn't cut USB power, which is why a stuck radio can stay stuck through a reboot.
- Updating from 1.9.x: press **Update now** on the Status page. The update runs the setup that turns the watchdog on.

## 1.9.2 — 2026-12-17

- **Aircraft and ships grouped.** On the Status page, "Pages on this Pi", "Your networks" and "Data for other apps" are each split into **Aircraft** and **Ships**, and so is the bar's **Pages ▾** menu.
- **Plane Finder:** its local map and statistics page (port 30053) is in Pages, shown inside SkyHarbor, and Plane Finder is in Your networks with a Restart button, when pfclient is installed.
- **OpenSky Network** is in Your networks, with a Restart button, when its feeder is installed.
- **Update checks find new versions straight away.** SkyHarbor now asks GitHub for its newest commit and reads the files at that commit, so GitHub's few-minute file cache can't hide a new release.

## 1.9.1 — 2026-12-17

- **ShipXplorer** appears in "Your networks", with a Restart button, when its feeder (sxfeeder) is installed. ShipXplorer is AirNav's ship network; sxfeeder takes AIS-catcher's ships over a local UDP port (34995) and forwards them.
- AirNav Radar is now detected by its settings file (`/etc/rbfeeder.ini`).

## 1.9.0 — 2026-12-17

- **Updates from the Status page.** A new Updates section shows your version and the newest one on GitHub, with **Check now** and **Update now** buttons and a "What's new" list. SkyHarbor checks twice a day, and an **Update** badge appears in the bar when a new version is out.
- **Install updates automatically** (off until you turn it on): SkyHarbor installs new versions by itself. Updates only replace SkyHarbor's own program, never FlightAware, Flightradar24 or the other feeders. The old version is kept, and put back automatically if the new one doesn't start.
- **AirNav Radar** appears in "Your networks", with a Restart button, when its feeder (rbfeeder) is installed.
- The one-time setup now also stops Linux's TV-tuner driver from grabbing the radios at boot (takes effect after the next reboot).
- Updating from 1.8.0: run the update command once by hand (below); after that the page can update itself.
  `curl -fsSL -o /opt/sdr-status/sdr_status.py https://raw.githubusercontent.com/WA7JH/pi-skyharbor-feeder/main/sdr_status.py && python3 /opt/sdr-status/sdr_status.py --setup && systemctl restart sdr-status` (as root)

## 1.8.0 — 2026-12-15

- **The map is the home screen.** `http://PI/` (and `http://PI:8095/`) opens the SkyHarbor map.
- **One header bar on every page**, including SkyAware, Flightradar24 and AIS-catcher: the logo and version, **Map · Status · Pages ▾**, a small button for each radio (1090, 978, AIS) and the Pi's name and time. Each radio button is green (hearing traffic), amber (plugged in, quiet) or red (unplugged) and shows how busy it is; tap one to jump to that radio's card. It wraps neatly on a phone.
- **Home and Status are one page** at `http://PI:8095/status`: the radio cards, every page on the Pi, your networks with their stats links, and the data ports. The old `/home` address opens it.
- **Pages ▾** opens SkyAware 1090 and 978, Flightradar24 and AIS-catcher inside SkyHarbor (`http://PI:8095/view/...`), under the same bar. Their own files aren't changed. Inside one, the menu also has "Open this page on its own".
- **Restart buttons** on each radio card and each network: dump1090-fa, dump978-fa, AIS-catcher (which also covers aiscatcher.org, AIShub and aprs.fi), fr24feed, piaware and the ADS-B Exchange feeder. Each asks first, and each service can be restarted once every 30 seconds. The page can't restart or run anything else: it asks a small root service (`skyharbor-restart`) that only knows those services. Anyone on your home network who can open the page can press them.
- Existing installs set up the Restart buttons once with `sudo python3 /opt/sdr-status/sdr_status.py --setup`; the installer does this itself. It also points `http://PI/` at the map.

## 1.6.0 — 2026-12-12

- **SkyHarbor logo:** the "SH" monogram with a plane overhead and a wave beneath. It's the browser-tab icon and sits beside the name on the status page, map and home page, and heads the README.
- Logo files in `assets/`: `skyharbor-logo.svg` (full) and `skyharbor-icon.svg` (simplified for small sizes). The Pi also serves them at `/logo.svg` and `/favicon.svg` on port 8095.

## 1.5.1 — 2026-12-12

- Home page: **AIShub** and **aprs.fi** appear in "Your networks" when AIS-catcher is set up to send to them, with a green or red dot for whether AIS-catcher is running. SkyHarbor only checks the host names in AIS-catcher's settings; keys and passwords are never shown.
- Installer: the status page joins the `aiscatcher` group so it can read AIS-catcher's settings, which only that group can read. Existing installs can add it with:
  `printf '[Service]\nSupplementaryGroups=aiscatcher\n' | sudo tee /etc/systemd/system/sdr-status.service.d/ais-read.conf` (after `sudo mkdir -p /etc/systemd/system/sdr-status.service.d`), then `sudo systemctl daemon-reload && sudo systemctl restart sdr-status`.

## 1.5.0 — 2026-12-10

- SkyHarbor map: opens on your own station instead of Puget Sound. Until the Pi knows its location it opens on a world view.
- Installer: on Raspberry Pi OS Trixie it now stops **before changing anything** and explains why. FlightAware hasn't released dump1090-fa and PiAware for Trixie yet, so it points you to the Bookworm image (Raspberry Pi OS (Legacy, 64-bit) Lite) and offers a ships-only (AIS) install, which does work on Trixie. Other unexpected versions still get a warning and a choice. Testers can skip the check with `sudo SKYHARBOR_ANY_OS=1 bash install.sh`.
- README: exact Raspberry Pi Imager steps for the Bookworm image and why, a note that SkyHarbor works worldwide (UAT 978 is US-only), and a reminder to check local rules on receiving and sharing ADS-B and AIS.

## 1.4.0 — 2026-12-05

- SkyHarbor map: **saved on the Pi.** The Pi keeps its own copy of the map software (Leaflet) and of every OpenStreetMap background tile anyone views, in `/var/cache/sdr-status` (capped at 500 MB, oldest removed first; tiles refreshed after 30 days). Areas viewed once keep working when the internet is down, and phones and PCs only need to reach the Pi. The map legend shows how much is saved.
- Tiles are fetched one at a time as they're viewed, never bulk-downloaded, with a User-Agent that identifies SkyHarbor, per OpenStreetMap's tile usage policy.
- Installer: the status service gets a cache folder (`CacheDirectory=sdr-status`).

## 1.3.0 — 2026-12-05

- New **SkyHarbor home page** at `http://PI/` (also `http://PI:8095/home`). It lists every local page (status, SkyHarbor map, SkyAware 1090 and 978, Flightradar24 feeder, AIS-catcher), the data ports other apps connect to, and a stats link for each network you feed. A green or red dot shows whether each one is answering, checked every 10 seconds. Items only appear when that software is installed.
- Status page and map: "Home" link in the header.
- Installer: puts the home page at `http://PI/` (it never replaces an `index.html` that isn't SkyHarbor's) and lists the home page and map in the setup summary.

## 1.2.1 — 2026-12-05

- SkyHarbor map: the background map now comes from OpenStreetMap, darkened to match. CARTO's dark map, used in 1.2.0, started requiring an API key and showed "API KEY REQUIRED" instead of streets.

## 1.2.0 — 2026-12-05

- New **SkyHarbor map** at `http://PI:8095/map`: 1090 MHz aircraft, 978 MHz UAT aircraft (marked "UAT") and AIS ships on one dark map, refreshed every 2 seconds. Tap anything for details and links out; checkboxes toggle each layer. Buoys and AIS base stations are a separate layer, off by default.
- Status page: "Map" link in the header.
- Read-only: the map uses the decoders' existing aircraft files and AIS-catcher's built-in web server. Nothing you feed changes.

## 1.1.2 — 2026-12-05

- Status page: header and browser tab back to "SkyHarbor" (reverts the 1.1.1 header change).

## 1.1.1 — 2026-12-05

- Status page: header and browser tab now read "Pi SkyHarbor" to match the project name.

## 1.1.0 — 2026-12-05

- New name: **Pi SkyHarbor Feeder** (repository `WA7JH/pi-skyharbor-feeder`, formerly `pi-sdr-feeder`). Old links redirect to the new address.
- Status page: "SkyHarbor" header with the version number, and a credit line.
- Installer: shows the name and version on its welcome screen, in its log and in the setup summary.
- README: credit line and a note that the project isn't affiliated with Phoenix Sky Harbor Airport or the tracking networks.
- Existing installs keep working: settings, log and summary file locations are unchanged.

## 1.0.3 — 2026-12-05

- Status page: fixed the AIS card showing 0 messages. AIS sentences start with "!", the same character as dump978-fa's status line, so 1.0.1 and 1.0.2 skipped every AIS message. The "!" filter now applies to the UAT card only.

## 1.0.2 — 2026-12-05

- Status page: the UAT (978 MHz) card now shows ground-station messages and aircraft messages separately, so you can tell at a glance whether you're hearing FAA ground stations or only passing UAT aircraft.
- Status page: counts complete message lines, so a message split across two network reads is no longer counted twice or missed.

## 1.0.1 — 2026-12-04

- Status page: no longer counts the status line dump978-fa sends when a program connects, so a 978 MHz (UAT) card can't show "RECEIVING" before any real traffic arrives.

## 1.0.0 — 2026-12-03

First public release.

- One-command installer (`install.sh`) for a fresh Raspberry Pi OS Lite 64-bit (Bookworm).
- Guided dongle labelling: writes serial `00001090` to the ADS-B dongle and `00000162` to the AIS dongle so each program always uses the right radio.
- Aircraft: dump1090-fa as the single decoder, feeding Flightradar24 (Beast TCP, MLAT off), FlightAware (PiAware) and ADS-B Exchange.
- Ships: AIS-catcher with aiscatcher.org sharing, ship map on port 8100 and NMEA on port 10110, auto-restart.
- SDR status page on port 8095 showing which dongle is plugged in and receiving.
- End-of-install summary with claim links and feeder IDs, saved to `/root/pi-sdr-feeder-summary.txt`.
- Safe to re-run; previous answers become the defaults.
