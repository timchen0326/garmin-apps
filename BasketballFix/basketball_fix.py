#!/usr/bin/env python3
"""Retag basketball sessions in Garmin Connect and Strava.

The vivosmart 5 has no Basketball activity, so basketball is recorded as
"Other". This script:

  1. Finds Garmin activities from the last LOOKBACK_DAYS days that were
     recorded on the vivosmart 5 (DEVICE_NAME), have typeKey "other" and are
     at least MIN_MINUTES long, and changes them to "basketball" (typeId etc.
     looked up with get_activity_types()). Activities from other watches and
     hand-entered ones are never touched.
  2. Matches every basketball activity in that window (just converted or
     already basketball) to a Strava activity by start time (within
     MATCH_SECONDS) and sets its sport_type to "Basketball" if needed.
     Garmin's auto-sync to Strava happens at upload, so a type change in
     Garmin never reaches Strava by itself.

Safe to re-run: anything already converted is skipped.

Garmin auth (saved tokens, never a password), in order of preference:
  1. GARMIN_TOKENS env var  - the contents of garmin_tokens.json (GitHub Actions)
  2. ~/.garminconnect       - tokens saved by a previous interactive login (local)

Strava auth: STRAVA_CLIENT_ID, STRAVA_CLIENT_SECRET, STRAVA_REFRESH_TOKEN
(scopes activity:read_all,activity:write). Without them the Strava step is
skipped with a warning.

Options (env vars): LOOKBACK_DAYS (default 3), MIN_MINUTES (default 20),
DEVICE_NAME (default "vivosmart 5", matched against your Garmin device names,
accents and case ignored), DRY_RUN=1 to log what would change without
changing anything.
"""
import datetime as dt
import os
import sys
import unicodedata

import requests
from garminconnect import Garmin

LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS") or 3)
MIN_MINUTES = float(os.environ.get("MIN_MINUTES") or 20)
DRY_RUN = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
DEVICE_NAME = os.environ.get("DEVICE_NAME") or "vivosmart 5"
MATCH_SECONDS = 180

SOURCE_KEY = "other"
TARGET_KEY = "basketball"
STRAVA_SPORT = "Basketball"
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


def basketball_type(client: Garmin) -> dict:
    types = client.get_activity_types()
    if isinstance(types, dict):  # some versions wrap the list
        types = types.get("activityTypes") or types.get("types") or []
    for t in types:
        if t.get("typeKey") == TARGET_KEY:
            return t
    sys.exit(f"ERROR: Garmin has no activity type with typeKey '{TARGET_KEY}'. Nothing changed.")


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


def fix_garmin(client: Garmin, since: dt.datetime) -> list[dict]:
    """Convert qualifying "other" activities. Returns every vivosmart basketball activity in the window."""
    target = basketball_type(client)
    devices = device_ids(client)
    today = dt.date.today()
    # Garmin filters by local date; pad a day each side and filter on GMT below.
    acts = client.get_activities_by_date(
        (since.date() - dt.timedelta(days=1)).isoformat(),
        (today + dt.timedelta(days=1)).isoformat(),
    )

    basketball = []
    for act in acts:
        if not act.get("startTimeGMT") or garmin_start(act) < since:
            continue
        key = (act.get("activityType") or {}).get("typeKey")
        if key not in (TARGET_KEY, SOURCE_KEY):
            continue
        if act.get("deviceId") not in devices:
            # Other watch (e.g. the S62) or hand-entered (deviceId 0): leave alone.
            log(f"Garmin: not from {DEVICE_NAME}, skipped  {describe(act)}")
            continue
        if key == TARGET_KEY:
            log(f"Garmin: already basketball  {describe(act)}")
            basketball.append(act)
        elif key == SOURCE_KEY:
            if (act.get("duration") or 0) < MIN_MINUTES * 60:
                log(f"Garmin: too short, skipped  {describe(act)}")
                continue
            if DRY_RUN:
                log(f"Garmin: would convert       {describe(act)}")
            else:
                client.set_activity_type(
                    act["activityId"], target["typeId"], target["typeKey"], target["parentTypeId"]
                )
                log(f"Garmin: converted to basketball  {describe(act)}")
            basketball.append(act)
    return basketball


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


def fix_strava(garmin_acts: list[dict]) -> None:
    if not garmin_acts:
        return
    token = strava_token()
    if not token:
        return
    earliest = min(garmin_start(a) for a in garmin_acts)
    after = int(earliest.timestamp()) - MATCH_SECONDS - 60
    stravas = strava_activities(token, after)

    for g in garmin_acts:
        gs = garmin_start(g)
        best = min(
            (s for s in stravas if abs((strava_start(s) - gs).total_seconds()) <= MATCH_SECONDS),
            key=lambda s: abs((strava_start(s) - gs).total_seconds()),
            default=None,
        )
        if best is None:
            log(f"Strava: no match yet for Garmin {g['activityId']} ({g['startTimeGMT']} UTC); will retry next run")
            continue
        label = f"{best['id']} '{best.get('name') or ''}'"
        current = best.get("sport_type") or best.get("type")
        if current == STRAVA_SPORT:
            log(f"Strava: already {STRAVA_SPORT}  {label}")
            continue
        if DRY_RUN:
            log(f"Strava: would change {current} -> {STRAVA_SPORT}  {label}")
            continue
        res = requests.put(
            f"{STRAVA_API}/activities/{best['id']}",
            headers={"Authorization": f"Bearer {token}"},
            json={"sport_type": STRAVA_SPORT},
            timeout=30,
        )
        if not res.ok:
            sys.exit(f"ERROR: Strava update of {best['id']} failed: HTTP {res.status_code} {res.text[:200]}")
        log(f"Strava: changed {current} -> {STRAVA_SPORT}  {label}")


# ---------------------------------------------------------------- main

def main() -> int:
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=LOOKBACK_DAYS)
    log(
        f"Looking back {LOOKBACK_DAYS} days (since {since:%Y-%m-%d %H:%M} UTC), "
        f"min {MIN_MINUTES:g} min{' [DRY RUN]' if DRY_RUN else ''}"
    )
    client = garmin_login()
    acts = fix_garmin(client, since)
    if not acts:
        log("No basketball sessions in the window.")
        return 0
    fix_strava(acts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
