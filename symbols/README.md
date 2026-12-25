# Map symbols

The SkyHarbor map draws aircraft, ships, buoys, drones and APRS stations with [CommsUnit](https://github.com/WA7JH/commsunit)'s symbols.

| File | What it is |
|---|---|
| `mapdraw.js`, `mapdraw.css` | CommsUnit 3.67.0's own map drawing code, unedited |
| `aircraft.js` | Which symbol each aircraft gets, ported from CommsUnit's `Host.cs` |
| `sym0.png`, `sym1.png`, `sym2.png` | The aprs.fi APRS symbol set by Heikki Hannikainen, OH7LZB; see `APRS-SYMBOLS-COPYRIGHT.md` |

**License:** the code in this folder is under the GNU General Public License v3 (see `LICENSE` here). The APRS symbol images have their own terms. The rest of Pi SkyHarbor Feeder is under the MIT license, except the firmware in `firmware/`. The map page uses this code, so treat the page and this folder together as GPL v3 if you share them. If the folder isn't available, the page draws its own simple shapes instead.

**To update:** don't edit `mapdraw.js` or `mapdraw.css` here. Change the drawing in CommsUnit, copy its `src/mapdraw.js`, `src/mapdraw.css` and `src/sym*.png` over these, then put the new checksums in `SYMBOLS` in `sdr_status.py`. A Pi only uses a file that matches its checksum.
