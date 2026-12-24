# Pi SkyHarbor Feeder: rules for Claude

This repo is public. It owns the **Raspberry Pi feeder**: the installer, radio setup, decoding, and feeds to outside services.

## Related repos

- `WA7JH/commsunit` (public) owns the map drawing: aircraft, ship, buoy and APRS symbols, colors and lights. It can read this feeder's aircraft (SBS, port 30003) and ship (NMEA, port 10110) feeds.
- Other related repos may be named in the Claude Project's instructions. If one is private, don't name it or copy its code here without asking Jamie.

## Working across repos

- When working from the Sky Harbor project, change only this repo. Treat related repos as read-only.
- When working from another project, treat this repo as read-only. Describe the change needed here instead of making it.
- Before building a feature, check whether a related repo already has it.
- Fix shared code in the repo that owns it, then sync it to the others. Don't keep a separately edited copy.
- When a feature could fit another project, ask Jamie whether to include it there.
- Tell Jamie when a change here means another project needs to sync or adapt, especially a change to ports, data formats or SDR serial numbers.

## Releases

- The version number is in two places that must match: `SKYHARBOR_VERSION` in `install.sh` and `VERSION` in `sdr_status.py`.
- Every bug fix comes with a test that fails without the fix. Run `python3 -m unittest discover tests` before pushing.
- For each update, add an entry at the top of `CHANGELOG.md` and push to GitHub. Say in it what was only tested with simulated radios. Jamie gets the code from GitHub, so don't make zip files.
- Assume the Pi may be hard to reach. Avoid changes that could leave one needing hands-on recovery, and say so if a step carries that risk.
