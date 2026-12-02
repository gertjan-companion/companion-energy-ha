"""Upload a meter's history from the recorder's statistics.

Home Assistant keeps 5-minute statistics for about 10 days and hourly ones
for good. Before the first whole hour the 5-minute statistics cover, each
hour's amount is spread evenly over its intervals; from there on the real
5-minute amounts are used. Re-sending a timestamp overwrites it, so a
backfill can be run again, or overlap what a meter link already sent.
"""

from __future__ import annotations

from .meter_link import STATISTICS_PERIOD, interval_points, period_amounts, point

HOUR = 3600


def _ceil(ts: float, step: int) -> float:
    return -(-ts // step) * step


def backfill_points(
    hour_rows: list[dict],
    short_rows: list[dict],
    step: int,
    start: float,
    end: float,
) -> list[dict]:
    """Points of *step* seconds (an hour at most) covering [start, end).

    *hour_rows* and *short_rows* are hourly and 5-minute statistics rows
    ({"start": epoch, "sum": total}) in the API's unit, oldest first, each
    from one period before *start* so the first amount has a base. Negative
    amounts become 0; hours or periods after a gap are left out.
    """
    start, end = _ceil(start, step), end // step * step
    # 5-minute amounts start one period after the first row. When they cover
    # the whole range, use them throughout: the current hour has no hourly
    # row yet. Otherwise switch over at a whole hour, so no hour is half
    # spread and half real.
    if not short_rows:
        cutoff = end
    elif short_rows[0]["start"] + STATISTICS_PERIOD <= start:
        cutoff = start
    else:
        cutoff = _ceil(short_rows[0]["start"] + STATISTICS_PERIOD, HOUR)
    cutoff = min(max(cutoff, start), end)

    points = []
    per_hour = HOUR // step
    for hour, amount in sorted(period_amounts(hour_rows, HOUR).items()):
        for i in range(per_hour):
            ts = hour + i * step
            if start <= ts < cutoff:
                points.append(point(ts, max(amount, 0.0) / per_hour))

    if cutoff < end:
        recent, _ = interval_points(short_rows, step, cutoff)
        end_stamp = point(end, 0)["timestamp_utc"]
        points += [p for p in recent if p["timestamp_utc"] < end_stamp]
    return points
