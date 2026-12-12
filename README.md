# WindDetector

Turns Govee holiday-light outlets off when it gets windy at Boulder Municipal Airport (KBDU),
and emails you about it.

| Time | What happens |
|---|---|
| 3:30pm | Emails a **prediction** from the forecast max gust for 4:30–9:30pm. Nothing is decided yet. |
| 4:35pm | Waits for the lawn plug to come online (up to `online_wait_seconds`), checks live wind, turns on the tree (≤ 20 mph) and inflatables (≤ 15 mph), and emails the decision. |
| 4:35–9:25pm, every 5 min | Checks the latest gust from the Weather Underground stations and KBDU and uses the highest one. Over 15 mph → inflatables off. Over 20 → tree off, then the lawn power (Christmas lights socket 2, the extension cord) off. Over 25 → house lights off. Emails you when anything is shut off. |
| 9:25pm | Turns the tree and inflatables off, before the Govee timer cuts the lawn power at 9:30. |

Outlets with `restore_after_minutes` (inflatables, tree, lawn power) **come back on after 30 minutes without a
reading over their limit**; lawn power is restored first so the lawn plug can reconnect. Others (house lights)
stay off for the rest of the night. You get an email each time something is shut off or comes back on.
If no station has a usable reading for `no_data_minutes` (15), you get an email and outlets with
`shutoff_without_data` (the inflatables) are turned off; when readings return you get another email and they come
back on after the usual 30 minutes of calm. Lawn outlets aren't turned on at 4:35 until wind data is available.
When the prediction says gusts will exceed the inflatables' limit (`fast_checks`) and they're on, each 5-minute run keeps
checking every `windy_check_seconds` (60) for up to `windy_run_seconds` (240, i.e. 4 checks), so the wind is checked about
every minute. A lock file stops runs from overlapping.
The "Christmas lights" plug (house + lawn power) keeps its Govee app timers (on 4:30pm, off 9:30pm). The lawn
plug has **no** Govee timers; outlets marked `"script_controlled": true` are switched on and off by the script.
If the Synology is down, the house and lawn lights still run on schedule but the tree and inflatables stay off.
Once the tree and inflatables are off, the extension cord to the lawn is de-energized too; the script
then stops trying to reach the (now unpowered) lawn plug.

Live wind comes from these sources, and the highest reading wins:
- your Weather Underground stations (`wu_stations`, each ignored if its reading is over 15 minutes old)
- the National Weather Service (`api.weather.gov`) for KBDU, the same airport sensor WindAlert shows
  for Boulder Muni (ignored if over 75 minutes old). WindAlert itself has no public API.

The forecast email uses the NWS forecast. Weather Underground API key: wunderground.com → profile → API Keys.

## Setup

1. **Govee API key**: Govee Home app → Profile → ⚙ Settings → *Apply for API Key*. It arrives by email.
2. **Yahoo app password** (for sending email): Yahoo Account Security → *Generate app password*.
   Your normal Yahoo password won't work over SMTP.
3. **Synology time zone** must be Mountain: Control Panel → Regional Options.
4. Copy this folder to the NAS, e.g. `/volume1/scripts/WindDetector`, then:
   ```sh
   cp config.example.json config.json
   chmod 600 config.json        # it holds your passwords
   ```
   Fill in `govee_api_key`, the Yahoo `password`, and the lawn plug's name (`LAWN PLUG NAME`, as it
   appears in the Govee app).
5. SSH into the NAS and verify:
   ```sh
   cd /volume1/scripts/WindDetector
   python3 winddetector.py list-devices   # confirms the plug names + socket instances
   python3 winddetector.py test-email
   python3 winddetector.py status         # forecast + latest gust, changes nothing
   python3 winddetector.py run --dry-run  # shows what a run would do right now
   ```
   `list-devices` should show `devices.capabilities.toggle  socketToggle1` / `socketToggle2` for
   each dual plug. If yours shows different names, add `"capability_type"` / `"instance"` to that
   outlet in `config.json`.
   Test control while the lights are on: `python3 winddetector.py off inflatables`, then `on inflatables`.
6. **Task Scheduler**: Control Panel → Task Scheduler → Create → Scheduled Task → User-defined script.
   - General: user `root` (or your admin user)
   - Schedule: run daily; first run time **15:00**, repeat **every 5 minutes**, last run time **21:30**
   - Task Settings → Run command:
     `python3 /volume1/scripts/WindDetector/winddetector.py run`

   Runs land on :00/:05. The prediction goes out at 3:30pm, the lights-on decision is at 4:35pm (cutoffs are set a minute early for slack)
   (`monitor_start`, after the lawn plug gets power at 4:30), and the 9:25pm run (`monitor_end`) turns
   the lawn outlets off before the Govee timer cuts their power at 9:30.
7. In the Govee app, delete the lawn plug's timers (the script replaces them).

Logs go to `winddetector.log`. Tonight's decisions are in `state.json`. Delete that file to reset today.
