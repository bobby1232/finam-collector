"""Bounded aggregate research over historical features and minute outcomes."""

from bisect import bisect_right
from collections import Counter
from datetime import date, datetime
from heapq import heappush, heapreplace
from math import exp, isfinite, sqrt
from statistics import mean, median, pstdev
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from .analysis import wilson
from .chart_sessions import MOSCOW, midnight
from .hmse_features import DAY, SCALES, WEIGHTS
from .hmse_outcomes import BARRIERS, HORIZONS, TRAJECTORY
from .hmse_store import FEATURE_VERSION, OUTCOME_VERSION

PRESETS = {7, 30, 90, 180, 365, 730}
MIN_RELIABLE = 30
MAX_EPISODES = 30
FEATURE_NAMES = {
    *{key for group in SCALES.values() for key in group},
    "atr14",
    "candle_direction",
    "volume",
    "volume_direction",
    "local_high",
    "local_low",
    "correction_points",
    "rebound_points",
    "session_vwap",
    "bid_depth",
    "ask_depth",
    "aggressive_buy_size",
    "aggressive_sell_size",
    "delta",
    "cumulative_delta",
    "open_interest",
    *{f"ema{n}{suffix}" for n in (20, 50, 100, 200) for suffix in ("", "_distance_atr")},
    *{f"above_ema{n}" for n in (20, 50, 100, 200)},
    "ema20_50_atr",
    "price_up_volume_up",
    "price_up_volume_down",
    "price_down_volume_up",
    "price_down_volume_down",
    *{
        f"rsi_{kind}_{frame}"
        for kind in ("zone", "speed")
        for frame in ("1m", "5m", "15m", "1h", "4h", "1d")
    },
}
DEFAULT_SCALES = {key: scale for group in SCALES.values() for key, scale in group.items()}
ADAPTATION = (0, 0.25, 0.5, 1)
BASE_FIELDS = ("change", "mfe", "mae", "max_up", "max_down")
MAX_OBSERVATIONS = 250_000


def parse_date_boundary(value):
    if isinstance(value, str) and len(value) == 10:
        return midnight(date.fromisoformat(value))
    return value


DateBoundary = Annotated[AwareDatetime, BeforeValidator(parse_date_boundary)]


class Interval(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    min: float | None = Field(default=None, ge=-1e18, le=1e18)
    max: float | None = Field(default=None, ge=-1e18, le=1e18)

    @model_validator(mode="after")
    def valid(self):
        if self.min is None and self.max is None:
            raise ValueError("Provide at least one bound")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min must not exceed max")
        return self


class ResearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    symbol: str = Field(default="SI@CONT", pattern=r"^[A-Za-z0-9._-]{1,40}@[A-Za-z0-9._-]{1,16}$")
    as_of: AwareDatetime | None = None
    lookback_days: int | str = 90
    start_date: DateBoundary | None = None
    end_date: DateBoundary | None = None
    mode: str = Field(default="SIMILARITY", pattern="^(EXACT|SIMILARITY|ADAPTIVE)$")
    feature_mode: str = Field(default="BASIC", pattern="^(BASIC|ADVANCED)$")
    feature_filters: dict[str, Interval] = Field(default_factory=dict, max_length=24)
    feature_weights: dict[str, float] = Field(default_factory=dict, max_length=7)
    reference_features: dict[str, float] = Field(default_factory=dict, max_length=60)
    observed_price: float | None = Field(default=None, gt=0)
    min_similarity: float = Field(default=65, ge=0, le=100)
    min_feature_coverage: float = Field(default=0.55, gt=0, le=1)
    horizons: list[str] = Field(default_factory=lambda: list(HORIZONS), min_length=1, max_length=12)
    price_barriers: list[float] = Field(
        default_factory=lambda: list(BARRIERS), min_length=1, max_length=12
    )
    min_sample_size: int = Field(default=30, ge=1, le=300)
    top_n: int = Field(default=10, ge=0, le=MAX_EPISODES)

    @model_validator(mode="after")
    def valid(self):
        if self.lookback_days != "all" and self.lookback_days not in PRESETS:
            raise ValueError("lookback_days must be 7, 30, 90, 180, 365, 730 or all")
        if (
            set(self.feature_filters) - FEATURE_NAMES
            or set(self.reference_features) - FEATURE_NAMES
        ):
            raise ValueError("Unknown feature name")
        if self.mode != "SIMILARITY" and not self.feature_filters:
            raise ValueError("Exact and adaptive matching require feature_filters")
        if set(self.feature_weights) - WEIGHTS.keys() or any(
            not isfinite(w) or not 0 <= w <= 100 for w in self.feature_weights.values()
        ):
            raise ValueError("Invalid feature group or weight")
        if not any(w for g, w in self.weights().items()):
            raise ValueError("At least one available group weight must be positive")
        if any(not isfinite(v) or abs(v) > 1e18 for v in self.reference_features.values()):
            raise ValueError("Reference factors must be finite")
        self.horizons = [
            f"{60 * int(h[:-1])}m"
            if h.endswith("h") and 2 <= len(h) <= 3 and h[:-1].isascii() and h[:-1].isdigit()
            else h
            for h in self.horizons
        ]
        for horizon in self.horizons:
            if (
                not horizon[:-1].isascii()
                or not horizon[:-1].isdigit()
                or len(horizon) > 5
                or not (
                    horizon[-1] == "m"
                    and 1 <= int(horizon[:-1]) <= 1440
                    or horizon[-1] == "d"
                    and 1 <= int(horizon[:-1]) <= 10
                )
                or horizon[0] == "0"
            ):
                raise ValueError("Use horizons such as 15m (1–1440) or 3d (1–10 trading days)")
        if not all(isfinite(x) and 0 < x <= 1_000_000 for x in self.price_barriers):
            raise ValueError("Price barriers must be positive and no greater than 1000000")
        if len(set(self.horizons)) != len(self.horizons) or len(set(self.price_barriers)) != len(
            self.price_barriers
        ):
            raise ValueError("Duplicate horizon or barrier")
        if self.start_date and self.end_date and self.start_date >= self.end_date:
            raise ValueError("start_date must precede end_date")
        return self

    def weights(self):
        weights = {**WEIGHTS, **self.feature_weights}
        if self.feature_mode == "BASIC":
            weights.pop("microstructure")
        return weights


def similarity(target, vector, weights):
    available = total = squared = target_available = 0.0
    for group, weight in weights.items():
        scales = SCALES[group]
        shared = [
            ((target[k] - vector[k]) / scale) ** 2
            if abs(target[k] - vector[k]) <= scale * 5
            else 25
            for k, scale in scales.items()
            if k in target and k in vector
        ]
        target_available += weight * sum(k in target for k in scales) / len(scales)
        total += weight
        if shared:
            share = weight * len(shared) / len(scales)
            available += share
            squared += share * mean(shared)
    return (
        100 * exp(-sqrt(squared / available)) if available else None,
        available / target_available if target_available else 0,
        available / total,
    )


def filter_levels(filters):
    levels = []
    for expansion in ADAPTATION:
        bounds = {}
        for name, interval in filters.items():
            low, high = interval.min, interval.max
            # One-sided filters can widen as well; expose the actual bounds used.
            scale = DEFAULT_SCALES.get(name)
            if scale is None:
                scale = abs(high - low) if low is not None and high is not None else 0
            bounds[name] = {
                "min": low - scale * expansion if low is not None else None,
                "max": high + scale * expansion if high is not None else None,
            }
        levels.append(bounds)
    return levels


def matches(vector, filters):
    return all(
        key in vector
        and (bounds["min"] is None or vector[key] >= bounds["min"])
        and (bounds["max"] is None or vector[key] <= bounds["max"])
        for key, bounds in filters.items()
    )


def status(n):
    thresholds = (1, 10, 30, 100, 300)
    return (
        "DATA_UNAVAILABLE",
        "INSUFFICIENT_DATA",
        "LOW_SAMPLE",
        "MODERATE_SAMPLE",
        "GOOD_SAMPLE",
        "LARGE_SAMPLE",
    )[bisect_right(thresholds, n)]


def percentile(ordered, p):
    index = (len(ordered) - 1) * p / 100
    lower = int(index)
    next_value = ordered[min(lower + 1, len(ordered) - 1)]
    return ordered[lower] + (next_value - ordered[lower]) * (index - lower)


def distribution(values):
    if not values:
        return None
    values = sorted(values)
    return {
        "n": len(values),
        "mean": mean(values),
        "median": median(values),
        "stddev": pstdev(values),
        **{f"p{p}": percentile(values, p) for p in (10, 25, 50, 75, 90)},
    }


def frequency(successes, n):
    return {
        "count": successes,
        "n": n,
        "frequency": successes / n if n >= MIN_RELIABLE else None,
        "wilson95": wilson(successes, n) if n >= MIN_RELIABLE else None,
    }


def histogram(values, minimum=None, maximum=None):
    if not values:
        return []
    low = min(values) if minimum is None else minimum
    high = max(values) if maximum is None else maximum
    if low == high:
        return [{"min": low, "max": high, "count": len(values)}]
    step = (high - low) / 10
    counts = [0] * 10
    for value in values:
        counts[min(9, max(0, int((value - low) / step)))] += 1
    return [
        {"min": low + i * step, "max": low + (i + 1) * step, "count": count}
        for i, count in enumerate(counts)
    ]


class Independent:
    """Earliest-first disjoint windows and incremental statistics."""

    def __init__(self, *, baseline=False):
        self.end = None
        self.n = 0
        self.excluded = Counter()
        self.baseline = baseline
        self.strata = set()
        self.changes = []
        self.moves = {
            unit: {key: [] for key in BASE_FIELDS} for unit in ("points", "percent", "atr_units")
        }
        self.times = {"max_after_minutes": [], "min_after_minutes": []}
        self.hits = Counter()
        self.first = Counter()
        self.hit_times = {}
        self.trace = {}
        self.bands = {}

    def add(self, row, outcome, cutoff, excluded_after, score=None, trace=None):
        at = row["observed_at"]
        if not outcome:
            self.excluded["NOT_MATERIALIZED"] += 1
            return
        if outcome["status"] != "COMPLETE":
            self.excluded[outcome["status"]] += 1
            return
        end = datetime.fromisoformat(outcome["end_at"])
        if end > cutoff or (excluded_after is not None and end > excluded_after):
            self.excluded["CURRENT_EPISODE_OR_CUTOFF"] += 1
            return
        if self.end is not None and at < self.end:
            self.excluded["OVERLAP"] += 1
            return
        self.end = end
        self.n += 1
        self.changes.append(outcome["change"])
        for key, (first, upper, lower) in outcome["barriers"].items():
            self.first[key, first] += 1
            for side, elapsed in (("up", upper), ("down", lower)):
                if elapsed is not None:
                    self.hits[key, side] += 1
                    if not self.baseline:
                        self.hit_times.setdefault((key, side), []).append(elapsed)
        if self.baseline:
            return

        self.strata.add(stratum(row))
        close, atr = row["ohlcv"]["close"], row["features"].get("atr14")
        for key in BASE_FIELDS:
            value = outcome[key]
            self.moves["points"][key].append(value)
            self.moves["percent"][key].append(100 * value / close)
            if atr:
                self.moves["atr_units"][key].append(value / atr)
        for key, values in self.times.items():
            values.append(outcome[key])
        if score is not None:
            band = (
                "0–49.99"
                if score < 50
                else "50–69.99"
                if score < 70
                else "70–84.99"
                if score < 85
                else "85–100"
            )
            self.bands.setdefault(band, []).append(outcome["change"])
        for horizon, change in (trace or {}).items():
            self.trace.setdefault(horizon, []).append(change)

    def close_frequency(self, *, positive):
        count = sum(x > 0 if positive else x < 0 for x in self.changes)
        return frequency(count, self.n)

    def summarize(self, barriers, baseline=None):
        targets = {}
        for level in barriers:
            key = str(float(level))
            sides = {}
            for side in ("up", "down"):
                item = frequency(self.hits[key, side], self.n)
                elapsed = self.hit_times.get((key, side))
                item["median_minutes"] = median(elapsed) if elapsed else None
                if baseline is not None:
                    base = frequency(baseline.hits[key, side], baseline.n)
                    item["baseline"] = base
                    item["lift"] = (
                        item["frequency"] / base["frequency"]
                        if item["frequency"] is not None and base["frequency"]
                        else None
                    )
                sides[side] = item
            targets[key] = {
                **sides,
                "first": {k: self.first[key, k] for k in ("UP", "DOWN", "NEITHER", "AMBIGUOUS")},
            }
        midpoint = self.n // 2
        result = {
            "independent_episodes": self.n,
            "effective_sample_size": self.n,
            "status": status(self.n),
            "excluded": dict(self.excluded),
            **{
                unit: {key: distribution(values) for key, values in measures.items()}
                for unit, measures in self.moves.items()
            },
            "positive_close": self.close_frequency(positive=True),
            "negative_close": self.close_frequency(positive=False),
            **{key: distribution(values) for key, values in self.times.items()},
            "barriers": targets,
            "change_histogram": histogram(self.changes),
            "similarity_bands": {
                band: distribution(changes) for band, changes in self.bands.items()
            },
            "stability": {
                "earlier": distribution(self.changes[:midpoint]),
                "later": distribution(self.changes[midpoint:]),
                "represented_months": len({month for month, _, _ in self.strata}),
            },
        }
        if baseline is not None:
            result["baseline"] = {
                "independent_episodes": baseline.n,
                "change_points": distribution(baseline.changes),
                "positive_close": baseline.close_frequency(positive=True),
                "negative_close": baseline.close_frequency(positive=False),
                "strata": "Moscow calendar month, session and market regime among analogs",
            }
        return result


def selection_row(row):
    return {k: row[k] for k in ("observed_at", "session", "market_regime", "ohlcv", "features")}


def stratum(row):
    return (
        row["observed_at"].astimezone(MOSCOW).strftime("%Y-%m"),
        row["session"],
        row["market_regime"],
    )


class Level:
    def __init__(self, name, filters, horizons, top_n):
        self.name = name
        self.filters = filters
        self.episodes = {h: Independent() for h in horizons}
        self.scores = []
        self.total = 0
        self.coverage = 0.0
        self.absolute_coverage = 0.0
        self.trace_horizon = max(horizons, key=horizon_length)
        self.top_n = top_n
        self.top = []

    def add(self, row, outcomes, cutoff, exclude, score, coverage, absolute):
        self.total += 1
        self.coverage += coverage
        self.absolute_coverage += absolute
        if score is not None:
            self.scores.append(score)
        for horizon, sample in self.episodes.items():
            trace = None
            if horizon == self.trace_horizon:
                trace = {
                    key: value["change"]
                    for key, value in outcomes.items()
                    if key in self.episodes
                    and value["status"] == "COMPLETE"
                    and outcomes.get(horizon, {}).get("end_at")
                    and datetime.fromisoformat(value["end_at"])
                    <= datetime.fromisoformat(outcomes[horizon]["end_at"])
                }
            sample.add(row, outcomes.get(horizon), cutoff, exclude, score, trace)
        if self.top_n:
            key = (score if score is not None else -1, row["observed_at"])
            if len(self.top) < self.top_n or key > self.top[0][:2]:
                episode_outcomes = {}
                for h, value in outcomes.items():
                    end = value["end_at"]
                    if end and datetime.fromisoformat(end) > min(cutoff, exclude or cutoff):
                        episode_outcomes[h] = {"status": "CURRENT_EPISODE_OR_CUTOFF"}
                    elif h in self.episodes:
                        episode_outcomes[h] = with_units(value, row)
                record = {
                    **selection_row(row),
                    "actual_contract": row["actual_contract"],
                    "similarity_score": score,
                    "feature_coverage": coverage,
                    "absolute_feature_coverage": absolute,
                    "outcomes": episode_outcomes,
                }
                if len(self.top) < self.top_n:
                    heappush(self.top, (*key, record))
                else:
                    heapreplace(self.top, (*key, record))


def level_trajectory(level, horizons):
    cohort = level.episodes[level.trace_horizon]
    return [
        {"horizon": h, **distribution(cohort.trace[h])}
        for h in sorted(horizons, key=horizon_length)
        if cohort.trace.get(h)
    ]


def horizon_length(horizon):
    return int(horizon[:-1]) * (1441 if horizon.endswith("d") else 1)


def with_units(value, row):
    if value["status"] != "COMPLETE":
        return value
    atr = row["features"].get("atr14")
    close = row["ohlcv"]["close"]
    return {
        **value,
        "percent": {k: value[k] * 100 / close for k in BASE_FIELDS},
        "atr_units": {k: value[k] / atr for k in BASE_FIELDS} if atr else None,
    }


def research(repository, request, now):
    cutoff = request.as_of or now
    if cutoff > now:
        raise ValueError("as_of must be in the past")
    end = request.end_date or cutoff
    if end > cutoff:
        raise ValueError("end_date must not be later than as_of")
    with repository.connection(read_only=True) as conn:
        return run(repository, conn, request, cutoff, end)


def run(repository, conn, request, cutoff, end):
    symbol = request.symbol
    bounds = repository.bounds(conn, symbol, cutoff)
    start = request.start_date or (
        bounds["first_at"] or end - DAY
        if request.lookback_days == "all"
        else end - int(request.lookback_days) * DAY
    )
    if start >= end:
        raise ValueError("Research interval must have positive duration")
    ref = repository.feature_at(conn, symbol, cutoff)
    target = {**(ref["features"] if ref else {}), **request.reference_features}
    exclude = ref["observed_at"] if ref else None
    level_bounds = filter_levels(request.feature_filters)
    if request.mode == "ADAPTIVE":
        levels = [
            Level(f"ADAPTIVE_{x}" if x else "EXACT", filters, request.horizons, request.top_n)
            for x, filters in zip(ADAPTATION, level_bounds, strict=True)
        ]
    else:
        levels = [Level(request.mode, level_bounds[0], request.horizons, request.top_n)]
    weights = request.weights()
    horizon_set = tuple(dict.fromkeys((*request.horizons, *TRAJECTORY)))
    custom = set(request.horizons) - set(HORIZONS) or set(request.price_barriers) - set(BARRIERS)
    cached_day = None
    path = None

    def get_outcomes(row):
        nonlocal path, cached_day
        stored = row["horizons"] or {}
        if not custom:
            return stored
        day = row["observed_at"].astimezone(MOSCOW).date()
        if day != cached_day:
            path = repository.minute_path(conn, symbol, day, cutoff, horizon_set)
            cached_day = day
        return dict(
            path.outcomes(
                row["observed_at"],
                row["actual_contract"],
                row["ohlcv"]["close"],
                horizon_set,
                request.price_barriers,
            )
        )

    first = last = None
    observed = 0
    exclusions = Counter()
    coverage = repository.coverage(conn, symbol, start, end)
    for row in repository.observations(conn, symbol, start, end):
        observed += 1
        if observed > MAX_OBSERVATIONS:
            raise ValueError("Historical observation limit exceeded; shorten the research interval")
        at = row["observed_at"]
        first = first or at
        last = at
        if exclude is not None and at >= exclude:
            exclusions["CURRENT_REFERENCE"] += 1
            continue
        vector = row["features"]
        score, shared, absolute = similarity(target, vector, weights)
        if request.mode == "SIMILARITY":
            if score is None or shared < request.min_feature_coverage:
                exclusions["INSUFFICIENT_SHARED_FEATURES"] += 1
                continue
            if score < request.min_similarity:
                exclusions["BELOW_SIMILARITY_THRESHOLD"] += 1
                continue
        for level in levels:
            if matches(vector, level.filters):
                level.add(row, get_outcomes(row), cutoff, exclude, score, shared, absolute)
                break  # Disjoint strict and widened cohorts.
        else:
            exclusions["FEATURE_FILTER"] += 1
    # Return widening stages only through the first cohort that reaches
    # the threshold for each requested horizon. Cohort statistics stay separate.
    selected_levels = []
    for level in levels:
        selected_levels.append(level)
        if all(level.episodes[h].n >= request.min_sample_size for h in request.horizons):
            break

    strata = [
        {h: sample.strata for h, sample in level.episodes.items()} for level in selected_levels
    ]
    baseline = [{h: Independent(baseline=True) for h in request.horizons} for _ in selected_levels]
    # Comparable unconditional baseline. It may include matched observations.
    cached_day = None
    comparable = {"|".join(s) for groups in strata for values in groups.values() for s in values}
    if comparable:
        for row in repository.observations(conn, symbol, start, end, comparable):
            if exclude is not None and row["observed_at"] >= exclude:
                continue
            key = stratum(row)
            users = [
                (i, h)
                for i, groups in enumerate(strata)
                for h in request.horizons
                if key in groups[h]
            ]
            if users:
                outcomes = get_outcomes(row)
                for i, h in users:
                    baseline[i][h].add(row, outcomes.get(h), cutoff, exclude)

    outputs = []
    for i, level in enumerate(selected_levels):
        summaries = {
            h: sample.summarize(request.price_barriers, baseline[i][h])
            for h, sample in level.episodes.items()
        }
        outputs.append(
            {
                "level": level.name,
                "effective_filters": level.filters,
                "matches": level.total,
                "similarity": distribution(level.scores),
                "mean_feature_coverage": level.coverage / level.total if level.total else None,
                "mean_absolute_feature_coverage": level.absolute_coverage / level.total
                if level.total
                else None,
                "similarity_histogram": histogram(level.scores, 0, 100),
                "horizons": summaries,
                "trajectory_cohort_horizon": (
                    level.trace_horizon if level.episodes[level.trace_horizon].n else None
                ),
                "trajectory": level_trajectory(level, request.horizons),
                "episodes": [item[2] for item in sorted(level.top, reverse=True)],
            }
        )
    filtered = sum(x.total for x in selected_levels)
    reason = None
    if not filtered:
        if not bounds["first_at"]:
            reason = "HMS_NO_MINUTE_SOURCE"
        elif not observed:
            reason = "HMS_NO_HISTORICAL_FEATURES"
        elif not target and request.mode == "SIMILARITY":
            reason = "HMS_NO_REFERENCE_FEATURES"
        else:
            reason = "HMS_NO_MATCHES"
    return {
        "status": "COMPLETE" if filtered else "DATA_UNAVAILABLE",
        "reason_code": reason,
        "symbol": symbol,
        "mode": request.mode,
        "feature_mode": request.feature_mode,
        "as_of": cutoff,
        "requested_start": start,
        "requested_end": end,
        "first_observation": first,
        "last_observation": last,
        "actual_depth_days": (last - first) / DAY if first and last else None,
        "observations": observed,
        "coverage": coverage,
        "diagnostics": {
            "features": observed,
            "candidates": observed - exclusions["CURRENT_REFERENCE"],
            "filtered": filtered,
            "excluded_before_matching": {"CURRENT_REFERENCE": exclusions["CURRENT_REFERENCE"]},
            "excluded_by_filter": {
                reason: n for reason, n in exclusions.items() if reason != "CURRENT_REFERENCE"
            },
        },
        "feature_version": FEATURE_VERSION,
        "methodology_version": OUTCOME_VERSION,
        "effective_weights": weights,
        "weights_source": "expert_defaults_with_request_overrides",
        "reference": {
            "closed_at": exclude,
            "closed_price": ref["ohlcv"]["close"] if ref else None,
            "observed_price": request.observed_price,
            "features": target,
            "lag_seconds": (cutoff - exclude).total_seconds() if exclude else None,
            "explicit_features": sorted(request.reference_features),
        },
        "levels": outputs,
        "min_sample_size": request.min_sample_size,
        "sample_threshold_met_on_one_level": any(
            all(
                s["independent_episodes"] >= request.min_sample_size for s in x["horizons"].values()
            )
            for x in outputs
        ),
        "similarity_unit": "0–100 distance score",
        "interval_method": "Nominal Wilson 95%, at least 30 non-overlapping windows",
    }
