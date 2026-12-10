# WindDetector

Turns Govee holiday-light outlets off when it gets windy at Boulder Municipal Airport (KBDU),
and emails you about it.

| Time | What happens |
|---|---|
| 3:30pm | Emails the forecast max gust for 4:30–9:30pm. If it's over 15 mph, the inflatables are kept off tonight. |
| 4:33–9:28pm, every 5 min | Checks the latest gust from the Weather Underground stations and KBDU and uses the highest one. Over 15 mph → inflatables off. Over 20 → tree off, then the lawn power (Christmas lights socket 2, the extension cord) off. Over 25 → house lights off. Emails you when anything is shut off. |

Anything shut off by wind **stays off for the rest of the night** (no inflating/deflating cycles).
The Govee app timers still handle the normal on/off times, so if the Synology is down your lights behave as before.
Once the tree and inflatables are off, the extension cord to the lawn is de-energized too; the script
then stops trying to reach the (now unpowered) lawn plug.

Live wind comes from two sources, and the higher reading wins:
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
   - Schedule: run daily; first run time **15:33**, repeat **every 5 minutes**, last run time **21:23**
   - Task Settings → Run command:
     `python3 /volume1/scripts/WindDetector/winddetector.py run`

   Starting at :33 makes the first check land at 4:33pm, just after the lawn plug turns on at 4:32.
   The forecast goes out on the first run (3:33pm).

Logs go to `winddetector.log`. Tonight's decisions are in `state.json`. Delete that file to reset today.

## Optional: stop the inflatables blipping on windy nights

When the forecast keeps the inflatables off, the Govee timer still turns them on at 4:32 and the script
turns them off at 4:33. To avoid that, remove the inflatables socket from the Govee app's 4:32 timer and
add `"script_turns_on": true` to the `inflatables` outlet in `config.json`. The script will then turn them
on at 4:33 only when allowed. Keep the 9:28 off timer as is.
