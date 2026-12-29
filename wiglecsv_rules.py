"""The rules every .wiglecsv is held to before wigle-sync processes it.

wiglecsv.check() applies them in three stages, each a table at the bottom of
this file:

- LAYOUT_RULES: the file's first two lines (WiGLE's pre-header, a header).
- HEADER_RULES: the header's column names.
- ROW_RULES: every row after it.

A file that breaks any of them is refused (wiglecsv.py). To hold files to
something new, add a Rule to the right table: the problem's words, as a log
line will show them ("3 rows with <problem>"), and a test that's True when
the file, header or row keeps the rule. A rule never quotes a value in its
problem: SSIDs and MACs don't belong in the logs.

The format: https://api.wigle.net/csvFormat.html. FirstSeen is UTC in every
writer seen so far (Kismet and Ragnar both).
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from datetime import timezone
from functools import partial
from typing import Generic
from typing import TypeVar

PRE_HEADER = "WigleWifi-1."
REQUIRED_COLUMNS = (
    "MAC",
    "SSID",
    "AuthMode",
    "FirstSeen",
    "Channel",
    "RSSI",
    "CurrentLatitude",
    "CurrentLongitude",
    "AltitudeMeters",
    "AccuracyMeters",
    "Type",
)
# Kismet 2026-10-R1 names these in its header and leaves them out of its Wi-Fi
# rows altogether (its Bluetooth rows have them, blank), so Type, the last
# column, lands under RCOIs. Nothing is lost: wiglecsv.py puts them back, blank.
OMITTED_COLUMNS = ("RCOIs", "MfgrId")
# WiGLE's row types. Cell rows carry a network id, not a MAC, in the MAC column.
TYPES = frozenset({"WIFI", "BT", "BLE", "GSM", "CDMA", "WCDMA", "LTE", "NR"})
MAC_TYPES = frozenset({"WIFI", "BT", "BLE"})
MAC = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
# strptime also takes "2026-1-5 1:2:3"; held to the padded shape, the times
# sort as text, so the earliest is the smallest (wiglecsv.check).
TIME_SHAPE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
# Before this, a FirstSeen is a clock that never got set (1970, or a Pi's
# last-shutdown time), not a drive.
EARLIEST = datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp()
# A Pi's clock a little ahead is fine; a day ahead is a wrong clock.
FUTURE_SLACK_S = 24 * 3600
# The time now, for the FirstSeen rule (the tests pin it).
clock = time.time

Row = dict[str, str]
Subject = TypeVar("Subject")


@dataclass(frozen=True)
class Rule(Generic[Subject]):
    """One thing a file, its header or a row must be, and how one that isn't is described."""

    problem: str
    holds: Callable[[Subject], bool]


# The checks the rules are made of.


def utc(first_seen: str) -> float:
    """A FirstSeen as epoch seconds."""
    return datetime.strptime(first_seen, TIME_FORMAT).replace(tzinfo=timezone.utc).timestamp()


def _number(value: str, kind: Callable[[str], float] = float) -> float:
    """The value as a number; NaN when it isn't one, so every bound fails it."""
    try:
        return kind(value)
    except ValueError:
        return math.nan


def _within(value: str, low: float = -math.inf, high: float = math.inf) -> bool:
    """A finite number from low to high."""
    number = _number(value)
    return math.isfinite(number) and low <= number <= high


def _whole(value: str) -> bool:
    return not math.isnan(_number(value, int))


def _blank_or(test: Callable[[str], bool]) -> Callable[[str], bool]:
    return lambda value: not value or test(value)


def _believable_time(value: str) -> bool:
    """A UTC time in the padded shape, from EARLIEST to a day from now."""
    try:
        seen = utc(value)
    except ValueError:
        return False
    return bool(TIME_SHAPE.match(value)) and EARLIEST <= seen <= clock() + FUTURE_SLACK_S


def _mac_where_needed(row: Row) -> bool:
    """Wi-Fi and Bluetooth rows carry a MAC; cell rows carry a network id."""
    return row["Type"] not in MAC_TYPES or bool(MAC.match(row["MAC"]))


def _has_column(name: str, header: list[str]) -> bool:
    return name in header


def _column(name: str, test: Callable[[str], bool]) -> Callable[[Row], bool]:
    """A row rule that tests one column's value."""
    return lambda row: test(row[name])


# The rules. A file must keep every one; a refusal names each one it breaks
# (a row: the first, in this order).

LAYOUT_RULES: tuple[Rule[list[str]], ...] = (
    Rule(f"line 1 isn't WiGLE's pre-header ({PRE_HEADER}x)", lambda lines: lines[0].startswith(PRE_HEADER)),
    Rule("no header line", lambda lines: len(lines) > 1),
)

HEADER_RULES: tuple[Rule[list[str]], ...] = (
    *(Rule(f"the header has no {name} column", partial(_has_column, name)) for name in REQUIRED_COLUMNS),
    Rule("the header names a column twice", lambda header: len(set(header)) == len(header)),
)

ROW_RULES: tuple[Rule[Row], ...] = (
    Rule("an unknown Type", _column("Type", TYPES.__contains__)),
    Rule("a malformed MAC", _mac_where_needed),
    Rule("a FirstSeen that isn't a believable UTC time", _column("FirstSeen", _believable_time)),
    Rule("a Channel that isn't a whole number", _column("Channel", _whole)),
    Rule("an RSSI that isn't a whole number", _column("RSSI", _whole)),
    Rule("a CurrentLatitude off the globe", _column("CurrentLatitude", partial(_within, low=-90, high=90))),
    Rule("a CurrentLongitude off the globe", _column("CurrentLongitude", partial(_within, low=-180, high=180))),
    Rule("an AltitudeMeters that isn't a number", _column("AltitudeMeters", _blank_or(_within))),
    Rule("an AccuracyMeters that isn't a number", _column("AccuracyMeters", _blank_or(_within))),
)
