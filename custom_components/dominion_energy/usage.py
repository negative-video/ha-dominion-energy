"""Pure helpers for turning interval usage data into hourly statistics.

This module deliberately contains no Home Assistant imports so the logic can be
unit tested without a Home Assistant installation. Every timestamp handled here
is timezone aware (the dompower client always returns America/New_York aware
datetimes), so ``astimezone(UTC)`` is enough to normalize them.
"""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from statistics import median
from typing import Protocol, overload

# Fallback billing period length when the bill forecast is unavailable.
DEFAULT_BILLING_PERIOD_DAYS = 30

# Plausible bounds for a billing period reported by the API. Anything outside
# this range is treated as bogus so fixed charges are never prorated over an
# absurd number of days.
MIN_BILLING_PERIOD_DAYS = 20
MAX_BILLING_PERIOD_DAYS = 45

# A day with fewer non-zero intervals than this is treated as incomplete.
MIN_NONZERO_INTERVALS = 4

# A fully published day has 48 half-hour intervals and extends into the last
# hours of the day. Spring-forward has 46. Fall-back has 48 like any other
# day, not 50: the export has one column for the hour that happens twice.
MIN_COMPLETE_DAY_INTERVALS = 44
MIN_COMPLETE_DAY_LAST_HOUR = 22

# The API pads the hours of a day it has not published yet with zero rows, so
# a day that is only partly there arrives looking structurally complete: every
# interval present, the first few real and the rest 0.000. A day whose readings
# stop and are followed by more zero intervals than this is one of those.
#
# Six hours, on purpose. The one seen in the wild (2026-11-01, the DST
# fall-back day) had 44 zero intervals after four real ones, so anything from
# a couple of hours up would have caught it; the margin is for a household
# that really does import nothing for an evening. Shorter gaps are left to
# `find_mismatched_days()`, which catches them a day later.
MAX_TRAILING_ZERO_INTERVALS = 12

# How far a recorded day may sit from the same day's interval data before it is
# rewritten. Both sides come from the same half-hour readings, so a healthy day
# agrees to the last float digit; the floor only keeps accumulated rounding
# from ever counting, and the ratio keeps a Green Button day (whole kWh per
# hour) that is merely rounded from being confused with one that is missing.
RECONCILE_TOLERANCE_KWH = 0.05


class UsageInterval(Protocol):
    """Structural type matching ``dompower.IntervalUsageData``.

    Declared as read-only properties rather than plain attributes:
    ``IntervalUsageData`` is a frozen dataclass, so its attributes are
    read-only and would not satisfy a Protocol asking for settable ones.
    """

    @property
    def timestamp(self) -> datetime: ...

    @property
    def consumption(self) -> float: ...


@dataclass(frozen=True)
class CumulativeStatistic:
    """One hourly statistic: the hour's own value plus the running total."""

    start: datetime
    state: float
    sum: float


def shift_months(anchor: date, months: int) -> date:
    """Shift a date by whole months, clamping the day to the target month."""
    total = anchor.month - 1 + months
    year = anchor.year + total // 12
    month = total % 12 + 1
    return date(year, month, min(anchor.day, monthrange(year, month)[1]))


def period_end_is_trustworthy(
    period_start: date | None,
    reported_end: date | None,
    today: date | None = None,
) -> bool:
    """Whether a reported period end can be used as the next meter-read date.

    The forecast has no next-read date to offer. `dompower` 0.4 probed 46 leaf
    keys across actionCodes 1, 3, 4 and 5 for one and found none, and renamed
    the field that used to look like one -- ``current_period_end`` -- to
    ``usage_through_date``, because that is what it is: the day
    ``current_usage_kwh`` is measured *through*. It advances by a day every
    day and is never later than today.

    So what arrives here is a publication cursor wearing a period end's shape,
    and the structural tell is the same either way: **the end of a period that
    has not finished yet must be in the future.** Checking that is what the
    length bounds alone cannot do -- a cursor stays inside 20-45 days of the
    period start for most of the cycle, so the bounds wave it through from
    day 20 onward.

    The guard stays rather than being replaced by an unconditional "no", both
    because a caller with no clock still gets the bounds check and because a
    genuine end date reaching this function should be used rather than
    discarded on the strength of what one API does today.

    ``today`` is optional so the pure length check remains available to callers
    that have no clock; without it only the bounds are applied.
    """
    if period_start is None or reported_end is None:
        return False
    if today is not None and reported_end <= today:
        return False
    return (
        MIN_BILLING_PERIOD_DAYS
        <= (reported_end - period_start).days
        <= (MAX_BILLING_PERIOD_DAYS)
    )


def billing_period_days(
    period_start: date | None,
    reported_end: date | None,
    default: int = DEFAULT_BILLING_PERIOD_DAYS,
    today: date | None = None,
) -> int:
    """Return the number of days covered by a billing period.

    A billing period runs meter-read to meter-read, so its length is
    ``end - start``. A missing, implausible or not-yet-elapsed end falls back
    to ``default`` -- see `period_end_is_trustworthy()` for why the last of
    those matters and why the caller should pass ``today``. On the live path
    the fallback is what runs: the caller has ``usage_through_date``, which is
    never in the future, so ``default`` is the estimate every real cycle uses.
    """
    if not period_end_is_trustworthy(period_start, reported_end, today):
        return default
    return (reported_end - period_start).days  # type: ignore[operator]


@overload
def billing_period_end(
    period_start: date,
    reported_end: date | None,
    default: int = ...,
    today: date | None = ...,
) -> date: ...


@overload
def billing_period_end(
    period_start: None,
    reported_end: date | None,
    default: int = ...,
    today: date | None = ...,
) -> date | None: ...


def billing_period_end(
    period_start: date | None,
    reported_end: date | None,
    default: int = DEFAULT_BILLING_PERIOD_DAYS,
    today: date | None = None,
) -> date | None:
    """Return a period end that can be trusted for date arithmetic.

    Overloaded because the only way out with no end date is having no start
    date either: given a real ``period_start`` a real end always comes back,
    so a caller that has already established its start should not have to
    assert the result again. `BillForecast`'s own bounds are ``date | None``,
    so that establishing step is the caller's job rather than something the
    type hands them for free.

    An untrustworthy end is replaced by the start plus ``default`` days, so the
    period keeps a full cycle's length instead of stopping at today. Callers on
    the update path pass ``usage_through_date``, which never survives the
    trustworthiness check, so in practice this returns the estimate -- see
    `period_end_is_trustworthy()` for why the API has nothing better to give.

    Two things read this. The projection divides period-to-date usage by the
    days observed and multiplies by the period length; when the end tracks
    today those two terms are the same number and the projection silently
    degenerates to "however much you have used so far", losing a third of the
    forecast overnight the day the length first looks plausible.

    The other is the midpoint, which picks the season and the effective rate
    schedule. A period that really runs 09-20 to 10-19 has a winter midpoint;
    truncated at today it has a summer one, and summer prices generation above
    800 kWh at 4.62 c/kWh against winter's 2.70 c/kWh -- a ~$25 error on a
    2,000 kWh bill, for a date bug.
    """
    if period_start is None:
        return reported_end
    return period_start + timedelta(
        days=billing_period_days(period_start, reported_end, default, today)
    )


def billing_period_start(target: date, anchor: date | None) -> date:
    """Return the start date of the billing period containing ``target``.

    ``anchor`` is the start of the *current* billing period as reported by the
    bill forecast. Dominion reads meters mid-month, so tiered pricing and the
    monthly customer charge reset on that cycle rather than on the 1st of the
    calendar month.

    Only the current period start is known, so earlier periods are approximated
    by stepping the anchor whole months backwards (clamped to the length of each
    month). Real meter-read dates drift by a few days each cycle, so historical
    period boundaries may be off by a day or two — still far closer to the bill
    than a calendar month reset. Without an anchor we fall back to calendar
    months.
    """
    if anchor is None:
        return target.replace(day=1)

    # Start from the whole-month difference, then correct for clamping.
    months = (target.year - anchor.year) * 12 + (target.month - anchor.month)
    while shift_months(anchor, months) > target:
        months -= 1
    while shift_months(anchor, months + 1) <= target:
        months += 1
    return shift_months(anchor, months)


def filter_incomplete_days[IntervalT: UsageInterval](
    intervals: Sequence[IntervalT],
    min_nonzero_intervals: int = MIN_NONZERO_INTERVALS,
    max_trailing_zero_intervals: int = MAX_TRAILING_ZERO_INTERVALS,
) -> tuple[list[IntervalT], list[date]]:
    """Drop days with zero or suspiciously incomplete data.

    A normal day has 48 half-hour intervals (46 on DST spring-forward). Days with
    zero total consumption, or with only a handful of non-zero intervals, are
    most likely not published by the API yet; recording them would leave
    permanent zero-value statistics behind.

    So is a day whose readings stop and are followed by a long run of zeros.
    That is what a half-published day looks like, and counting non-zero
    intervals alone does not see it: 2026-11-01 arrived with exactly
    ``MIN_NONZERO_INTERVALS`` real readings and 44 zeros, passed, and was
    recorded as 2.9 kWh for a day that turned out to be 44.7.

    Returns the intervals to keep and the sorted list of days that were dropped.
    """
    totals: dict[date, float] = {}
    nonzero: dict[date, int] = {}
    last_reading: dict[date, datetime] = {}
    for interval in intervals:
        day = interval.timestamp.date()
        totals[day] = totals.get(day, 0.0) + interval.consumption
        nonzero.setdefault(day, 0)
        if interval.consumption > 0:
            nonzero[day] += 1
            if day not in last_reading or interval.timestamp > last_reading[day]:
                last_reading[day] = interval.timestamp

    # Zero intervals after the day's last real reading. Counted in a second
    # pass because the input is not guaranteed to be in order.
    trailing_zeros: dict[date, int] = {}
    for interval in intervals:
        day = interval.timestamp.date()
        if day in last_reading and interval.timestamp > last_reading[day]:
            trailing_zeros[day] = trailing_zeros.get(day, 0) + 1

    bad_days = {
        day
        for day, total in totals.items()
        if total == 0
        or nonzero[day] < min_nonzero_intervals
        or trailing_zeros.get(day, 0) > max_trailing_zero_intervals
    }
    if not bad_days:
        return list(intervals), []

    kept = [i for i in intervals if i.timestamp.date() not in bad_days]
    return kept, sorted(bad_days)


def day_looks_complete(intervals: Sequence[UsageInterval]) -> bool:
    """Return True when the intervals look like a fully published day.

    Used to decide whether a day's data can be cached until the next day rolls
    over, or whether it should be re-fetched because the API had not published
    all of it yet.
    """
    if len(intervals) < MIN_COMPLETE_DAY_INTERVALS:
        return False
    return max(i.timestamp.hour for i in intervals) >= MIN_COMPLETE_DAY_LAST_HOUR


def latest_published_day(
    intervals: Iterable[UsageInterval], not_after: date
) -> date | None:
    """Return the newest day present in ``intervals``, no later than ``not_after``.

    Meant to be handed intervals that have already been through
    `filter_incomplete_days()`, so "present" means "published". The API fills
    in yesterday some hours after midnight; until it does, the newest day worth
    reporting is the one before, and this is what finds it.
    """
    days = {i.timestamp.date() for i in intervals}
    return max((day for day in days if day <= not_after), default=None)


def with_period_cumulative[IntervalT: UsageInterval](
    intervals: Iterable[IntervalT],
    period_start_of: Callable[[date], date],
    initial_cumulative_kwh: float = 0.0,
) -> Iterator[tuple[IntervalT, float]]:
    """Yield each interval with the kWh used earlier in its billing period.

    A tiered tariff prices a kWh by how many came before it since the meter
    was last read, so this number is what makes a cost right or wrong.

    ``initial_cumulative_kwh`` is what the period containing the *first*
    interval had already used before that interval. It is the whole point of
    the parameter: the intervals handed in are rarely a billing period from its
    first day. A statistics update is usually a single day, and starting that
    day's count from zero prices all of it in the first tier however deep into
    the period it falls. That shipped: for months every day written by an
    incremental update carried the under-800 kWh rate -- 1.5 c/kWh too high on
    winter usage past the boundary, 0.3 c/kWh too low in summer -- while the
    days written by a multi-day backfill beside them were tiered correctly.

    Later periods in the same batch start from zero, as they should.
    """
    cumulative_kwh = initial_cumulative_kwh
    current_period: date | None = None

    for interval in sorted(intervals, key=lambda i: i.timestamp):
        period = period_start_of(interval.timestamp.date())
        if current_period is not None and period != current_period:
            cumulative_kwh = 0.0
        current_period = period

        yield interval, cumulative_kwh
        cumulative_kwh += interval.consumption


def aggregate_hourly[IntervalT: UsageInterval](
    intervals: Iterable[IntervalT],
    cost_fn: Callable[[IntervalT, float], float],
    period_start_of: Callable[[date], date],
    initial_cumulative_kwh: float = 0.0,
) -> tuple[dict[datetime, float], dict[datetime, float]]:
    """Aggregate 30-minute intervals into hourly consumption and cost buckets.

    ``cost_fn`` is called with each interval and the cumulative kWh consumed
    earlier in the same billing period (tiered schedules price on period-to-date
    usage). ``period_start_of`` maps a date onto the start of its billing period;
    the cumulative counter resets whenever that changes.
    ``initial_cumulative_kwh`` is what the first interval's period had used
    before it -- see `with_period_cumulative()` for why a caller that leaves
    it at zero is almost certainly mispricing.

    Buckets are keyed by the local hour start — run them through
    :func:`deduplicate_hourly_by_utc` before building statistics.

    Note: on a DST fall-back day the repeated local hour is one bucket. The
    export has a single column for it, so ``dompower`` emits one interval that
    may carry both hours; and a source that did emit both could not have them
    split here anyway, because two same-zone datetimes differing only in
    ``fold`` compare and hash equal (PEP 495). The day's total stays exact
    and the second 01:00 hour has no row of its own.
    """
    hourly_consumption: dict[datetime, float] = {}
    hourly_cost: dict[datetime, float] = {}

    for interval, cumulative_kwh in with_period_cumulative(
        intervals, period_start_of, initial_cumulative_kwh
    ):
        hour_start = interval.timestamp.replace(minute=0, second=0, microsecond=0)
        if hour_start not in hourly_consumption:
            hourly_consumption[hour_start] = 0.0
            hourly_cost[hour_start] = 0.0
        hourly_consumption[hour_start] += interval.consumption
        hourly_cost[hour_start] += cost_fn(interval, cumulative_kwh)

    return hourly_consumption, hourly_cost


def deduplicate_hourly_by_utc(hourly: dict[datetime, float]) -> dict[datetime, float]:
    """Merge hourly buckets that map onto the same UTC hour.

    On DST spring-forward days two local keys (e.g. 02:00 EST and 03:00 EDT) can
    convert to the same UTC instant. Statistics are keyed by UTC start, so those
    values have to be merged instead of overwriting each other.
    """
    utc_data: dict[datetime, float] = {}
    for local_dt, value in hourly.items():
        utc_dt = local_dt.astimezone(UTC)
        utc_data[utc_dt] = utc_data.get(utc_dt, 0.0) + value
    return utc_data


def build_cumulative_statistics(
    utc_values: dict[datetime, float],
    start_sum: float = 0.0,
) -> list[CumulativeStatistic]:
    """Build ascending hourly rows carrying a continuous cumulative sum.

    ``start_sum`` is the cumulative sum immediately before the first row, so a
    rewritten window continues the existing chain instead of restarting at zero.
    """
    running = start_sum
    rows: list[CumulativeStatistic] = []
    for utc_dt in sorted(utc_values):
        value = utc_values[utc_dt]
        running += value
        rows.append(CumulativeStatistic(start=utc_dt, state=value, sum=running))
    return rows


def daily_consumption(intervals: Iterable[UsageInterval]) -> dict[date, float]:
    """Total kWh per local day."""
    totals: dict[date, float] = {}
    for interval in intervals:
        day = interval.timestamp.date()
        totals[day] = totals.get(day, 0.0) + interval.consumption
    return totals


def find_mismatched_days(
    recorded: Mapping[date, float],
    measured: Mapping[date, float],
    *,
    tolerance_kwh: float = RECONCILE_TOLERANCE_KWH,
) -> list[date]:
    """Find days whose recorded total disagrees with the meter's own data.

    ``measured`` is the day totals of published interval data and ``recorded``
    is what the statistics hold for the same days. Returns, sorted, the days in
    ``measured`` whose recorded total is off by more than ``tolerance_kwh`` --
    a day missing from ``recorded`` altogether counts as recorded at zero.

    This exists because a day is written once and then never looked at again.
    The update path decides what to fetch from where the chain *ends*, so a day
    that was recorded short -- the API published part of it, padded the rest
    with zeros, and filled it in the next morning -- sits behind the end of the
    chain forever with every later day stacked on top. 2026-11-01 stayed at
    2.9 kWh for a month while the API had been reporting 44.7 since the 3rd.

    The cost audit cannot see this either. It compares each day's $/kWh with
    its neighbors, and a day missing its usage is missing its cost in exact
    proportion.

    Days only present in ``recorded`` are ignored: history older than the API
    still serves, or imported from a Green Button export, has nothing here to
    be measured against.
    """
    return sorted(
        day
        for day, kwh in measured.items()
        if abs(recorded.get(day, 0.0) - kwh) > tolerance_kwh
    )


# A day's cost divided by its own usage should sit close to every other day's.
# The tariffs this integration supports move by a few percent across a billing
# period, never by a multiple: sixty days of Schedule 1 on a real meter spanned
# 0.174 to 0.185 $/kWh, a factor of 1.06. A day counted twice, on the other
# hand, doubles that day's cost while leaving its kWh alone, so it lands at
# almost exactly twice the surrounding rate -- 2.01x in the one case seen in
# the wild. The threshold sits well below that and well above real movement.
COST_ANOMALY_TOLERANCE = 1.5

# Fewer days than this and the median is not a baseline worth accusing a day
# against; a fresh install is not evidence of anything.
MIN_COST_ANOMALY_DAYS = 7

# Dividing a cost by a nearly-empty day measures rounding, not the tariff.
MIN_COST_ANOMALY_KWH = 1.0


@dataclass(frozen=True)
class CostAnomaly:
    """A day whose recorded cost is out of character for its own usage."""

    day: date
    kwh: float
    cost: float
    rate: float
    baseline_rate: float

    @property
    def ratio(self) -> float:
        """How far the day sits from the baseline, as a multiple."""
        return self.rate / self.baseline_rate


def find_cost_anomalies(
    daily: Iterable[tuple[date, float, float]],
    *,
    tolerance: float = COST_ANOMALY_TOLERANCE,
    minimum_days: int = MIN_COST_ANOMALY_DAYS,
    minimum_kwh: float = MIN_COST_ANOMALY_KWH,
) -> list[CostAnomaly]:
    """Find days priced far away from the median day beside them.

    Takes `(day, kwh, cost)` as the Energy Dashboard would show them -- day
    totals, already differenced out of the cumulative sums -- and returns the
    days whose implied rate is off the median by more than `tolerance` in
    either direction.

    Both directions are checked on purpose. A duplicated cost lands high; a
    duplicated *consumption* day, or a cost window that was rewritten from a
    seed that was too low, lands low. Neither is a billing fact, and a user
    looking at either one has no way to tell that from the dashboard.
    """
    priced = [
        (day, kwh, cost, cost / kwh)
        for day, kwh, cost in daily
        if kwh >= minimum_kwh and cost > 0
    ]
    if len(priced) < minimum_days:
        return []

    baseline = median(rate for *_, rate in priced)
    if baseline <= 0:
        return []

    return [
        CostAnomaly(day=day, kwh=kwh, cost=cost, rate=rate, baseline_rate=baseline)
        for day, kwh, cost, rate in priced
        if rate > baseline * tolerance or rate * tolerance < baseline
    ]
