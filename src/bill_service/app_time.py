"""Backward-compatible shim — implementation lives in ``ll_common``.

Canonical source: ``system-manegment/ll_common`` (synced by
``scripts/sync_ll_common.sh``). This module forwards attribute access to
the vendored implementation so existing imports keep working.
"""
from .ll_common import app_time as _impl

__all__ = [
    "LKT",
    "MONGO_TIME_ZONE",
    "UTC",
    "add_months",
    "day_bounds",
    "day_end",
    "day_query",
    "day_query_end",
    "day_start",
    "lkt",
    "lkt_date_str",
    "lkt_day_of_week",
    "lkt_month_key",
    "lkt_month_label",
    "lkt_month_number",
    "lkt_year",
    "month_bounds",
    "month_start",
    "month_start_shift",
    "naive_stamp",
    "parse_day",
    "parse_wall_clock",
    "stamp",
    "this_month",
    "this_month_number",
    "this_year",
    "today",
    "today_str",
    "utc_iso_z",
    "wall_clock",
    "week_start",
    "year_bounds",
]

LKT = _impl.LKT
MONGO_TIME_ZONE = _impl.MONGO_TIME_ZONE
UTC = _impl.UTC
add_months = _impl.add_months
day_bounds = _impl.day_bounds
day_end = _impl.day_end
day_query = _impl.day_query
day_query_end = _impl.day_query_end
day_start = _impl.day_start
lkt = _impl.lkt
lkt_date_str = _impl.lkt_date_str
lkt_day_of_week = _impl.lkt_day_of_week
lkt_month_key = _impl.lkt_month_key
lkt_month_label = _impl.lkt_month_label
lkt_month_number = _impl.lkt_month_number
lkt_year = _impl.lkt_year
month_bounds = _impl.month_bounds
month_start = _impl.month_start
month_start_shift = _impl.month_start_shift
naive_stamp = _impl.naive_stamp
parse_day = _impl.parse_day
parse_wall_clock = _impl.parse_wall_clock
stamp = _impl.stamp
this_month = _impl.this_month
this_month_number = _impl.this_month_number
this_year = _impl.this_year
today = _impl.today
today_str = _impl.today_str
utc_iso_z = _impl.utc_iso_z
wall_clock = _impl.wall_clock
week_start = _impl.week_start
year_bounds = _impl.year_bounds

def __getattr__(name: str):
    return getattr(_impl, name)
