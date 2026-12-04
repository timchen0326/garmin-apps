# Sport retag (BasketballFix)

The vívosmart 5 has no Basketball, Badminton or Bouldering activity, so those
get recorded as **Other**. Garmin syncs every activity to Strava when it
uploads, and a later type change in Garmin never reaches Strava.
`basketball_fix.py` works out what each session really was and fixes both:

1. **Garmin:** every `other` activity from the last 3 days that was **recorded
   on the vívosmart 5** and is at least 20 minutes long gets classified
   (below), then its type changes, and its name too if it's still Garmin's
   default (`Richmond Other` → `Richmond Badminton`). Activities from other
   watches (the S62) and hand-entered ones are never touched.
2. **Strava:** each vívosmart session in the window with one of the sports is
   matched to its Strava activity by start time (within 180 s) and given the
   same sport type and name.

| Sport | Garmin type | Strava sport_type |
|---|---|---|
| Basketball | `basketball` | `Basketball` |
| Badminton | `badminton` | `Badminton` |
| Bouldering | `bouldering` (or `indoor_climbing`) | `RockClimbing` |
| Strength | `strength_training` | `WeightTraining` |

Sports whose Garmin type doesn't exist on your account are skipped. Edit
`SPORTS` in `classifier.py` to add more (keywords included).

## How it decides

`classifier.py` checks these in order, and the first one that's sure wins.
The Actions log shows which one decided each session.

1. **Activity name.** If you rename a session in the Garmin app before it
   syncs (`Badminton w/ Sally`), the keyword in the name decides.
2. **Calendar (optional).** A calendar event overlapping at least half the
   session, or starting within 30 min of it, with a keyword in its title
   (`Climbing gym`, `Pickup hoops`, `羽球`). Set the `CALENDAR_ICS_URL` secret
   to your calendar's private iCal link (the same one `Athlete/relay` uses).
   Event titles are never written to the log.
3. **Your history.** k-nearest-neighbours over your labelled sessions from the
   last 180 days, from any watch: duration, average/max HR, steps/min,
   calories/min, time of day, day of week. It only answers when its 5
   nearest neighbours mostly agree (≥ 60%) and the session isn't unlike
   everything it has seen. **Every type you correct in Garmin becomes training
   data**, so it improves as you go.
4. **Fallback.** `FALLBACK` (basketball) if the session averaged at least
   `FALLBACK_MIN_SPM` (30) steps/min, or had no step data. Otherwise it stays
   **Other** and the log says why. Fix it by hand and it learns from that.

> **One-time cleanup:** before this version, every vívosmart Other became
> basketball. Re-type the old ones that were really badminton or bouldering in
> Garmin Connect, or the history step learns the wrong thing.

```
watch -> Garmin Connect -> auto-sync -> Strava --webhook--> relay/worker.js
                                                  --repository_dispatch--> .github/workflows/basketball.yml
                                                  --> basketball_fix.py (Garmin + Strava)
```

The workflow also runs once a day as a safety net, and by hand from the
Actions tab. It runs the offline tests (`python -m unittest`) first.

| Env var | Default | |
|---|---|---|
| `LOOKBACK_DAYS` | 3 | Days to look back for sessions to fix |
| `MIN_MINUTES` | 20 | Shorter "Other" activities are left alone |
| `HISTORY_DAYS` | 180 | Days of labelled sessions to learn from |
| `FALLBACK` | `basketball` | Sport when nothing else is sure; `none` leaves it as Other |
| `FALLBACK_MIN_SPM` | 30 | Fallback only applies at or above this many steps/min |
| `RENAME` | 1 | `0` changes types only, never names |
| `CALENDAR_ICS_URL` | unset | Private iCal link (set as a **secret**) |
| `CALENDAR_TZ` | `America/Vancouver` | Zone for calendar times that don't carry one |
| `DEVICE_NAME` | `vivosmart 5` | Only activities from a Garmin device with this in its name (accents and case ignored) |
| `DRY_RUN` | off | `1` logs what would change and changes nothing |

In Actions, set everything except `CALENDAR_ICS_URL` as repository
**variables** (Settings > Secrets and variables > Actions > Variables).

## 1. Garmin tokens

The script logs in with saved Garmin tokens, never with your password: the
`GARMIN_TOKENS` env var (the contents of `garmin_tokens.json`) in Actions, or
locally the tokens saved in `~/.garminconnect`.

Put the tokens in the repo secret:

```
gh secret set GARMIN_TOKENS < ~/.garminconnect/garmin_tokens.json
```

Garmin may block GitHub's IPs, and tokens refreshed in Actions aren't saved
back to the secret. If runs start failing with auth errors, log in again
locally (this writes fresh tokens to `~/.garminconnect`; it asks for an MFA
code only if your account uses one), then rerun the `gh secret set` line:

```
python -c 'import getpass; from garminconnect import Garmin; Garmin(input("Email: "), getpass.getpass(), prompt_mfa=lambda: input("MFA code: ")).login("~/.garminconnect")'
```

## 2. Strava refresh token with write access

Strava allows **one API app per account**. If you already set one up for
`Athlete/relay`, reuse it. Otherwise create it at
https://www.strava.com/settings/api with the callback domain set to `localhost`.

1. Open this in a browser (replace `CLIENT_ID`) and click Authorize:
   `https://www.strava.com/oauth/authorize?client_id=CLIENT_ID&response_type=code&redirect_uri=http://localhost&approval_prompt=force&scope=activity:read_all,activity:write`
2. The browser lands on a dead `localhost` page. Copy the `code=...` value from the address bar.
3. Exchange it:
   ```
   curl -X POST https://www.strava.com/oauth/token -d client_id=CLIENT_ID -d client_secret=CLIENT_SECRET -d code=CODE -d grant_type=authorization_code
   ```
   Keep `refresh_token`. `athlete.id` in the same response is your `ATHLETE_ID`.

If the Athlete relay stops working after this (`strava token error`), give it the
new token too: `wrangler secret put STRAVA_REFRESH_TOKEN` in `Athlete/relay`,
then `wrangler kv key delete --binding STATE refresh` and `wrangler deploy`.

If a run logs `WARNING: Strava returned a new refresh token`, repeat steps 1 to 3
and update the `STRAVA_REFRESH_TOKEN` secret.

## 3. GitHub secrets

| Secret | Value |
|---|---|
| `GARMIN_TOKENS` | contents of `~/.garminconnect/garmin_tokens.json` |
| `STRAVA_CLIENT_ID` | from the Strava API settings page |
| `STRAVA_CLIENT_SECRET` | from the Strava API settings page |
| `STRAVA_REFRESH_TOKEN` | from step 2 |
| `CALENDAR_ICS_URL` | optional, your calendar's private iCal link |

## 4. Deploy the webhook relay

Create a fine-grained GitHub token: GitHub > Settings > Developer settings >
Fine-grained tokens. Limit it to **this repo only**, with permission
**Contents: Read and write** (needed for `repository_dispatch`).

```
cd BasketballFix/relay
npx wrangler login
npx wrangler secret put VERIFY_TOKEN    # any long random string, e.g. `openssl rand -hex 16`
npx wrangler secret put ATHLETE_ID      # athlete.id from step 2
npx wrangler secret put GITHUB_TOKEN    # the fine-grained token
npx wrangler secret put GITHUB_REPO     # timchen0326/garmin-apps
npx wrangler deploy
```

Note the URL it prints, `https://basketball-relay.<you>.workers.dev`.

Quick check, which should print `{"hub.challenge":"hi"}`:
```
curl "https://basketball-relay.<you>.workers.dev/?hub.mode=subscribe&hub.verify_token=VERIFY_TOKEN&hub.challenge=hi"
```

## 5. Subscribe the Worker to Strava (once)

Strava allows one webhook subscription per app.

```
curl -X POST https://www.strava.com/api/v3/push_subscriptions \
  -F client_id=CLIENT_ID \
  -F client_secret=CLIENT_SECRET \
  -F callback_url=https://basketball-relay.<you>.workers.dev \
  -F verify_token=VERIFY_TOKEN
```

The response is `{"id": ...}`. To check it later:
`curl -G https://www.strava.com/api/v3/push_subscriptions -d client_id=CLIENT_ID -d client_secret=CLIENT_SECRET`.
To remove it: `curl -X DELETE "https://www.strava.com/api/v3/push_subscriptions/ID?client_id=CLIENT_ID&client_secret=CLIENT_SECRET"`.

## 6. Test

1. **Locally, dry run** (uses `~/.garminconnect`):
   ```
   source ~/Desktop/garmin-env/bin/activate
   pip install requests icalendar recurring_ical_events
   cd BasketballFix
   DRY_RUN=1 LOOKBACK_DAYS=14 python basketball_fix.py
   ```
   Add the three `STRAVA_*` env vars to include the Strava check.
2. **Actions**: Actions tab > Sport retag > Run workflow. Read the log.
3. **End to end**: record a short **Other** activity on the watch and sync it.
   Within a minute of it reaching Strava, a `repository_dispatch` run should
   show up in Actions (`npx wrangler tail` in `relay/` shows the webhook
   arriving). For a short test, set the repo variable `MIN_MINUTES` to `1`
   first, and delete it afterwards.

To check how it classifies your real history without touching anything, run
the dry run with `LOOKBACK_DAYS=30`: each line shows the sport it would pick
and why.
