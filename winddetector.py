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
import fcntl
import json
import logging
import logging.handlers
import os
import re
import smtplib
import ssl
import sys
import time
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


def get_wu_recent_gust(cfg, station_id):
    """Highest gust (mph) in the station's 5-minute history blocks that ended in the last
    wu_lookback_minutes, so gusts between checks aren't missed. None if there are none."""
    url = ("https://api.weather.com/v2/pws/observations/all/1day?stationId=%s&format=json&units=e"
           "&numericPrecision=decimal&apiKey=%s" % (station_id, cfg["wu_api_key"]))
    with urlopen(Request(url), timeout=20) as resp:
        body = resp.read().decode()
    if not body.strip():
        return None
    since = datetime.now().astimezone() - timedelta(minutes=cfg["wu_lookback_minutes"])
    gusts = [o["imperial"]["windgustHigh"] for o in json.loads(body)["observations"]
             if parse_iso(o["obsTimeUtc"]) >= since and o["imperial"]["windgustHigh"] is not None]
    return max(gusts) if gusts else None


def get_wu_gust(cfg, station_id, lookback=False):
    """(mph, observed_at) from a Weather Underground personal station, or None if offline/stale.

    With lookback, also counts the highest gust of the last few minutes (see get_wu_recent_gust).
    """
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
    if lookback:
        try:
            recent = get_wu_recent_gust(cfg, station_id)
            if recent is not None:
                vals.append(recent)
        except Exception as e:
            log.warning("Could not read recent gusts for %s: %s", station_id, e)
    return (max(vals), observed_at) if vals else None


def get_wind_readings(cfg, lookback=False):
    """[(source label, mph, observed_at)] from every source currently available."""
    sources = [("%s (%s)" % (name, sid), lambda c, sid=sid: get_wu_gust(c, sid, lookback))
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

    def is_online(self, name):
        d = self.find(name)
        resp = self._call("/device/state", {"requestId": str(uuid.uuid4()),
                                            "payload": {"sku": d["sku"], "device": d["device"]}})
        for c in resp["payload"]["capabilities"]:
            if c["instance"] == "online":
                return bool(c["state"]["value"])
        return True

    def wait_online(self, name, seconds):
        """Polls until the plug reports online (it reconnects ~a minute after getting power)."""
        deadline = time.time() + seconds
        while True:
            try:
                if self.is_online(name):
                    return True
            except Exception as e:
                log.warning("Could not check whether %s is online: %s", name, e)
            if time.time() >= deadline:
                log.warning("%s is still offline", name)
                return False
            time.sleep(15)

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
    return {"date": today, "forecast_done": False, "outlets": {}}


def save_state(state):
    tmp = state_path() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, state_path())


# ---------------------------------------------------------------- actions

def fmt_mph(v):
    return "n/a" if v is None else "%.0f mph" % v


def do_forecast(cfg, state, dry_run):
    """Prediction email only; the real decision is made from live wind when the lights turn on."""
    fc = get_forecast(cfg)
    gust = fc["gust"] if fc["gust"] is not None else fc["speed"]
    state.update(forecast_done=True, forecast_gust_mph=gust)

    window = "%s-%s" % (fc["start"].strftime("%-I:%M%p").lower(), fc["end"].strftime("%-I:%M%p").lower())
    lines = [
        "Forecast for Boulder Muni (%s), %s tonight:" % (cfg["station"], window),
        "  Max gusts:          %s" % fmt_mph(fc["gust"]),
        "  Max sustained wind: %s" % fmt_mph(fc["speed"]),
        "",
        "Prediction:",
    ]
    for o in cfg["outlets"].values():
        likely_on = gust is None or gust <= o["max_gust_mph"]
        lines.append("  %-28s likely %s (limit %d mph)" % (o["label"] + ":", "ON" if likely_on else "OFF",
                                                         o["max_gust_mph"]))
    lines += ["", "The final decision is made from live wind at %s, just before the lawn lights turn on."
              % today_at(parse_hhmm(cfg["monitor_start"])).strftime("%-I:%M%p").lower(),
              "Live gusts are then checked every 5 minutes while the lights are on."]
    likely = gust is None or gust <= cfg["outlets"]["inflatables"]["max_gust_mph"]
    subject = "Wind prediction tonight: gusts to %s - inflatables likely %s" % (fmt_mph(gust), "ON" if likely else "OFF")
    send_email(cfg, subject, "\n".join(lines), dry_run)


def forecast_failed(cfg, state, err, dry_run):
    state.update(forecast_done=True)
    send_email(cfg, "Wind prediction unavailable",
               "Could not get tonight's wind forecast (%s).\n\nThe decision to turn on the lawn lights will "
               "still be made from live wind when the lights come on." % err, dry_run)


def unpowered(cfg, state, key):
    """True when an upstream outlet that feeds this one (its "powers" list) has been switched off."""
    for up_key, o in cfg["outlets"].items():
        up = state["outlets"].get(up_key, {})
        if key in o.get("powers", []) and up.get("tripped") and up.get("off_ok"):
            return True
    return False


def do_monitor(cfg, state, dry_run, lookback=True):
    govee = Govee(cfg["govee_api_key"])
    outlets = cfg["outlets"]

    # Retry any outlet that should be off but whose off command hasn't succeeded yet.
    for key, st in state["outlets"].items():
        if st.get("tripped") and not st.get("off_ok") and not unpowered(cfg, state, key):
            st["off_ok"] = switch(govee, outlets[key], False, dry_run)

    readings = get_wind_readings(cfg, lookback)
    if not readings:
        handle_no_data(cfg, state, govee, dry_run)
        return
    if state.get("no_data_since"):
        data_returned(cfg, state, readings, dry_run)
    if not state.get("lights_on_done"):
        lights_on_decision(cfg, state, govee, readings, dry_run)
    check_gust(cfg, state, govee, readings, dry_run)
    restore_calm_outlets(cfg, state, govee, readings, dry_run)

    # Retry script-controlled outlets whose turn-on command failed.
    if state.get("lights_on_done"):
        for key, o in outlets.items():
            st = state["outlets"].setdefault(key, {})
            if o.get("script_controlled") and not st.get("tripped") and not st.get("on_ok"):
                st["on_ok"] = switch(govee, o, True, dry_run)


def handle_no_data(cfg, state, govee, dry_run):
    """After no_data_minutes without any wind reading, email and switch off shutoff_without_data outlets."""
    now = datetime.now()
    state.setdefault("no_data_since", now.isoformat(timespec="seconds"))
    log.error("No wind readings available (since %s)", state["no_data_since"])
    if state.get("no_data_alerted"):
        return
    if now - datetime.fromisoformat(state["no_data_since"]) < timedelta(minutes=cfg["no_data_minutes"]):
        return
    state["no_data_alerted"] = True
    lines = []
    for key, o in cfg["outlets"].items():
        st = state["outlets"].setdefault(key, {})
        if not o.get("shutoff_without_data") or st.get("tripped") or not st.get("on_ok"):
            continue
        ok = switch(govee, o, False, dry_run)
        st.update(tripped=True, reason="no-data", at=now.isoformat(timespec="seconds"), off_ok=ok)
        lines.append("  %s: %s" % (o["label"], "turned OFF" if ok else "FAILED to turn off - retrying every 5 minutes"))
    if not state.get("lights_on_done"):
        lines.append("  The tree and inflatables haven't been turned on yet; they'll wait for wind data.")
    send_email(cfg, "Wind data unavailable" + (" - inflatables off" if any("OFF" in l for l in lines) else ""),
               "No wind readings from any station for %d minutes (since %s).\n\n%s\n\n"
               "You'll get another email when readings are back."
               % (cfg["no_data_minutes"], datetime.fromisoformat(state["no_data_since"]).strftime("%-I:%M%p").lower(),
                  "\n".join(lines) or "  Nothing needed switching off."), dry_run)


def data_returned(cfg, state, readings, dry_run):
    """Wind data is back: outlets switched off for lack of data start their calm timer now."""
    now = datetime.now().isoformat(timespec="seconds")
    waiting = []
    for key, st in state["outlets"].items():
        if st.get("tripped") and st.get("reason") == "no-data":
            st["last_over_at"] = now
            waiting.append(cfg["outlets"][key])
    if state.get("no_data_alerted"):
        body = "Wind readings are available again.\n\nAll readings:\n%s" % describe(readings)
        if waiting:
            body += ("\n\n%s will come back on after %d minutes without gusts over the limit."
                     % (", ".join(o["label"] for o in waiting), waiting[0].get("restore_after_minutes", 0)))
        send_email(cfg, "Wind data back", body, dry_run)
    state.pop("no_data_since", None)
    state.pop("no_data_alerted", None)


def lights_on_decision(cfg, state, govee, readings, dry_run):
    """Decide from live wind which script-controlled outlets to turn on tonight, and email the result.

    Waits for their plug to come online first, since it only gets power when the lights come on.
    """
    outlets = cfg["outlets"]
    controlled = [k for k, o in outlets.items() if o.get("script_controlled")]
    for name in sorted(set(outlets[k]["device_name"] for k in controlled)):
        if not dry_run and not govee.wait_online(name, cfg["online_wait_seconds"]):
            if not state.get("offline_emailed"):
                state["offline_emailed"] = True
                send_email(cfg, "Lawn plug offline - lawn lights not on yet",
                           "The %s plug hasn't come online, so the tree and inflatables haven't been turned "
                           "on. The script will keep trying every 5 minutes." % name, dry_run)
            return
        readings = get_wind_readings(cfg, lookback=True) or readings  # waiting may have taken a while

    source, gust, observed_at = max(readings, key=lambda r: r[1])
    lines = []
    for key in controlled:
        o, st = outlets[key], state["outlets"].setdefault(key, {})
        if gust > o["max_gust_mph"]:
            # Make sure it's off, in case the plug came back on in its last state.
            st.update(tripped=True, reason="lights-on", gust_mph=round(gust, 1),
                      at=datetime.now().isoformat(timespec="seconds"),
                      last_over_at=datetime.now().isoformat(timespec="seconds"),
                      off_ok=switch(govee, o, False, dry_run), on_ok=False)
            lines.append("  %-20s OFF (limit %d mph)" % (o["label"] + ":", o["max_gust_mph"]))
        else:
            st["on_ok"] = switch(govee, o, True, dry_run)
            lines.append("  %-20s %s" % (o["label"] + ":", "ON" if st["on_ok"] else
                                         "FAILED to turn on - retrying every 5 minutes"))
    state["lights_on_done"] = True

    summary = ", ".join("%s %s" % (outlets[k]["label"].lower(), "ON" if not state["outlets"][k].get("tripped")
                                   else "OFF") for k in controlled)
    send_email(cfg, "Lights on: %s (gusts %.0f mph)" % (summary, gust),
               "Highest gust right now: %.0f mph from %s.\n\nTonight:\n%s\n\nAll readings:\n%s\n\n"
               "Live gusts will be checked every 5 minutes while the lights are on."
               % (gust, source, "\n".join(lines), describe(readings)), dry_run)


def do_evening_off(cfg, state, dry_run):
    """Turn off script-controlled outlets at monitor_end, before their upstream power is cut.

    Otherwise they would come back on by themselves when power returns the next evening.
    """
    govee = Govee(cfg["govee_api_key"])
    for key, o in cfg["outlets"].items():
        st = state["outlets"].setdefault(key, {})
        already_off = st.get("tripped") and st.get("off_ok")
        if (o.get("script_controlled") and not st.get("evening_off_ok") and not already_off
                and not unpowered(cfg, state, key)):
            st["evening_off_ok"] = switch(govee, o, False, dry_run)


def restore_calm_outlets(cfg, state, govee, readings, dry_run):
    """Turn wind-tripped outlets back on once they've gone restore_after_minutes without a reading over
    their limit. Feeders (e.g. lawn power) come back first; downstream plugs then need time to reconnect."""
    outlets = cfg["outlets"]
    gust = max(r[1] for r in readings)
    now = datetime.now()
    ready = []
    for key, o in outlets.items():
        st = state["outlets"].get(key, {})
        mins = o.get("restore_after_minutes")
        if not mins or not st.get("tripped") or st.get("reason") not in ("gust", "lights-on", "no-data"):
            continue
        if not (st.get("last_over_at") or st.get("at")):  # saved by an older version: start the timer now
            st["last_over_at"] = now.isoformat(timespec="seconds")
        calm_since = datetime.fromisoformat(st.get("last_over_at") or st["at"])
        if gust <= o["max_gust_mph"] and now - calm_since >= timedelta(minutes=mins):
            ready.append(key)
    if not ready:
        return

    restored, feeder_restored = [], False
    for key in sorted(ready, key=lambda k: 0 if outlets[k].get("powers") else 1):
        o = outlets[key]
        if unpowered(cfg, state, key):
            continue  # its feeder isn't calm long enough yet
        if feeder_restored and not dry_run and not govee.wait_online(o["device_name"], cfg["online_wait_seconds"]):
            continue  # try again next run
        if switch(govee, o, True, dry_run):
            state["outlets"][key] = {"on_ok": True, "restored_at": now.isoformat(timespec="seconds")}
            restored.append(o)
            feeder_restored = feeder_restored or bool(o.get("powers"))
    if restored:
        send_email(cfg, "Wind calmed: %s back on" % ", ".join(o["label"].lower() for o in restored),
                   "No gusts over the limit for %d minutes.\n\nTurned back on:\n%s\n\nAll readings:\n%s"
                   % (restored[0]["restore_after_minutes"],
                      "\n".join("  %s (limit %d mph)" % (o["label"], o["max_gust_mph"]) for o in restored),
                      describe(readings)), dry_run)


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

    now = datetime.now().isoformat(timespec="seconds")
    tripped = []
    for key, o in outlets.items():
        st = state["outlets"].setdefault(key, {})
        if gust <= o["max_gust_mph"]:
            continue
        if st.get("tripped"):
            st["last_over_at"] = now  # restarts its calm timer
            continue
        ok = switch(govee, o, False, dry_run)
        st.update(tripped=True, reason="gust", gust_mph=round(gust, 1), at=now, last_over_at=now, off_ok=ok)
        tripped.append(key)

    if tripped:
        lines = []
        for key in tripped:
            if outlets[key].get("script_controlled") and not state["outlets"][key].get("on_ok"):
                result = "kept OFF (not turned on tonight)"
            elif state["outlets"][key]["off_ok"]:
                result = "turned OFF"
            elif unpowered(cfg, state, key):
                result = "didn't respond, but its power has been cut"
            else:
                result = "FAILED to turn off - retrying every 5 minutes"
            lines.append("  %s (limit %d mph): %s" % (outlets[key]["label"], outlets[key]["max_gust_mph"], result))
        restore = [outlets[k] for k in tripped if outlets[k].get("restore_after_minutes")]
        if restore:
            footer = ("%s will come back on after %d minutes without gusts over the limit; anything else "
                      "stays off for the rest of tonight."
                      % (", ".join(o["label"] for o in restore), restore[0]["restore_after_minutes"]))
        else:
            footer = "These will stay off for the rest of tonight."
        body = ("%s reported gusts of %.0f mph at %s.\n\nShut off:\n%s\n\n%s\n\nAll readings:\n%s"
                % (source, gust, observed_at.strftime("%-I:%M%p").lower(), "\n".join(lines), footer,
                   describe(readings)))
        send_email(cfg, "Wind shutoff: gusts %.0f mph" % gust, body, dry_run)


def windy_predicted(cfg, state):
    """True when the forecast gust exceeds the limit of a fast_checks outlet that is currently on."""
    gust = state.get("forecast_gust_mph")
    limits = [o["max_gust_mph"] for k, o in cfg["outlets"].items()
              if o.get("fast_checks") and not state["outlets"].get(k, {}).get("tripped")]
    return gust is not None and bool(limits) and gust > min(limits)


def cmd_run(cfg, dry_run):
    # Windy-night runs last several minutes; never let two runs overlap.
    lock = open(os.path.join(HERE, "winddetector.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log.warning("Previous run still in progress; skipping")
        return

    started = time.time()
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
        # On a predicted-windy night, keep checking every windy_check_seconds until shortly
        # before the next scheduled (5-minute) run starts.
        interval = cfg["windy_check_seconds"]
        while (windy_predicted(cfg, state) and time.time() - started + interval < cfg["windy_run_seconds"]
               and (datetime.now() + timedelta(seconds=interval)).time() < monitor_end):
            if not dry_run:
                save_state(state)
            time.sleep(interval)
            do_monitor(cfg, state, dry_run, lookback=False)
    elif monitor_end <= now.time() < parse_hhmm(cfg["lights_off"]):
        do_evening_off(cfg, state, dry_run)

    if not dry_run:
        save_state(state)


def cmd_status(cfg):
    fc = get_forecast(cfg)
    print("Forecast %s-%s: gusts %s, sustained %s" % (
        fc["start"].strftime("%H:%M"), fc["end"].strftime("%H:%M"), fmt_mph(fc["gust"]), fmt_mph(fc["speed"])))
    readings = get_wind_readings(cfg, lookback=True)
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
