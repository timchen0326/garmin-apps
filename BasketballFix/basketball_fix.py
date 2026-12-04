#!/usr/bin/env python3
"""Retag vivosmart "Other" sessions as the sport they really were, in Garmin
Connect and Strava.

The vivosmart 5 has no Basketball / Badminton / Bouldering activity, so those
get recorded as "Other". This script:

  1. Finds Garmin activities from the last LOOKBACK_DAYS days that were
     recorded on the vivosmart 5 (DEVICE_NAME), have typeKey "other" and are at
     least MIN_MINUTES long, and works out which sport each one was (see
     classifier.py: activity name, then calendar, then your own history, then
     a guarded fallback). It changes the Garmin type and, if the name is still
     Garmin's default ("Richmond Other"), the name too. Sessions it isn't sure
     about stay "Other" and the log says why.
     Activities from other watches and hand-entered ones are never touched.
  2. Matches every vivosmart activity in the window that now has one of those
     sports to a Strava activity by start time (within MATCH_SECONDS) and sets
     its sport_type (and default name) to match. Garmin's auto-sync to Strava
     happens at upload, so a type change in Garmin never reaches Strava by itself.

Safe to re-run: anything already converted is skipped, and anything you
corrected by hand is left alone (and learned from).

Garmin auth (saved tokens, never a password), in order of preference:
  1. GARMIN_TOKENS env var  - the contents of garmin_tokens.json (GitHub Actions)
  2. ~/.garminconnect       - tokens saved by a previous interactive login (local)

Strava auth: STRAVA_CLIENT_ID, STRAVA_CLIENT_SECRET, STRAVA_REFRESH_TOKEN
(scopes activity:read_all,activity:write). Without them the Strava step is
skipped with a warning.

Options (env vars):
  LOOKBACK_DAYS (3), MIN_MINUTES (20), DEVICE_NAME ("vivosmart 5"),
  HISTORY_DAYS (180)      days of labelled sessions to learn from
  CALENDAR_ICS_URL        private iCal link; optional
  CALENDAR_TZ             zone for calendar times without one (America/Vancouver)
  FALLBACK (basketball)   sport when nothing else is sure; "none" = leave as Other
  FALLBACK_MIN_SPM (30)   ...but only if the session averaged this many steps/min
  RENAME (1)              also replace a default "Other" name; 0 = types only
  DRY_RUN=1               log what would change without changing anything
"""
import datetime as dt
import os
import sys
import unicodedata
from zoneinfo import ZoneInfo

import requests
from garminconnect import Garmin

import classifier as C


def _env(name: str, default: str) -> str:
    return os.environ.get(name) or default


LOOKBACK_DAYS = int(_env("LOOKBACK_DAYS", "3"))
MIN_MINUTES = float(_env("MIN_MINUTES", "20"))
HISTORY_DAYS = max(int(_env("HISTORY_DAYS", "180")), LOOKBACK_DAYS)
DRY_RUN = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
RENAME = _env("RENAME", "1").lower() not in ("0", "false", "no")
DEVICE_NAME = _env("DEVICE_NAME", "vivosmart 5")
CALENDAR_ICS_URL = os.environ.get("CALENDAR_ICS_URL") or ""
CALENDAR_TZ = _env("CALENDAR_TZ", "America/Vancouver")
_fb = _env("FALLBACK", "basketball").lower()
SETTINGS = C.Settings(
    fallback=None if _fb in ("none", "off", "") else _fb,
    fallback_min_spm=float(_env("FALLBACK_MIN_SPM", "30")),
)
MATCH_SECONDS = 180
LEARN_MIN_MINUTES = 10  # shorter labelled sessions are too noisy to learn from

SOURCE_KEY = "other"
STRAVA_API = "https://www.strava.com/api/v3"


def log(msg: str) -> None:
    print(msg, flush=True)


# ---------------------------------------------------------------- Garmin

def garmin_login() -> Garmin:
    client = Garmin()
    tokens = os.environ.get("GARMIN_TOKENS")
    # login() accepts either a token-store path or the token JSON itself.
    client.login(tokens if tokens else "~/.garminconnect")
    return client


def resolve_sports(client: Garmin) -> tuple[dict, dict]:
    """-> (sports that exist on this account, sport -> Garmin type dict)."""
    types = client.get_activity_types()
    if isinstance(types, dict):  # some versions wrap the list
        types = types.get("activityTypes") or types.get("types") or []
    by_key = {t.get("typeKey"): t for t in types}
    sports, gtypes = {}, {}
    for key, s in C.SPORTS.items():
        found = next((by_key[k] for k in s["garmin"] if k in by_key), None)
        if found:
            sports[key] = {**s, "garmin": [found["typeKey"]] + [k for k in s["garmin"] if k != found["typeKey"]]}
            gtypes[key] = found
        else:
            log(f"Note: Garmin has no type for {s['label']} ({', '.join(s['garmin'])}); it won't be used.")
    if not sports:
        sys.exit("ERROR: none of the target sports exist as Garmin activity types. Nothing changed.")
    if SETTINGS.fallback and SETTINGS.fallback not in sports:
        log(f"Note: FALLBACK '{SETTINGS.fallback}' isn't available; unsure sessions stay Other.")
        SETTINGS.fallback = None
    return sports, gtypes


def _norm(s: str) -> str:
    # "vívosmart 5" -> "vivosmart 5"
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower().strip()


def device_ids(client: Garmin) -> set[int]:
    """Garmin device ids whose name matches DEVICE_NAME."""
    want = _norm(DEVICE_NAME)
    ids = {
        int(d["deviceId"])
        for d in client.get_devices() or []
        if d.get("deviceId")
        and any(want in _norm(d.get(k)) for k in ("productDisplayName", "displayName"))
    }
    if not ids:
        sys.exit(f"ERROR: no Garmin device named like '{DEVICE_NAME}' on this account. Nothing changed.")
    return ids


def garmin_start(act: dict) -> dt.datetime:
    # startTimeGMT looks like "2026-11-29 18:04:11" (UTC).
    return dt.datetime.strptime(act["startTimeGMT"][:19], "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=dt.timezone.utc
    )


def describe(act: dict) -> str:
    mins = (act.get("duration") or 0) / 60
    return f"{act['activityId']} '{act.get('activityName') or ''}' {act['startTimeGMT']} UTC, {mins:.0f} min"


def type_key(act: dict) -> str | None:
    return (act.get("activityType") or {}).get("typeKey")


def fetch_activities(client: Garmin, days: int) -> list[dict]:
    start = dt.date.today() - dt.timedelta(days=days + 1)
    end = dt.date.today() + dt.timedelta(days=1)
    # Garmin filters by local date; pad a day each side and filter on GMT later.
    return [a for a in client.get_activities_by_date(start.isoformat(), end.isoformat()) or [] if a.get("startTimeGMT")]


def build_knn(acts: list[dict], sports: dict) -> C.KNN:
    examples = []
    for a in acts:
        s = C.sport_for_garmin_key(type_key(a), sports)
        if s and (a.get("duration") or 0) >= LEARN_MIN_MINUTES * 60:
            examples.append((C.features(a), s))
    counts: dict[str, int] = {}
    for _, s in examples:
        counts[s] = counts.get(s, 0) + 1
    summary = ", ".join(f"{sports[k]['label']} {v}" for k, v in sorted(counts.items(), key=lambda x: -x[1])) or "none"
    log(f"Learning from {len(examples)} labelled sessions in the last {HISTORY_DAYS} days: {summary}")
    return C.KNN(examples)


# ---------------------------------------------------------------- calendar

def calendar_events(since: dt.datetime) -> list[tuple[dt.datetime, dt.datetime, str]]:
    if not CALENDAR_ICS_URL:
        return []
    try:
        import icalendar
        import recurring_ical_events

        res = requests.get(CALENDAR_ICS_URL.replace("webcal://", "https://", 1), timeout=30)
        res.raise_for_status()
        cal = icalendar.Calendar.from_ical(res.content)
        tz = ZoneInfo(CALENDAR_TZ)
        now = dt.datetime.now(dt.timezone.utc)
        out = []
        for ev in recurring_ical_events.of(cal).between(since - dt.timedelta(days=1), now + dt.timedelta(days=1)):
            s, e = ev.get("DTSTART"), ev.get("DTEND")
            if not s or not isinstance(s.dt, dt.datetime):
                continue  # all-day events say nothing about when you played
            s = s.dt
            e = e.dt if e and isinstance(e.dt, dt.datetime) else s + dt.timedelta(hours=1)
            s = s if s.tzinfo else s.replace(tzinfo=tz)
            e = e if e.tzinfo else e.replace(tzinfo=tz)
            out.append((s.astimezone(dt.timezone.utc), e.astimezone(dt.timezone.utc), str(ev.get("SUMMARY") or "")))
        log(f"Calendar: {len(out)} timed events around the window")
        return out
    except Exception as exc:  # calendar is a bonus; never fail the run over it
        # Don't print the URL: it's a secret and Actions logs here are public.
        log(f"WARNING: couldn't read the calendar ({type(exc).__name__}); continuing without it.")
        return []


# ---------------------------------------------------------------- retag Garmin

def fix_garmin(client: Garmin, since: dt.datetime) -> list[tuple[dict, str]]:
    """Classify and convert qualifying "other" activities.

    Returns (activity, sport) for every vivosmart activity in the window that
    has a target sport, so Strava can be brought in line.
    """
    sports, gtypes = resolve_sports(client)
    devices = device_ids(client)
    acts = fetch_activities(client, HISTORY_DAYS)
    knn = build_knn(acts, sports)
    events = calendar_events(since)

    done: list[tuple[dict, str]] = []
    for act in sorted(acts, key=garmin_start):
        if garmin_start(act) < since:
            continue
        key = type_key(act)
        current = C.sport_for_garmin_key(key, sports)
        if key != SOURCE_KEY and not current:
            continue
        if act.get("deviceId") not in devices:
            # Other watch (e.g. the S62) or hand-entered (deviceId 0): leave alone.
            log(f"Garmin: not from {DEVICE_NAME}, skipped  {describe(act)}")
            continue
        if current:
            log(f"Garmin: already {sports[current]['label']}  {describe(act)}")
            done.append((act, current))
            continue
        if (act.get("duration") or 0) < MIN_MINUTES * 60:
            log(f"Garmin: too short, skipped  {describe(act)}")
            continue

        d = C.decide(act, knn, events, SETTINGS, sports)
        if not d.sport:
            log(f"Garmin: left as Other ({d.reason})  {describe(act)}")
            continue
        label = sports[d.sport]["label"]
        new_name = C.renamed(act.get("activityName"), label) if RENAME else act.get("activityName")
        if DRY_RUN:
            log(f"Garmin: would convert to {label} [{d.reason}]  {describe(act)}")
        else:
            t = gtypes[d.sport]
            client.set_activity_type(act["activityId"], t["typeId"], t["typeKey"], t["parentTypeId"])
            if new_name and new_name != act.get("activityName"):
                client.set_activity_name(act["activityId"], new_name)
            log(f"Garmin: converted to {label} [{d.reason}]  {describe(act)}")
        done.append((act, d.sport))
    return done


# ---------------------------------------------------------------- Strava

def strava_token() -> str | None:
    cid = os.environ.get("STRAVA_CLIENT_ID")
    secret = os.environ.get("STRAVA_CLIENT_SECRET")
    refresh = os.environ.get("STRAVA_REFRESH_TOKEN")
    if not (cid and secret and refresh):
        log("WARNING: STRAVA_CLIENT_ID / STRAVA_CLIENT_SECRET / STRAVA_REFRESH_TOKEN not set; skipping Strava.")
        return None
    res = requests.post(
        "https://www.strava.com/oauth/token",
        data={
            "client_id": cid,
            "client_secret": secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh,
        },
        timeout=30,
    )
    if not res.ok:
        sys.exit(f"ERROR: Strava token refresh failed: HTTP {res.status_code} {res.text[:200]}")
    token = res.json()
    if token.get("refresh_token") and token["refresh_token"] != refresh:
        # Never print the token itself: Actions logs of a public repo are public.
        log(
            "WARNING: Strava returned a new refresh token. The old one will stop working. "
            "Run the token exchange in BasketballFix/README.md again and update the "
            "STRAVA_REFRESH_TOKEN secret."
        )
    return token["access_token"]


def strava_activities(token: str, after: int) -> list[dict]:
    out, page = [], 1
    while True:
        res = requests.get(
            f"{STRAVA_API}/athlete/activities",
            headers={"Authorization": f"Bearer {token}"},
            params={"after": after, "per_page": 200, "page": page},
            timeout=30,
        )
        if not res.ok:
            sys.exit(f"ERROR: Strava activities failed: HTTP {res.status_code} {res.text[:200]}")
        batch = res.json()
        out.extend(batch)
        if len(batch) < 200:
            return out
        page += 1


def strava_start(act: dict) -> dt.datetime:
    # start_date is UTC, e.g. "2026-11-29T18:04:11Z".
    return dt.datetime.fromisoformat(act["start_date"].replace("Z", "+00:00"))


def fix_strava(garmin_acts: list[tuple[dict, str]]) -> None:
    if not garmin_acts:
        return
    token = strava_token()
    if not token:
        return
    earliest = min(garmin_start(a) for a, _ in garmin_acts)
    after = int(earliest.timestamp()) - MATCH_SECONDS - 60
    stravas = strava_activities(token, after)

    for g, sport in garmin_acts:
        want = C.SPORTS[sport]["strava"]
        label = C.SPORTS[sport]["label"]
        gs = garmin_start(g)
        best = min(
            (s for s in stravas if abs((strava_start(s) - gs).total_seconds()) <= MATCH_SECONDS),
            key=lambda s: abs((strava_start(s) - gs).total_seconds()),
            default=None,
        )
        if best is None:
            log(f"Strava: no match yet for Garmin {g['activityId']} ({g['startTimeGMT']} UTC); will retry next run")
            continue
        desc = f"{best['id']} '{best.get('name') or ''}'"
        current = best.get("sport_type") or best.get("type")
        update = {}
        if current != want:
            update["sport_type"] = want
        if RENAME and C.is_default_name(best.get("name")):
            update["name"] = C.renamed(best.get("name"), label)
        if not update:
            log(f"Strava: already {want}  {desc}")
            continue
        if DRY_RUN:
            log(f"Strava: would update {update}  {desc}")
            continue
        res = requests.put(
            f"{STRAVA_API}/activities/{best['id']}",
            headers={"Authorization": f"Bearer {token}"},
            json=update,
            timeout=30,
        )
        if not res.ok:
            sys.exit(f"ERROR: Strava update of {best['id']} failed: HTTP {res.status_code} {res.text[:200]}")
        log(f"Strava: {current} -> {want}{' + renamed' if 'name' in update else ''}  {desc}")


# ---------------------------------------------------------------- main

def main() -> int:
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=LOOKBACK_DAYS)
    log(
        f"Looking back {LOOKBACK_DAYS} days (since {since:%Y-%m-%d %H:%M} UTC), "
        f"min {MIN_MINUTES:g} min, fallback {SETTINGS.fallback or 'none'}"
        f"{' [DRY RUN]' if DRY_RUN else ''}"
    )
    client = garmin_login()
    acts = fix_garmin(client, since)
    if not acts:
        log("No sessions to sync in the window.")
        return 0
    fix_strava(acts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
