# Basketball retag

The vívosmart 5 has no Basketball activity, so basketball gets recorded as
**Other**. Garmin syncs every activity to Strava when it uploads, and a later
type change in Garmin never reaches Strava. `basketball_fix.py` fixes both:

1. Garmin: every `other` activity from the last 3 days that was **recorded on
   the vívosmart 5** and is at least 20 minutes long becomes `basketball` (type
   looked up with `get_activity_types()`). Activities from other watches (the
   S62) and hand-entered ones are never touched. The device is found by name in
   your Garmin device list, so no device ID is hardcoded.
2. Strava: each of those, and any vívosmart activity in the window that is
   already basketball, is matched to a Strava activity by start time (within
   180 s) and set to `sport_type: "Basketball"` if it isn't already.

Re-running it is safe. Anything already converted is skipped.

```
watch -> Garmin Connect -> auto-sync -> Strava --webhook--> relay/worker.js
                                                  --repository_dispatch--> .github/workflows/basketball.yml
                                                  --> basketball_fix.py (Garmin + Strava)
```

The workflow also runs once a day as a safety net, and by hand from the Actions tab.

| Env var | Default | |
|---|---|---|
| `LOOKBACK_DAYS` | 3 | Days to look back |
| `MIN_MINUTES` | 20 | Shorter "Other" activities are left alone |
| `DEVICE_NAME` | `vivosmart 5` | Only activities from a Garmin device with this in its name (accents and case ignored) |
| `DRY_RUN` | off | `1` logs what would change and changes nothing |

In Actions, set `LOOKBACK_DAYS` / `MIN_MINUTES` as repository **variables**
(Settings > Secrets and variables > Actions > Variables) to override them.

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
   pip install requests
   cd BasketballFix
   DRY_RUN=1 LOOKBACK_DAYS=14 python basketball_fix.py
   ```
   Add the three `STRAVA_*` env vars to include the Strava check.
2. **Actions**: Actions tab > Basketball retag > Run workflow. Read the log.
3. **End to end**: record a short **Other** activity on the watch and sync it.
   Within a minute of it reaching Strava, a `repository_dispatch` run should
   show up in Actions (`npx wrangler tail` in `relay/` shows the webhook
   arriving). For a short test, set the repo variable `MIN_MINUTES` to `1`
   first, and delete it afterwards.

Every non-basketball "Other" activity of 20+ minutes in the window will be
converted too. If you record other sports as "Other", raise `MIN_MINUTES` or
stop the workflow from running.
