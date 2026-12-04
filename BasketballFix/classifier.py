"""Work out which sport a vivosmart "Other" session really was.

Pure logic, no network: basketball_fix.py does the Garmin / Strava / calendar
I/O and hands the data in here, so this file can be tested offline.

Signals, strongest first. The first one that is sure wins:

  1. Name     - the activity name contains a sport keyword ("Badminton w/ Sally").
                Rename it in the Garmin app before it syncs and that's what it becomes.
  2. Calendar - a calendar event overlapping the session has a sport keyword
                in its title ("Climbing gym", "Pickup hoops").
  3. History  - k-nearest-neighbours against your own already-labelled
                sessions (basketball / badminton / bouldering / strength, from
                any watch): duration, heart rate, steps per minute, calories
                per minute, time of day and day of week. Every correction you
                make in Garmin becomes training data for the next run.
  4. Fallback - FALLBACK sport (default basketball, the old behaviour), but only
                when the session was active enough on your feet
                (FALLBACK_MIN_SPM steps/min). Otherwise it stays "Other" and
                the log says why.
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass

# sport -> how it is called everywhere. Garmin typeKeys are tried in order;
# sports whose type doesn't exist on the account are dropped at runtime.
SPORTS: dict[str, dict] = {
    "basketball": {
        "label": "Basketball",
        "garmin": ["basketball"],
        "strava": "Basketball",
        "keywords": ["basketball", "bball", "b-ball", "hoops", "pickup", "籃球"],
    },
    "badminton": {
        "label": "Badminton",
        "garmin": ["badminton"],
        "strava": "Badminton",
        "keywords": ["badminton", "羽球", "羽毛球"],
    },
    "bouldering": {
        "label": "Bouldering",
        "garmin": ["bouldering", "indoor_climbing"],
        "strava": "RockClimbing",
        "keywords": ["boulder", "climb", "攀岩", "抱石"],
    },
    "strength": {
        "label": "Strength",
        "garmin": ["strength_training"],
        "strava": "WeightTraining",
        "keywords": ["gym", "lift", "weights", "dumbbell", "strength", "push day", "pull day", "leg day", "健身", "重訓"],
    },
}


@dataclass
class Decision:
    sport: str | None  # key in SPORTS, or None = leave as "Other"
    reason: str


# ------------------------------------------------------------------ helpers

def sport_from_text(text: str | None, sports: dict = SPORTS) -> str | None:
    """First sport whose keyword appears in text (case-insensitive)."""
    t = (text or "").lower()
    if not t:
        return None
    for key, s in sports.items():
        if any(k.lower() in t for k in s["keywords"]):
            return key
    return None


def sport_for_garmin_key(type_key: str | None, sports: dict = SPORTS) -> str | None:
    for key, s in sports.items():
        if type_key in s["garmin"]:
            return key
    return None


def is_default_name(name: str | None) -> bool:
    """Garmin names an Other session "Other" or "<City> Other"."""
    return (name or "").strip().lower().endswith("other")


def renamed(name: str | None, label: str) -> str:
    n = (name or "").rstrip()
    if not is_default_name(n):
        return n
    return (n[: -len("other")] + label).strip() or label


def _local_start(act: dict) -> dt.datetime | None:
    s = act.get("startTimeLocal") or act.get("startTimeGMT")
    if not s:
        return None
    return dt.datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")


# ------------------------------------------------------------------ features

FEATURES = ["dur", "avg_hr", "max_hr", "spm", "kpm", "hour_s", "hour_c", "dow_s", "dow_c"]


def features(act: dict) -> dict[str, float]:
    """Summary-level features. Missing values are simply left out."""
    f: dict[str, float] = {}
    dur_min = (act.get("duration") or 0) / 60
    if dur_min > 0:
        f["dur"] = dur_min
        if act.get("steps"):
            f["spm"] = act["steps"] / dur_min
        if act.get("calories"):
            f["kpm"] = act["calories"] / dur_min
    if act.get("averageHR"):
        f["avg_hr"] = float(act["averageHR"])
    if act.get("maxHR"):
        f["max_hr"] = float(act["maxHR"])
    start = _local_start(act)
    if start:
        h = (start.hour + start.minute / 60) / 24 * 2 * math.pi
        d = (start.weekday() + start.hour / 24) / 7 * 2 * math.pi
        f["hour_s"], f["hour_c"] = math.sin(h), math.cos(h)
        f["dow_s"], f["dow_c"] = math.sin(d), math.cos(d)
    return f


class KNN:
    """Tiny distance-weighted kNN with per-feature z-scaling. No numpy needed."""

    def __init__(self, examples: list[tuple[dict[str, float], str]], k: int = 5):
        self.examples = examples
        self.k = k
        self.mean: dict[str, float] = {}
        self.std: dict[str, float] = {}
        for name in FEATURES:
            vals = [f[name] for f, _ in examples if name in f]
            if len(vals) < 2:
                continue
            m = sum(vals) / len(vals)
            sd = math.sqrt(sum((v - m) ** 2 for v in vals) / (len(vals) - 1))
            self.mean[name] = m
            # Floor: cyclic features already live on [-1, 1]; others shouldn't
            # blow up because three sessions happened to be 60 min each.
            self.std[name] = max(sd, 0.5 if name.endswith(("_s", "_c")) else 0.1 * abs(m) or 1.0)

    def distance(self, a: dict[str, float], b: dict[str, float]) -> float | None:
        dims = [n for n in self.mean if n in a and n in b]
        if len(dims) < 3:
            return None
        return math.sqrt(sum(((a[n] - b[n]) / self.std[n]) ** 2 for n in dims) / len(dims))

    def predict(self, f: dict[str, float]) -> tuple[str | None, float, float | None, dict[str, int]]:
        """-> (sport, confidence 0..1, nearest distance, neighbour counts)."""
        scored = [(d, label) for ex, label in self.examples if (d := self.distance(f, ex)) is not None]
        if not scored:
            return None, 0.0, None, {}
        scored.sort(key=lambda x: x[0])
        top = scored[: self.k]
        weights: dict[str, float] = {}
        counts: dict[str, int] = {}
        for d, label in top:
            weights[label] = weights.get(label, 0) + 1 / (d + 0.05)
            counts[label] = counts.get(label, 0) + 1
        best = max(weights, key=weights.get)
        return best, weights[best] / sum(weights.values()), top[0][0], counts


# ------------------------------------------------------------------ calendar

def calendar_sport(
    act: dict, events: list[tuple[dt.datetime, dt.datetime, str]], sports: dict = SPORTS
) -> tuple[str | None, str]:
    """Sport from the calendar event that best overlaps the activity.

    events: (start UTC, end UTC, title). Titles are matched by keyword only and
    never returned in the reason, because the Actions log of a public repo is
    public.
    """
    gmt = act.get("startTimeGMT")
    if not gmt or not events:
        return None, ""
    a0 = dt.datetime.strptime(gmt[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
    a1 = a0 + dt.timedelta(seconds=act.get("duration") or 0)
    best, best_score = None, 0.0
    for e0, e1, title in events:
        sport = sport_from_text(title, sports)
        if not sport:
            continue
        overlap = (min(a1, e1) - max(a0, e0)).total_seconds()
        dur = max((a1 - a0).total_seconds(), 1)
        near_start = abs((e0 - a0).total_seconds()) <= 30 * 60
        score = overlap / dur if overlap > 0 else 0.0
        if score >= 0.5 or (near_start and overlap > 0):
            if score > best_score:
                best, best_score = sport, score
    if best:
        return best, f"calendar event ({best_score:.0%} overlap)"
    return None, ""


# ------------------------------------------------------------------ decide

@dataclass
class Settings:
    knn_min_examples: int = 6
    knn_min_conf: float = 0.6
    knn_max_dist: float = 1.6
    fallback: str | None = "basketball"
    fallback_min_spm: float = 30.0


def decide(
    act: dict,
    knn: KNN | None,
    events: list[tuple[dt.datetime, dt.datetime, str]],
    settings: Settings,
    sports: dict = SPORTS,
) -> Decision:
    name = act.get("activityName")
    if not is_default_name(name):
        s = sport_from_text(name, sports)
        if s:
            return Decision(s, "activity name")

    s, why = calendar_sport(act, events, sports)
    if s:
        return Decision(s, why)

    f = features(act)
    knn_note = "no history"
    if knn and len(knn.examples) >= settings.knn_min_examples:
        s, conf, nearest, counts = knn.predict(f)
        votes = ", ".join(f"{k} {v}" for k, v in sorted(counts.items(), key=lambda x: -x[1]))
        if s is None:
            knn_note = "not enough data on this session to compare"
        elif nearest is not None and nearest > settings.knn_max_dist:
            knn_note = f"unlike any past session (nearest {nearest:.2f})"
        elif conf < settings.knn_min_conf:
            knn_note = f"history split ({votes}; {conf:.0%})"
        else:
            return Decision(s, f"history ({votes}; {conf:.0%} sure, nearest {nearest:.2f})")
    elif knn:
        knn_note = f"only {len(knn.examples)} labelled sessions (need {settings.knn_min_examples})"

    fb = settings.fallback
    if fb and fb in sports:
        spm = f.get("spm")
        if spm is None or spm >= settings.fallback_min_spm:
            spm_txt = "no step data" if spm is None else f"{spm:.0f} steps/min"
            return Decision(fb, f"fallback ({knn_note}; {spm_txt})")
        return Decision(None, f"unsure: {knn_note}; only {spm:.0f} steps/min, too still for {fb}")
    return Decision(None, f"unsure: {knn_note}")
