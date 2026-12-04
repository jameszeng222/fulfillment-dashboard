"""Cumulative delivery rates measured from the Beijing dispatch date."""
from .carrier_delivery import DELIVERED_BJ, DELIVERED_UTC, DOMESTIC_WAREHOUSES


DELIVERY_WINDOWS = tuple(range(2, 8))
ATTAINMENT_CURVE_WINDOWS = tuple(range(2, 11))
ATTAINMENT_VERSION = 3


def delivery_date(alias="o"):
    eastern = f"""timezone('America/New_York', coalesce(
        timezone('UTC', {alias}.{DELIVERED_UTC}),
        timezone('Asia/Shanghai', {alias}.{DELIVERED_BJ})
    ))"""
    return f"""CAST(CASE WHEN upper(trim({alias}.仓库)) IN {DOMESTIC_WAREHOUSES}
                         THEN {eastern} ELSE {alias}.{DELIVERED_BJ} END AS DATE)"""


def dispatch_days(alias="o", *, workdays=False):
    start = f"CAST({alias}.签出时间 AS DATE)"
    end = delivery_date(alias)
    if workdays:
        weeks = f"date_diff('week', date_trunc('week', {start}), date_trunc('week', {end}))"
        days = f"({weeks} * 5 + least(isodow({end}),5) - least(isodow({start}),5))"
    else:
        days = f"date_diff('day', {start}, {end})"
    return f"CASE WHEN {end} >= {start} THEN {days} END"


def delivery_window_counts(days, *, prefix="d", windows=DELIVERY_WINDOWS):
    return ", ".join(
        f"count(*) FILTER (WHERE {days} BETWEEN 0 AND {day}) AS {prefix}{day}" for day in windows
    )


def delivery_rates(counts, orders, *, windows=DELIVERY_WINDOWS):
    return {str(day): round(100 * counts[day] / orders, 1) if orders else None for day in windows}
