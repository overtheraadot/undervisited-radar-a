#!/usr/bin/env python3
"""Undervisited Radar: rank the next Roblox breakout.

Reads one snapshot ({"snapshot_date": ..., "games": [...]}) from
/input/<id>.in and writes {"ranked": [...]} to /output/<id>.out:
the eligible games (under 25,000 visits) most likely to pass
100,000 visits within the 30 days after the snapshot, likeliest first.

Method (fitted on the 12 public practice snapshots the kit ships):
each eligible game is scored by its estimated probability of breaking
out.  The estimate is multiplicative, built from the ingredients the
bounty brief names:

  * recent volume -- the game's sustained daily level (median of its
    last 3 days, so a single spike day cannot inflate it);
  * growth ratio -- that level divided by the median of the days
    before it (how fast the game is climbing);
  * staying power -- the share of visits that became favorites and
    the average session length (a game that keeps its players keeps
    growing; this matters for growers, not for flat games);
  * spike penalty -- a game whose biggest day towers over the rest
    and is already fading, or whose last two days jump 10x over
    everything before them, is scored off its pre-spike level, in
    the faded-spike class;
  * week strength -- the whole platform's drift, read off the
    established games (visits >= 25,000): viral weeks lift every
    grower, quiet weeks drag them down, and the weakest weeks are
    weeks where nothing breaks out at all.

For a game, breakout needs its 30-day future visits to reach
100,000 - visits.  Dividing that headroom by the game's level gives
the multiplier K the future must achieve; the practice snapshots say
how K is distributed for games of each growth class (fitted here as
a lognormal per class, mu/sd below).  The score is the chance that
the game's K beats what it needs, after the staying-power and
week-strength adjustments.

Only games with a real chance are listed (score >= 0.25), at most 4
in a quiet week, 7 in a normal week, 10 in a viral week.  When the
platform drift is at the very bottom -- a week where nothing breaks
out -- the answer is the empty list, which is the only passing
answer for such a week.

Python 3.13 standard library only.  No network, no randomness:
the same snapshot always produces the same bytes.
"""

import json
import math
import os
import statistics
import sys

# --- thresholds -------------------------------------------------------
ELIGIBLE_MAX = 25000          # a game is eligible below this many visits
BREAKOUT_TARGET = 100000      # visits a breakout must reach
MIN_PROB = 0.25               # only list games at least this likely
EMPTY_DRIFT = 0.983           # below this drift, answer with []
CAP_QUIET = 4                 # max picks, quiet week (drift < 0.999)
CAP_NORMAL = 7                # max picks, normal week (drift < 1.010)
CAP_VIRAL = 10                # max picks, viral week
NEW_LAUNCH_LEVEL_CAP = 1000.0  # launch-day volume above this is a spike, not a level

# --- fitted K distributions ------------------------------------------
# For each growth class, the distribution of K = (30-day future visits)
# / (sustained daily level), fitted as a lognormal (mu, sd of log K) on
# the 12 public practice snapshots.  n is the number of games fitted.
K_DIST = {
    "fade": (3.6835, 0.6391),      # n=237, one-day spike already fading
    "j<0.8": (2.9177, 0.4511),    # n=453, shrinking
    "j0.8-1.2": (3.3888, 0.6232),  # n=823, flat
    "j1.2-2": (3.6826, 0.7098),    # n=371, mild growth
    "j2-3": (4.4488, 0.7596),      # n=99, strong growth
    "j3-10": (4.9456, 0.8391),     # n=67, steep steady growth
    "j5-10f": (5.0183, 1.0453),    # n=8, steep but sudden (wide spread)
    "new_other": (3.3680, 0.8819),  # n=176, new launch, ordinary week
    "new_viral": (3.6938, 1.2819),  # n=46, new launch, viral week
}


def median(values):
    """Median of a list, 0.0 when empty."""
    return float(statistics.median(values)) if values else 0.0


def platform_drift(games):
    """Median daily growth factor of the established games.

    In a viral week the whole platform drifts up, established games
    included; in a quiet week it drifts down; in a week where nothing
    breaks out it is slowest of all.  One number per snapshot.
    """
    factors = []
    for game in games:
        if game.get("visits", 0) < ELIGIBLE_MAX:
            continue
        daily = game.get("daily_visits") or []
        points = [(i, math.log(v)) for i, v in enumerate(daily) if v > 0]
        if len(points) < 5:
            continue
        n = len(points)
        sx = sum(p[0] for p in points)
        sy = sum(p[1] for p in points)
        sxx = sum(p[0] ** 2 for p in points)
        sxy = sum(p[0] * p[1] for p in points)
        denom = n * sxx - sx * sx
        if denom:
            factors.append(math.exp((n * sxy - sx * sy) / denom))
    factors.sort()
    return factors[len(factors) // 2] if factors else 1.0


def week_factor(drift):
    """How much the week's platform drift lifts or drags a grower."""
    if drift < EMPTY_DRIFT:
        return 0.15
    if drift < 0.999:
        return 0.55
    if drift < 1.010:
        return 1.0
    return 1.25


def staying_power(game):
    """Staying power from favorites share and session length.

    Calibrated so a typical game scores ~1.0; a game players love and
    linger in scores up to ~1.9, a game nobody favorites ~0.5.
    """
    visits = max(1, game.get("visits", 0))
    fav_rate = game.get("favorites", 0) / visits
    session = game.get("avg_session_min", 0) or 0
    raw = 0.35 + 0.03 * session + 8.0 * fav_rate
    return min(2.0, max(0.5, raw)) / 1.07


def spike_peak(game):
    """(index, value) of the game's biggest day."""
    daily = game.get("daily_visits") or []
    if not daily:
        return -1, 0
    peak = max(daily)
    return daily.index(peak), peak


def is_fading_spike(game):
    """True when one day towers over the rest and is already fading.

    The peak must be at least 3x the game's typical day, must not be
    the most recent day, and the last day must already be under 60%
    of the peak -- a launch spike on its way down, not growth.
    """
    daily = game.get("daily_visits") or []
    if len(daily) < 4:
        return False
    idx, peak = spike_peak(game)
    if peak <= 3 * median(daily):
        return False
    if idx > len(daily) - 2:
        return False
    return daily[-1] < 0.6 * peak


def is_late_spike(game):
    """True when the last two days tower over everything before them.

    A flat game that jumps 10x in its final two days is a spike that
    has not had time to fade yet.  Practice data: 81 such games, 0
    breakouts; genuine steep growers top out near 9x, so the 10x line
    keeps the growers and drops only the spikes.
    """
    daily = game.get("daily_visits") or []
    if len(daily) < 4:
        return False
    if sum(1 for v in daily if v > 0) < 4:
        return False
    before = [v for v in daily[:-2] if v > 0]
    if not before:
        return False
    return max(daily[-2:]) > 10 * median(before)


def is_spike(game):
    """A one-day spike, fading or too fresh to have faded yet."""
    return is_fading_spike(game) or is_late_spike(game)


def sustained_level(game):
    """The game's recent daily level, spike-resistant.

    Median of the last 3 days for an established game; for a spike,
    the median of the days before the spike (the level the game
    actually sustains); for a brand-new launch, its latest day.
    """
    daily = game.get("daily_visits") or []
    nonzero = sum(1 for v in daily if v > 0)
    if nonzero <= 3:
        return float(daily[-1]) if daily else 0.0
    if is_fading_spike(game):
        idx, peak = spike_peak(game)
        before = daily[:idx]
        if len(before) >= 3:
            return median(before)
        return median([v for v in daily if v != peak])
    if is_late_spike(game):
        return median([v for v in daily[:-2] if v > 0])
    return median(daily[-3:])


def growth_ratio(game):
    """Recent level over the earlier level: how fast it is climbing."""
    daily = game.get("daily_visits") or []
    nonzero = sum(1 for v in daily if v > 0)
    if nonzero < 4:
        return None
    level = sustained_level(game)
    if nonzero >= 10:
        base = median(daily[:-3])
    else:
        base = median([v for v in daily[:-3] if v > 0])
    return level / base if base > 0 else 1.0


def sudden_jump(game):
    """Last-two-days level over the level before them.

    Separates a steep climb that built over the whole fortnight from
    a sudden two-day jump, which usually does not last.
    """
    daily = game.get("daily_visits") or []
    before = median(daily[:-2])
    return median(daily[-2:]) / before if before > 0 else 99.0


def growth_class(game):
    """Which fitted K distribution this game belongs to."""
    daily = game.get("daily_visits") or []
    nonzero = sum(1 for v in daily if v > 0)
    if nonzero <= 3:
        return "new"
    if is_spike(game):
        return "fade"
    ratio = growth_ratio(game)
    if ratio is None:
        return "fade"
    if ratio < 0.8:
        return "j<0.8"
    if ratio < 1.2:
        return "j0.8-1.2"
    if ratio < 2.0:
        return "j1.2-2"
    if ratio < 3.0:
        return "j2-3"
    if ratio < 10.0:
        return "j3-10" if sudden_jump(game) <= 6.0 else "j5-10f"
    return "fade"


def _lognormal_sf(mu, sd, k_needed):
    """P(K >= k_needed) for a lognormal with (mu, sd)."""
    if k_needed <= 0:
        return 0.99
    z = (math.log(k_needed) - mu) / sd
    return max(0.001, min(0.99, 0.5 * math.erfc(z / math.sqrt(2.0))))


def breakout_probability(game, drift):
    """Estimated chance this eligible game passes 100,000 visits.

    headroom / level is the multiplier K the next 30 days must reach;
    the growth class says how K is distributed, and staying power
    (for growers) and the week's drift shift what K is needed.
    """
    daily = game.get("daily_visits") or []
    nonzero = sum(1 for v in daily if v > 0)
    visits = game.get("visits", 0)
    wf = week_factor(drift)
    stay = staying_power(game)
    if nonzero <= 3:
        # New launch: a huge first day is a launch spike, not a level,
        # so cap the level used; what matters is favorites + session.
        level = min(float(daily[-1]) if daily else 0.0, NEW_LAUNCH_LEVEL_CAP)
        if level <= 0:
            return 0.0
        key = "new_viral" if drift >= 1.010 else "new_other"
        mu, sd = K_DIST[key]
        k_needed = (BREAKOUT_TARGET - visits) / level / (stay * wf)
        return _lognormal_sf(mu, sd, k_needed)
    level = sustained_level(game)
    if level <= 0:
        return 0.0
    ratio = growth_ratio(game)
    if ratio is None:
        return 0.0
    # Staying power only sustains growth that is actually there:
    # flat games keep their flat multiplier whatever players think.
    if ratio < 1.2:
        effective_stay = 1.0
    elif ratio < 2.0:
        effective_stay = 1.0 + (stay - 1.0) * 0.4
    else:
        effective_stay = stay
    mu, sd = K_DIST[growth_class(game)]
    k_needed = (BREAKOUT_TARGET - visits) / level / (effective_stay * wf)
    return _lognormal_sf(mu, sd, k_needed)


def rank_snapshot(snapshot):
    """Return the ranked shortlist of game ids for one snapshot."""
    games = snapshot.get("games") or []
    drift = platform_drift(games)
    if drift < EMPTY_DRIFT:
        return []
    if drift < 0.999:
        cap = CAP_QUIET
    elif drift < 1.010:
        cap = CAP_NORMAL
    else:
        cap = CAP_VIRAL
    scored = []
    for game in games:
        if game.get("visits", 0) >= ELIGIBLE_MAX:
            continue
        prob = breakout_probability(game, drift)
        if prob >= MIN_PROB:
            scored.append((prob, game["id"]))
    # Likeliest first; id breaks ties so the output is deterministic.
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [game_id for _, game_id in scored[:cap]]


def main():
    input_dir = os.environ.get("INPUT_DIR", "/input")
    output_dir = os.environ.get("OUTPUT_DIR", "/output")
    inputs = sorted(
        name for name in os.listdir(input_dir) if name.endswith(".in")
    )
    if not inputs:
        return 0
    name = inputs[0]
    with open(os.path.join(input_dir, name), "r", encoding="utf-8") as fh:
        snapshot = json.load(fh)
    ranked = rank_snapshot(snapshot)
    case_id = name[:-3]
    os.makedirs(output_dir, exist_ok=True)
    with open(
        os.path.join(output_dir, case_id + ".out"), "w", encoding="utf-8"
    ) as fh:
        json.dump({"ranked": ranked}, fh)
        fh.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
