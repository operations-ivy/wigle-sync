"""The gate every .wiglecsv passes before wigle-sync does anything with it.

The question asked of a file, before any other step reads it: does it follow
the format closely enough that processing it won't break, and that what it
says (to WiGLE, the after-action report, the console) won't be wrong? Only the
content is judged, never the name: Kismet, Ragnar or anything else that writes
WiGLE's CSV is held to the same rules.

The format (https://api.wigle.net/csvFormat.html): a pre-header line starting
"WigleWifi-1.", a header naming the columns, then one row per sighting.
FirstSeen is UTC in every writer seen so far (Kismet and Ragnar both).

A file is refused for a missing pre-header or column, or for any row that is
the wrong width, has an unknown Type, a malformed MAC, a FirstSeen that isn't
a believable time, a position off the globe, or a field that should be a
number and isn't. One exception: the last lines of a write cut short (power
pulled mid-drive leaves a half line or NUL padding) are only counted, and
left out of the upload by trim().

Problems name line numbers and what's wrong, never a value: SSIDs and MACs
don't belong in the logs.

check() never raises for what's in a file: a file it can't read or make sense
of is refused, with the reason.
"""

from __future__ import annotations

import csv
import math
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from datetime import timezone
from functools import partial
from pathlib import Path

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
# WiGLE's row types. Cell rows carry a network id, not a MAC, in the MAC column.
TYPES = frozenset({"WIFI", "BT", "BLE", "GSM", "CDMA", "WCDMA", "LTE", "NR"})
MAC_TYPES = frozenset({"WIFI", "BT", "BLE"})
MAC = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
# strptime also takes "2026-1-5 1:2:3"; held to the padded shape, the times
# sort as text, so the earliest is the smallest.
TIME_SHAPE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
# Before this, a FirstSeen is a clock that never got set (1970, or a Pi's
# last-shutdown time), not a drive.
EARLIEST = datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp()
# A Pi's clock a little ahead is fine; a day ahead is a wrong clock.
FUTURE_SLACK_S = 24 * 3600
# How many kinds of problem a refusal names; the rest are counted.
MAX_PROBLEMS = 5


@dataclass(frozen=True)
class Verdict:
    """What check() found. Accepted when there are no problems."""

    problems: tuple[str, ...] = ()
    rows: int = 0
    # The earliest FirstSeen, as epoch seconds: when the capture started.
    captured_at: float | None = None
    # Lines at the end from a write cut short, to leave out (trim()).
    cut_off: int = 0

    @property
    def accepted(self) -> bool:
        return not self.problems


Row = dict[str, str]


@dataclass(frozen=True)
class Rule:
    """One thing every row must be, and how a row that isn't is described."""

    problem: str
    holds: Callable[[Row], bool]


def _number(value: str, kind: Callable[[str], float] = float) -> float:
    """The value as a number; NaN when it isn't one, so every bound fails it."""
    try:
        return kind(value)
    except ValueError:
        return math.nan


def _within(value: str, low: float = -math.inf, high: float = math.inf) -> bool:
    """A finite number from low to high (NaN and infinity fail every bound)."""
    number = _number(value)
    return math.isfinite(number) and low <= number <= high


def _whole(value: str) -> bool:
    return not math.isnan(_number(value, int))


def _blank_or(test: Callable[[str], bool]) -> Callable[[str], bool]:
    return lambda value: not value or test(value)


def _believable_time(value: str, latest: float) -> bool:
    """A UTC FirstSeen in the padded shape, from EARLIEST to `latest`."""
    try:
        seen = datetime.strptime(value, TIME_FORMAT).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return False
    return bool(TIME_SHAPE.match(value)) and EARLIEST <= seen <= latest


def _mac_where_needed(row: Row) -> bool:
    """Wi-Fi and Bluetooth rows carry a MAC; cell rows carry a network id."""
    return row["Type"] not in MAC_TYPES or bool(MAC.match(row["MAC"]))


def _column(name: str, test: Callable[[str], bool]) -> Callable[[Row], bool]:
    return lambda row: test(row[name])


def rules(now: float) -> tuple[Rule, ...]:
    """What every row must be, in the order a broken one is reported."""
    return (
        Rule("an unknown Type", _column("Type", TYPES.__contains__)),
        Rule("a malformed MAC", _mac_where_needed),
        Rule(
            "a FirstSeen that isn't a believable UTC time",
            _column("FirstSeen", partial(_believable_time, latest=now + FUTURE_SLACK_S)),
        ),
        Rule("a Channel that isn't a whole number", _column("Channel", _whole)),
        Rule("an RSSI that isn't a whole number", _column("RSSI", _whole)),
        Rule("a CurrentLatitude off the globe", _column("CurrentLatitude", partial(_within, low=-90, high=90))),
        Rule("a CurrentLongitude off the globe", _column("CurrentLongitude", partial(_within, low=-180, high=180))),
        Rule("an AltitudeMeters that isn't a number", _column("AltitudeMeters", _blank_or(_within))),
        Rule("an AccuracyMeters that isn't a number", _column("AccuracyMeters", _blank_or(_within))),
    )


def row_problem(row: Row, row_rules: tuple[Rule, ...]) -> str | None:
    """The first rule `row` breaks, as its problem; None when it breaks none."""
    return next((rule.problem for rule in row_rules if not rule.holds(row)), None)


def _cut_short(line: str, last: bool) -> bool:
    """A line a write cut short: NUL padding, blank, or the last line unfinished."""
    return "\0" in line or not line.strip() or (last and not line.endswith("\n"))


def _summary(bad: list[tuple[int, str]]) -> tuple[str, ...]:
    """The problems, by kind: how many rows, and the first line with each."""
    first: dict[str, int] = {}
    for line_number, reason in bad:
        first.setdefault(reason, line_number)
    counts = Counter(reason for _, reason in bad)
    named = [
        f"{count} row{'s' if count > 1 else ''} with {reason} (first at line {first[reason]})"
        for reason, count in counts.most_common(MAX_PROBLEMS)
    ]
    if len(counts) > MAX_PROBLEMS:
        named.append(f"and {len(counts) - MAX_PROBLEMS} more kinds of problem")
    return tuple(named)


def check(path: Path, now: float | None = None) -> Verdict:
    """Whether the .wiglecsv at `path` can be processed and trusted. An empty
    file is accepted with no rows: there's nothing in it to get wrong."""
    now = time.time() if now is None else now
    try:
        # surrogateescape: an SSID that isn't UTF-8 is not a problem, only bytes.
        lines = path.read_text(encoding="utf-8", errors="surrogateescape").splitlines(keepends=True)
    except OSError as error:
        return Verdict(problems=(f"unreadable: {error.strerror or error}",))
    if not lines:
        return Verdict()
    if not lines[0].startswith(PRE_HEADER):
        return Verdict(problems=(f"line 1 isn't WiGLE's pre-header ({PRE_HEADER}x)",))
    if len(lines) < 2:
        return Verdict(problems=("no header line",))
    try:
        header = next(csv.reader([lines[1]]), [])
    except csv.Error:
        return Verdict(problems=("line 2 isn't a readable CSV header",))
    header = [name.strip() for name in header]
    missing = [name for name in REQUIRED_COLUMNS if name not in header]
    if missing:
        return Verdict(problems=(f"the header has no {', '.join(missing)} column{'s' if len(missing) > 1 else ''}",))
    if len(set(header)) != len(header):
        return Verdict(problems=("the header names a column twice",))

    row_rules = rules(now)
    rows = lines[2:]
    bad: list[tuple[int, str]] = []
    first_seen: list[str] = []
    # One line at a time, not one reader over the file: a line number then
    # always names the line on disk, which is what a problem must point to.
    for line_number, line in enumerate(rows, start=3):
        try:
            row = dict(zip(header, next(csv.reader([line]), []), strict=True))
        except csv.Error:
            bad.append((line_number, "unreadable CSV"))
            continue
        except ValueError:  # zip(strict=True): not as many fields as columns
            bad.append((line_number, "the wrong number of fields"))
            continue
        problem = row_problem(row, row_rules)
        if problem:
            bad.append((line_number, problem))
        else:
            first_seen.append(row["FirstSeen"])

    # A write cut short spoils only the very end: peel those lines off.
    cut_off = 0
    while bad and bad[-1][0] == len(lines) - cut_off:
        is_final_line = cut_off == 0
        if not _cut_short(lines[-1 - cut_off], last=is_final_line):
            break
        bad.pop()
        cut_off += 1
    # The times are all in the padded shape (TIME_SHAPE): the earliest is the smallest.
    earliest = min(first_seen, default=None)
    captured_at = (
        None if earliest is None else datetime.strptime(earliest, TIME_FORMAT).replace(tzinfo=timezone.utc).timestamp()
    )
    return Verdict(problems=_summary(bad), rows=len(rows) - cut_off, captured_at=captured_at, cut_off=cut_off)


def trim(path: Path, lines: int) -> None:
    """Leave the last `lines` lines (a write cut short, check()'s cut_off) out of the file."""
    if lines <= 0:
        return
    kept = path.read_text(encoding="utf-8", errors="surrogateescape").splitlines(keepends=True)[:-lines]
    path.write_text("".join(kept), encoding="utf-8", errors="surrogateescape")
