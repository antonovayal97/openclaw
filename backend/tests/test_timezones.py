"""Timezone catalog used by the settings pickers."""

from datetime import datetime, timedelta, timezone

from app.utils.timeparse import is_valid_timezone
from app.utils.timezones import (
    POPULAR_TIMEZONES,
    TIMEZONE_GROUPS,
    format_utc_offset,
    timezone_catalog,
)


def test_catalog_has_many_valid_unique_zones():
    catalog = timezone_catalog()
    assert len(catalog) >= 100

    values = [entry["value"] for entry in catalog]
    assert len(values) == len(set(values))
    assert all(is_valid_timezone(name) for name in values)
    assert all(entry["label"] for entry in catalog)
    assert all(entry["group"] and entry["group_label"] for entry in catalog)
    assert all(entry["offset"].startswith("UTC") for entry in catalog)


def test_catalog_covers_popular_zones():
    values = {entry["value"] for entry in timezone_catalog()}
    assert set(POPULAR_TIMEZONES) <= values
    assert all(zones for _, _, zones in TIMEZONE_GROUPS)


def test_catalog_offsets_are_dst_aware():
    winter = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
    summer = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)
    winter_entries = {e["value"]: e for e in timezone_catalog(winter)}
    summer_entries = {e["value"]: e for e in timezone_catalog(summer)}

    assert winter_entries["Europe/Moscow"]["offset"] == "UTC+03:00"
    assert winter_entries["America/New_York"]["offset"] == "UTC-05:00"
    assert summer_entries["America/New_York"]["offset"] == "UTC-04:00"
    assert winter_entries["Asia/Kolkata"]["offset"] == "UTC+05:30"


def test_format_utc_offset():
    assert format_utc_offset(None) == "UTC+00:00"
    assert format_utc_offset(timedelta(hours=3)) == "UTC+03:00"
    assert format_utc_offset(timedelta(hours=-3, minutes=-30)) == "UTC-03:30"
