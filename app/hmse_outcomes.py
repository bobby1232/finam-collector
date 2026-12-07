"""Forward outcomes with explicit trading-calendar, continuity and rollover checks."""

from bisect import bisect_left

from .hmse_features import MINUTE, contract_for

HORIZONS = ("5m", "15m", "30m", "60m", "120m", "180m", "300m", "600m", "1d", "3d", "5d")
BARRIERS = (50, 100, 150, 200, 300, 500, 750, 1000, 1500)
TRAJECTORY = ("5m", "15m", "30m", "60m", "120m", "180m", "300m", "600m", "1d", "3d", "5d")


class ExtremumIndex:
    """Range and first-hit queries over one side of the observed minute series."""

    def __init__(self, values):
        size = 1 << max(0, (len(values) - 1).bit_length())
        self.size = size
        self.tree = [(-float("inf"), 0)] * (size * 2)
        for i, value in enumerate(values):
            self.tree[size + i] = (value, -i)
        for i in reversed(range(1, size)):
            self.tree[i] = max(self.tree[2 * i], self.tree[2 * i + 1])

    def nodes(self, start, end):
        start += self.size
        end += self.size
        right = []
        while start < end:
            if start % 2:
                yield start
                start += 1
            if end % 2:
                end -= 1
                right.append(end)
            start //= 2
            end //= 2
        yield from reversed(right)

    def peak(self, start, end):
        value, index = max(self.tree[node] for node in self.nodes(start, end))
        return value, -index

    def first(self, start, end, threshold):
        for node in self.nodes(start, end):
            if self.tree[node][0] < threshold:
                continue
            while node < self.size:
                node *= 2
                if self.tree[node][0] < threshold:
                    node += 1
            return node - self.size
        return None


class MinutePath:
    def __init__(self, symbol, minutes, calendar, as_of):
        self.calendar = calendar
        self.as_of = as_of
        self.rows = minutes
        self.times = [x["timestamp"] for x in minutes]
        self.highs = ExtremumIndex([float(row["high"]) for row in minutes])
        self.lows = ExtremumIndex([-float(row["low"]) for row in minutes])
        self.contracts = [contract_for(symbol, row) for row in minutes]
        self.runs = []
        run = 0
        for i, row in enumerate(minutes):
            at = self.times[i]
            valid = row["valid_ohlc"] and self.contracts[i] and calendar.slot(at) is not None
            if i and (
                not valid
                or not minutes[i - 1]["valid_ohlc"]
                or self.contracts[i - 1] != self.contracts[i]
                or calendar.slot(self.times[i - 1]) is None
                or calendar.count(self.times[i - 1] + MINUTE, at)
            ):
                run += 1
            self.runs.append(run if valid else None)

    def outcomes(self, at, contract, close, horizons, barriers):
        starts = bisect_left(self.times, at)
        windows = {}
        complete = []
        for horizon in horizons:
            end = self.calendar.horizon_end(at, horizon)
            if end is None or end > self.as_of:
                windows[horizon] = ("INCOMPLETE", end, None)
                continue
            stop = bisect_left(self.times, end, lo=starts)
            expected = self.calendar.count(at, end)
            if horizon.endswith("m") and expected == 0:
                windows[horizon] = ("NO_TRADING", end, None)
            elif starts < stop and (
                self.contracts[starts] != contract or self.contracts[stop - 1] != contract
            ):
                windows[horizon] = ("CONTRACT_BOUNDARY", end, None)
            elif (
                stop - starts != expected
                or starts == stop
                or self.runs[starts] is None
                or self.runs[starts] != self.runs[stop - 1]
            ):
                windows[horizon] = ("DATA_GAP", end, None)
            else:
                complete.append(stop)
                windows[horizon] = ("COMPLETE", end, stop)

        if complete:
            last = max(complete)
            hits = {
                str(float(level)): (
                    self.highs.first(starts, last, close + level),
                    self.lows.first(starts, last, level - close),
                )
                for level in barriers
            }
        else:
            hits = {}

        for horizon, (status, end, stop) in windows.items():
            result = {"status": status, "end_at": end.isoformat() if end else None}
            if status == "COMPLETE":
                high, high_index = self.highs.peak(starts, stop)
                low, low_index = self.lows.peak(starts, stop)
                result.update(
                    change=float(self.rows[stop - 1]["close"]) - close,
                    max_up=high - close,
                    max_down=-low - close,
                    mfe=max(0.0, high - close),
                    mae=min(0.0, -low - close),
                    max_at=self.times[high_index].isoformat(),
                    min_at=self.times[low_index].isoformat(),
                    max_after_minutes=(self.times[high_index] - at) / MINUTE,
                    min_after_minutes=(self.times[low_index] - at) / MINUTE,
                    bars=stop - starts,
                    barriers={
                        key: self.barrier(at, stop, upper, lower)
                        for key, (upper, lower) in hits.items()
                    },
                )
            yield horizon, result

    def barrier(self, at, stop, upper, lower):
        upper = upper if upper is not None and upper < stop else None
        lower = lower if lower is not None and lower < stop else None
        if upper is None and lower is None:
            first = "NEITHER"
        elif lower is None:
            first = "UP"
        elif upper is None:
            first = "DOWN"
        elif upper == lower:
            first = "AMBIGUOUS"
        else:
            first = "UP" if upper < lower else "DOWN"
        # A hit timestamp identifies a minute bucket. Within-minute order is unknown.
        return [
            first,
            (self.times[upper] - at) / MINUTE if upper is not None else None,
            (self.times[lower] - at) / MINUTE if lower is not None else None,
        ]
