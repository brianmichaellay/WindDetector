#!/usr/bin/env python3
"""Wind-based shutoff for Govee Christmas light outlets.

Wind data comes from the NWS (api.weather.gov) for Boulder Municipal Airport (KBDU).
Outlets are controlled through the Govee Developer API (v2).

Schedule `winddetector.py run` every 5 minutes on the Synology. Each run:
  * sends the forecast email once per day, `forecast_lead_minutes` before lights_on
  * between monitor_start and monitor_end, checks the latest gust and turns
    outlets off when they exceed their threshold (they stay off for the night)

Other commands: forecast, status, list-devices, test-email, off <outlet>, on <outlet>
Python 3.8+ standard library only (works with DSM 7's built-in python3).
"""
import argparse
import json
import logging
import logging.handlers
import os
import re
import smtplib
import ssl
import sys
import uuid
from datetime import datetime, timedelta
from email.message import EmailMessage
from urllib.request import Request, urlopen

HERE = os.path.dirname(os.path.abspath(__file__))
GOVEE_BASE = "https://openapi.api.govee.com/router/api/v1"
NWS_BASE = "https://api.weather.gov"

log = logging.getLogger("winddetector")


# ---------------------------------------------------------------- helpers

def http_json(url, headers=None, body=None, timeout=20):
    data = json.dumps(body).encode() if body is not None else None
    req = Request(url, data=data, headers=headers or {}, method="POST" if data else "GET")
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def parse_hhmm(s):
    return datetime.strptime(s, "%H:%M").time()


def parse_iso(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def to_mph(value, unit):
    if value is None:
        return None
    if unit.endswith("km_h-1"):
        return value * 0.621371
    if unit.endswith("m_s-1"):
        return value * 2.236936
    if unit.endswith("kt") or unit.endswith("knot"):
        return value * 1.150779
    raise ValueError("Unknown wind unit: %s" % unit)


_DURATION = re.compile(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?")


def parse_valid_time(s):
    """NWS validTime like '2026-12-09T23:00:00+00:00/PT2H' -> (start, end)."""
    start_s, dur_s = s.split("/")
    start = parse_iso(start_s)
    days, hours, mins = (int(x or 0) for x in _DURATION.fullmatch(dur_s).groups())
    return start, start + timedelta(days=days, hours=hours, minutes=mins)


def today_at(t):
    """Today's date at local time t, as an aware datetime."""
    return datetime.combine(datetime.now().date(), t).astimezone()


# ---------------------------------------------------------------- weather (NWS)

def nws_headers(cfg):
    return {"User-Agent": cfg["nws_user_agent"], "Accept": "application/geo+json"}


def get_forecast(cfg):
    """Max forecast gust and sustained wind (mph) between lights_on and lights_off today."""
    points = http_json("%s/points/%s,%s" % (NWS_BASE, cfg["latitude"], cfg["longitude"]),
                       nws_headers(cfg))
    grid = http_json(points["properties"]["forecastGridData"], nws_headers(cfg))["properties"]
    start = today_at(parse_hhmm(cfg["lights_on"]))
    end = today_at(parse_hhmm(cfg["lights_off"]))

    def window_max(series):
        vals = []
        for v in series["values"]:
            s, e = parse_valid_time(v["validTime"])
            if v["value"] is not None and s < end and e > start:
                vals.append(to_mph(v["value"], series["uom"]))
        return max(vals) if vals else None

    return {"gust": window_max(grid["windGust"]), "speed": window_max(grid["windSpeed"]),
            "start": start, "end": end}


# METAR wind group, e.g. 24008KT, 25010G16KT, VRB03KT
_METAR_WIND = re.compile(r"\b(?:\d{3}|VRB)(\d{2,3})(?:G(\d{2,3}))?KT\b")


def observation_wind(obs):
    """Max of gust/sustained wind (mph) for one observation, or None.

    The raw METAR is preferred: NWS often leaves the parsed fields empty for the newest report.
    """
    m = _METAR_WIND.search(obs.get("rawMessage") or "")
    if m:
        return to_mph(int(m.group(2) or m.group(1)), "kt")
    gust = to_mph(obs["windGust"]["value"], obs["windGust"]["unitCode"])
    speed = to_mph(obs["windSpeed"]["value"], obs["windSpeed"]["unitCode"])
    vals = [v for v in (gust, speed) if v is not None]
    return max(vals) if vals else None


def get_station_gust(cfg):
    """(mph, observed_at) from the newest NWS station observation with wind data, or None if stale.

    Uses the reported gust; when the station reports no gust, uses sustained wind.
    """
    features = http_json("%s/stations/%s/observations?limit=5" % (NWS_BASE, cfg["station"]),
                         nws_headers(cfg))["features"]
    for f in features:
        obs = f["properties"]
        wind = observation_wind(obs)
        if wind is None:
            continue
        observed_at = parse_iso(obs["timestamp"]).astimezone()
        age = datetime.now().astimezone() - observed_at
        if age > timedelta(minutes=cfg["max_observation_age_minutes"]):
            log.warning("Latest %s observation is stale (%s old)", cfg["station"], age)
            return None
        return wind, observed_at
    log.warning("No recent %s observation has wind data", cfg["station"])
    return None


def get_wu_gust(cfg, station_id):
    """(mph, observed_at) from a Weather Underground personal station, or None if offline/stale."""
    url = ("https://api.weather.com/v2/pws/observations/current?stationId=%s&format=json&units=e"
           "&numericPrecision=decimal&apiKey=%s" % (station_id, cfg["wu_api_key"]))
    with urlopen(Request(url), timeout=20) as resp:
        body = resp.read().decode()
    if not body.strip():  # HTTP 204: station hasn't reported recently
        log.warning("Weather station %s has no current data", station_id)
        return None
    obs = json.loads(body)["observations"][0]
    observed_at = parse_iso(obs["obsTimeUtc"]).astimezone()
    age = datetime.now().astimezone() - observed_at
    if age > timedelta(minutes=cfg["wu_max_age_minutes"]):
        log.warning("Weather station %s reading is stale (%s old)", station_id, age)
        return None
    vals = [v for v in (obs["imperial"]["windGust"], obs["imperial"]["windSpeed"]) if v is not None]
    return (max(vals), observed_at) if vals else None


def get_wind_readings(cfg):
    """[(source label, mph, observed_at)] from every source currently available."""
    sources = [("%s (%s)" % (name, sid), lambda c, sid=sid: get_wu_gust(c, sid))
               for sid, name in cfg.get("wu_stations", {}).items()]
    sources.append(("Boulder Muni (%s)" % cfg["station"], get_station_gust))
    readings = []
    for label, fetch in sources:
        try:
            r = fetch(cfg)
        except Exception as e:
            log.error("Could not read %s: %s", label, e)
            continue
        if r is not None:
            readings.append((label, r[0], r[1]))
    return readings


# ---------------------------------------------------------------- Govee

class Govee:
    def __init__(self, api_key):
        self.api_key = api_key
        self._devices = None

    def _call(self, path, body=None):
        headers = {"Govee-API-Key": self.api_key, "Content-Type": "application/json"}
        resp = http_json(GOVEE_BASE + path, headers, body)
        if resp.get("code") != 200:
            raise RuntimeError("Govee API error: %s" % resp)
        return resp

    def devices(self):
        if self._devices is None:
            self._devices = self._call("/user/devices")["data"]
        return self._devices

    def find(self, name):
        for d in self.devices():
            if d.get("deviceName", "").strip().lower() == name.strip().lower():
                return d
        raise LookupError("No Govee device named %r (run list-devices)" % name)

    def set_outlet(self, outlet, on):
        d = self.find(outlet["device_name"])
        capability = {
            "type": outlet.get("capability_type", "devices.capabilities.toggle"),
            "instance": outlet.get("instance", "socketToggle%d" % outlet["socket"]),
            "value": 1 if on else 0,
        }
        self._call("/device/control", {"requestId": str(uuid.uuid4()),
                                       "payload": {"sku": d["sku"], "device": d["device"],
                                                   "capability": capability}})


def switch(govee, outlet, on, dry_run):
    """Returns True on success; failures are logged so the next run can retry."""
    action = "ON" if on else "OFF"
    if dry_run:
        log.info("[dry-run] would turn %s %s", outlet["label"], action)
        return True
    try:
        govee.set_outlet(outlet, on)
        log.info("Turned %s %s", outlet["label"], action)
        return True
    except Exception as e:
        log.error("Failed to turn %s %s: %s", outlet["label"], action, e)
        return False


# ---------------------------------------------------------------- email

def send_email(cfg, subject, body, dry_run=False):
    e = cfg["email"]
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = e["from"]
    msg["To"] = ", ".join(e["to"])
    msg.set_content(body)
    if dry_run:
        log.info("[dry-run] email: %s\n%s", subject, body)
        return
    try:
        if e.get("use_ssl", True):
            with smtplib.SMTP_SSL(e["smtp_host"], e["smtp_port"],
                                  context=ssl.create_default_context(), timeout=30) as s:
                s.login(e["username"], e["password"])
                s.send_message(msg)
        else:
            with smtplib.SMTP(e["smtp_host"], e["smtp_port"], timeout=30) as s:
                s.starttls(context=ssl.create_default_context())
                s.login(e["username"], e["password"])
                s.send_message(msg)
        log.info("Sent email: %s", subject)
    except Exception as ex:
        log.error("Failed to send email %r: %s", subject, ex)


# ---------------------------------------------------------------- state

def state_path():
    return os.path.join(HERE, "state.json")


def load_state():
    today = datetime.now().date().isoformat()
    try:
        with open(state_path()) as f:
            state = json.load(f)
        if state.get("date") == today:
            return state
    except (OSError, ValueError):
        pass
    return {"date": today, "forecast_done": False, "inflatables_allowed": True, "outlets": {}}


def save_state(state):
    tmp = state_path() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, state_path())


# ---------------------------------------------------------------- actions

def fmt_mph(v):
    return "n/a" if v is None else "%.0f mph" % v


def do_forecast(cfg, state, dry_run):
    fc = get_forecast(cfg)
    limit = cfg["outlets"]["inflatables"]["max_gust_mph"]
    gust = fc["gust"] if fc["gust"] is not None else fc["speed"]
    allowed = gust is None or gust <= limit
    state.update(forecast_done=True, inflatables_allowed=allowed, forecast_gust_mph=gust)
    if not allowed:
        state["outlets"]["inflatables"] = {"tripped": True, "reason": "forecast", "off_ok": False}

    window = "%s-%s" % (fc["start"].strftime("%-I:%M%p").lower(), fc["end"].strftime("%-I:%M%p").lower())
    lines = [
        "Forecast for Boulder Muni (%s), %s tonight:" % (cfg["station"], window),
        "  Max gusts:          %s" % fmt_mph(fc["gust"]),
        "  Max sustained wind: %s" % fmt_mph(fc["speed"]),
        "",
        ("Inflatables WILL be turned on tonight." if allowed else
         "Inflatables will NOT be turned on tonight (forecast gusts above %d mph)." % limit),
    ]
    for key, o in cfg["outlets"].items():
        if key != "inflatables" and gust is not None and gust > o["max_gust_mph"]:
            lines.append("Heads up: forecast gusts exceed the %s limit (%d mph); it will likely be shut off."
                         % (o["label"], o["max_gust_mph"]))
    lines += ["", "Live gusts will be checked every 5 minutes while the lights are on."]
    subject = "Wind tonight: gusts to %s - inflatables %s" % (fmt_mph(gust), "ON" if allowed else "OFF")
    send_email(cfg, subject, "\n".join(lines), dry_run)


def forecast_failed(cfg, state, err, dry_run):
    state.update(forecast_done=True, inflatables_allowed=True)
    send_email(cfg, "Wind forecast unavailable - inflatables left ON",
               "Could not get tonight's wind forecast (%s).\n\nThe inflatables will come on as scheduled; "
               "live gusts are still checked every 5 minutes and will shut things off if needed." % err,
               dry_run)


def unpowered(cfg, state, key):
    """True when an upstream outlet that feeds this one (its "powers" list) has been switched off."""
    for up_key, o in cfg["outlets"].items():
        up = state["outlets"].get(up_key, {})
        if key in o.get("powers", []) and up.get("tripped") and up.get("off_ok"):
            return True
    return False


def do_monitor(cfg, state, dry_run):
    govee = Govee(cfg["govee_api_key"])
    outlets = cfg["outlets"]

    # Retry any outlet that should be off but whose off command hasn't succeeded yet.
    for key, st in state["outlets"].items():
        if st.get("tripped") and not st.get("off_ok") and not unpowered(cfg, state, key):
            st["off_ok"] = switch(govee, outlets[key], False, dry_run)

    readings = get_wind_readings(cfg)
    if readings:
        check_gust(cfg, state, govee, readings, dry_run)
    else:
        log.error("No wind readings available; leaving outlets as they are")

    # Outlets the script itself turns on (instead of the Govee app timer), when allowed.
    for key, o in outlets.items():
        st = state["outlets"].setdefault(key, {})
        if o.get("script_turns_on") and not st.get("tripped") and not st.get("on_ok"):
            st["on_ok"] = switch(govee, o, True, dry_run)


def describe(readings):
    return "\n".join("  %s: %.0f mph at %s" % (label, mph, t.strftime("%-I:%M%p").lower())
                     for label, mph, t in readings)


def check_gust(cfg, state, govee, readings, dry_run):
    """Acts on the highest reading across all sources."""
    outlets = cfg["outlets"]
    for label, mph, t in readings:
        log.info("Latest %s wind/gust: %.1f mph at %s", label, mph, t.strftime("%H:%M"))
    source, gust, observed_at = max(readings, key=lambda r: r[1])
    state["last_gust_mph"] = round(gust, 1)
    state["last_gust_source"] = source
    state["last_observation"] = observed_at.isoformat()

    tripped = []
    for key, o in outlets.items():
        st = state["outlets"].setdefault(key, {})
        if st.get("tripped") or gust <= o["max_gust_mph"]:
            continue
        ok = switch(govee, o, False, dry_run)
        st.update(tripped=True, reason="gust", gust_mph=round(gust, 1),
                  at=datetime.now().isoformat(timespec="minutes"), off_ok=ok)
        tripped.append(key)

    if tripped:
        lines = []
        for key in tripped:
            if state["outlets"][key]["off_ok"]:
                result = "turned OFF"
            elif unpowered(cfg, state, key):
                result = "didn't respond, but its power has been cut"
            else:
                result = "FAILED to turn off - retrying every 5 minutes"
            lines.append("  %s (limit %d mph): %s" % (outlets[key]["label"], outlets[key]["max_gust_mph"], result))
        body = ("%s reported gusts of %.0f mph at %s.\n\nShut off:\n%s\n\n"
                "These will stay off for the rest of tonight.\n\nAll readings:\n%s"
                % (source, gust, observed_at.strftime("%-I:%M%p").lower(), "\n".join(lines),
                   describe(readings)))
        send_email(cfg, "Wind shutoff: gusts %.0f mph" % gust, body, dry_run)


def cmd_run(cfg, dry_run):
    state = load_state()
    now = datetime.now()
    lights_on = today_at(parse_hhmm(cfg["lights_on"])).replace(tzinfo=None)
    forecast_at = (lights_on - timedelta(minutes=cfg["forecast_lead_minutes"])).time()
    monitor_start = parse_hhmm(cfg["monitor_start"])
    monitor_end = parse_hhmm(cfg["monitor_end"])

    if not state["forecast_done"] and forecast_at <= now.time() < monitor_end:
        try:
            do_forecast(cfg, state, dry_run)
        except Exception as e:
            log.error("Forecast failed: %s", e)
            # Keep retrying until the lights come on, then give up and notify.
            if now.time() >= monitor_start:
                forecast_failed(cfg, state, e, dry_run)

    if monitor_start <= now.time() < monitor_end:
        do_monitor(cfg, state, dry_run)

    if not dry_run:
        save_state(state)


def cmd_status(cfg):
    fc = get_forecast(cfg)
    print("Forecast %s-%s: gusts %s, sustained %s" % (
        fc["start"].strftime("%H:%M"), fc["end"].strftime("%H:%M"), fmt_mph(fc["gust"]), fmt_mph(fc["speed"])))
    readings = get_wind_readings(cfg)
    print("Latest wind/gust:\n%s" % (describe(readings) if readings else "  unavailable"))
    print("Today's state: %s" % json.dumps(load_state(), indent=2))


def cmd_list_devices(cfg):
    for d in Govee(cfg["govee_api_key"]).devices():
        print("%s  (sku %s, device %s)" % (d.get("deviceName"), d["sku"], d["device"]))
        for c in d.get("capabilities", []):
            print("    %-40s %s" % (c["type"], c["instance"]))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["run", "forecast", "status", "list-devices", "test-email", "off", "on"])
    p.add_argument("outlet", nargs="?", help="outlet key for on/off (inflatables, tree, house)")
    p.add_argument("--config", default=os.path.join(HERE, "config.json"))
    p.add_argument("--dry-run", action="store_true", help="don't switch outlets, send email, or save state")
    args = p.parse_args()

    with open(args.config) as f:
        cfg = json.load(f)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(),
                                  logging.handlers.RotatingFileHandler(
                                      os.path.join(HERE, "winddetector.log"), maxBytes=1000000, backupCount=3)])

    if args.command == "run":
        cmd_run(cfg, args.dry_run)
    elif args.command == "forecast":
        state = load_state()
        do_forecast(cfg, state, args.dry_run)
        if not args.dry_run:
            save_state(state)
    elif args.command == "status":
        cmd_status(cfg)
    elif args.command == "list-devices":
        cmd_list_devices(cfg)
    elif args.command == "test-email":
        send_email(cfg, "WindDetector test email", "If you got this, email is configured correctly.")
    elif args.command in ("on", "off"):
        if args.outlet not in cfg["outlets"]:
            sys.exit("outlet must be one of: %s" % ", ".join(cfg["outlets"]))
        switch(Govee(cfg["govee_api_key"]), cfg["outlets"][args.outlet], args.command == "on", args.dry_run)


if __name__ == "__main__":
    main()
