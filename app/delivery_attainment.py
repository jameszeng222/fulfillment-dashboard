"""Calendar and weekday delivery rates on the dispatch warehouse clock."""
from .carrier_delivery import DELIVERED_BJ, DELIVERED_UTC, DELIVERY_CLOCK
from .channel_timing import warehouse_clock, warehouse_schedule, workday_minutes


DELIVERY_WINDOWS = tuple(range(2, 8))
ATTAINMENT_CURVE_WINDOWS = tuple(range(2, 11))
ATTAINMENT_VERSION = 4


def delivery_date(alias="o"):
    # Direct mail keeps the original Beijing start date and Eastern delivery date.
    schedule = warehouse_schedule(f"{alias}.仓库")
    local = warehouse_clock(f"{alias}.{DELIVERED_BJ}", schedule)
    eastern = f"""timezone('America/New_York', coalesce(
        timezone('UTC', {alias}.{DELIVERED_UTC}),
        timezone('Asia/Shanghai', {alias}.{DELIVERED_BJ})
    ))"""
    return f"""CAST(CASE WHEN ({schedule})='cn' THEN {eastern} ELSE {local} END AS DATE)"""


def delivery_days(start, alias="o", *, workdays=False):
    local = warehouse_clock(start, warehouse_schedule(f"{alias}.仓库"))
    start = f"CAST({local} AS DATE)"
    return _date_span(start, delivery_date(alias), workdays)


def _date_span(start, end, workdays):
    if workdays:
        weeks = f"date_diff('week', date_trunc('week', {start}), date_trunc('week', {end}))"
        days = f"({weeks} * 5 + least(isodow({end}),5) - least(isodow({start}),5))"
    else:
        days = f"date_diff('day', {start}, {end})"
    return f"CASE WHEN {end} >= {start} THEN {days} END"


def channel_clocks(start):
    """Reuse local clocks for the two date windows and precise weekday durations."""
    schedule = warehouse_schedule("o.仓库")
    return f"""{warehouse_clock(start, schedule)} AS delivery_start,
               {warehouse_clock(f"o.{DELIVERY_CLOCK}", schedule)} AS delivery_end,
               {delivery_date()} AS delivery_day"""


def channel_spans():
    start = "CAST(delivery_start AS DATE)"
    # Test eligibility before removing weekends. A weekend-only trip is a valid zero.
    return f"""scoped AS (
        SELECT *, {_date_span(start, "delivery_day", False)} AS calendar_days,
               {_date_span(start, "delivery_day", True)} AS weekday_days,
               CASE WHEN duration_min>0 THEN {workday_minutes("delivery_start", "delivery_end")}
               END AS delivery_weekday_min
        FROM delivery_clocks
    )"""


WORKDAY_STATS = """
    round(avg(delivery_weekday_min)/1440.0,2) AS workdayAvgDays,
    round(quantile_cont(delivery_weekday_min,0.90)/1440.0,2) AS workdayP90Days"""


def dispatch_days(alias="o", *, workdays=False):
    return delivery_days(f"{alias}.签出时间", alias, workdays=workdays)


def delivery_window_counts(days, *, prefix="d", windows=DELIVERY_WINDOWS):
    return ", ".join(
        f"count(*) FILTER (WHERE {days} BETWEEN 0 AND {day}) AS {prefix}{day}" for day in windows
    )


def delivery_rates(counts, orders, *, windows=DELIVERY_WINDOWS):
    return {str(day): round(100 * counts[day] / orders, 1) if orders else None for day in windows}
