// Cloudflare Worker: forwards Strava webhook events to GitHub so the
// "Basketball retag" workflow runs as soon as a new activity lands on Strava.
//
// Env (wrangler secret put ...):
//   VERIFY_TOKEN  any random string, also passed to Strava when subscribing
//   ATHLETE_ID    your numeric Strava athlete id
//   GITHUB_TOKEN  fine-grained token for this repo, Contents: read and write
//   GITHUB_REPO   "owner/repo"
//   GITHUB_REPOS  optional, comma-separated "owner/repo,owner/other" to notify
//                 several repos (e.g. garmin-apps and golf-shot-map); the token
//                 needs Contents: read and write on each of them
//
// Strava events are not signed, so only creates owned by ATHLETE_ID trigger a
// run. Update events are ignored, so the script's own sport_type change does
// not start another run.

function repos(env) {
  return (env.GITHUB_REPOS || env.GITHUB_REPO || "")
    .split(",").map((r) => r.trim()).filter(Boolean);
}

async function dispatch(env, event) {
  await Promise.all(repos(env).map((repo) => dispatchTo(env, repo, event)));
}

async function dispatchTo(env, repo, event) {
  const res = await fetch(`https://api.github.com/repos/${repo}/dispatches`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "basketball-relay",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      event_type: "strava_new_activity",
      client_payload: { activity_id: event.object_id },
    }),
  });
  if (!res.ok) console.log("github dispatch failed", repo, res.status, await res.text());
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);

    // Subscription validation. Strava wants the echo within 2 seconds.
    if (request.method === "GET") {
      const mode = url.searchParams.get("hub.mode");
      const verify = url.searchParams.get("hub.verify_token");
      const challenge = url.searchParams.get("hub.challenge");
      if (mode === "subscribe" && env.VERIFY_TOKEN && verify === env.VERIFY_TOKEN && challenge) {
        return Response.json({ "hub.challenge": challenge }, { status: 200 });
      }
      return new Response("forbidden", { status: 403 });
    }

    if (request.method === "POST") {
      let event = null;
      try {
        event = await request.json();
      } catch {
        // Bad body: still 200, so Strava does not retry it.
      }
      if (
        event &&
        event.object_type === "activity" &&
        event.aspect_type === "create" &&
        String(event.owner_id) === String(env.ATHLETE_ID)
      ) {
        ctx.waitUntil(dispatch(env, event));
      }
      return new Response("ok", { status: 200 });
    }

    return new Response("method not allowed", { status: 405 });
  },
};
