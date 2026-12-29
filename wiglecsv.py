"""The gate every .wiglecsv passes before wigle-sync does anything with it.

The question asked of a file, before any other step reads it: does it follow
the format closely enough that processing it won't break, and that what it
says (to WiGLE, the after-action report, the console) won't be wrong? Only the
content is judged, never the name: Kismet, Ragnar or anything else that writes
WiGLE's CSV is held to the same rules.

What a file is held to is in wiglecsv_rules.py: its layout, its header and
every row, each a table of rules. A file that breaks one is refused. One
exception: the last lines of a write cut short (power pulled mid-drive leaves
a half line or NUL padding) are only counted, and left out of the upload by
trim(). And one known quirk is put right instead of refused: Kismet's Wi-Fi rows
leave out two columns its header names (rules.OMITTED_COLUMNS). They're counted
too, and fill_omitted() writes the blanks back in.

Problems name line numbers and what's wrong, never a value: SSIDs and MACs
don't belong in the logs.

check() never raises for what's in a file: a file it can't read or make sense
of is refused, with the reason.
"""

from __future__ import annotations

import csv
from collections import Counter
from dataclasses import dataclass
from itertools import takewhile
from pathlib import Path

import wiglecsv_rules as rules
from wiglecsv_rules import Row
from wiglecsv_rules import Rule
from wiglecsv_rules import Subject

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
    # Rows without the columns Kismet leaves out, to put back (fill_omitted()).
    omitted: int = 0

    @property
    def accepted(self) -> bool:
        return not self.problems


class Broken(Exception):
    """What a stage of check() found wrong, by the rules it holds its subject to."""

    def __init__(self, problems: tuple[str, ...]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def _demand(subject: Subject, subject_rules: tuple[Rule[Subject], ...]) -> Subject:
    """`subject`, if it keeps every rule; Broken, naming each rule it breaks, if not."""
    problems = tuple(rule.problem for rule in subject_rules if not rule.holds(subject))
    if problems:
        raise Broken(problems)
    return subject


def _read(path: Path) -> list[str]:
    """The file's lines, ends kept; Broken when it can't be read."""
    try:
        # surrogateescape: an SSID that isn't UTF-8 is not a problem, only bytes.
        return path.read_text(encoding="utf-8", errors="surrogateescape").splitlines(keepends=True)
    except OSError as error:
        raise Broken((f"unreadable: {error.strerror or error}",)) from error


def _fields(line: str) -> list[str]:
    return next(csv.reader([line]), [])


def _header(lines: list[str]) -> list[str]:
    """The column names, once the layout and the header keep their rules."""
    _demand(lines, rules.LAYOUT_RULES)
    try:
        header = _fields(lines[1])
    except csv.Error as error:
        raise Broken(("line 2 isn't a readable CSV header",)) from error
    return _demand([name.strip() for name in header], rules.HEADER_RULES)


def _omits_columns(fields: list[str], header: list[str]) -> bool:
    """A row Kismet left OMITTED_COLUMNS out of: they come right before Type,
    the last column, and the row is short by exactly those."""
    omitted = rules.OMITTED_COLUMNS
    return tuple(header[-len(omitted) - 1 :]) == (*omitted, "Type") and len(fields) == len(header) - len(omitted)


def _filled(line: str) -> str:
    """The line with OMITTED_COLUMNS put back, blank, before its last field (Type)."""
    before, last = line.rsplit(",", 1)
    return ",".join((before, *("" for _ in rules.OMITTED_COLUMNS), last))


def _row(line: str, header: list[str]) -> tuple[Row, bool]:
    """The line as a row of the header's columns, once it keeps every rule, and
    whether Kismet left OMITTED_COLUMNS out of it."""
    try:
        fields = _fields(line)
        omits = _omits_columns(fields, header)
        if omits:
            fields = _fields(_filled(line))
        row = dict(zip(header, fields, strict=True))
    except csv.Error as error:
        raise Broken(("unreadable CSV",)) from error
    except ValueError as error:  # zip(strict=True): not as many fields as columns
        raise Broken(("the wrong number of fields",)) from error
    return _demand(row, rules.ROW_RULES), omits


def _cut_short(line: str, last: bool) -> bool:
    """A line a write cut short: NUL padding, blank, or the last line unfinished."""
    return "\0" in line or not line.strip() or (last and not line.endswith("\n"))


def _cut_off(bad_lines: list[int], lines: list[str]) -> int:
    """How many of the last lines are a write cut short: bad, back to back
    from the very end, and each NUL padded, blank or (the last) unfinished."""

    def cut_short(bad_line: int, from_the_end: int) -> bool:
        return bad_line == from_the_end and _cut_short(lines[bad_line - 1], last=bad_line == len(lines))

    pairs = zip(reversed(bad_lines), range(len(lines), 0, -1))
    return sum(1 for _ in takewhile(lambda pair: cut_short(*pair), pairs))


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


def check(path: Path) -> Verdict:
    """Whether the .wiglecsv at `path` can be processed and trusted. A problem
    in the file is a Broken from one of the stages, caught here."""
    try:
        lines = _read(path)
        header = _header(lines) if lines else []  # an empty file: nothing in it to get wrong
    except Broken as broken:
        return Verdict(problems=broken.problems)

    rows = lines[2:]
    bad: list[tuple[int, str]] = []
    first_seen: list[str] = []
    omitted = 0
    # One line at a time, not one reader over the file: a line number then
    # always names the line on disk, which is what a problem must point to.
    for line_number, line in enumerate(rows, start=3):
        try:
            row, omits = _row(line, header)
        except Broken as broken:
            bad.append((line_number, broken.problems[0]))
        else:
            first_seen.append(row["FirstSeen"])
            omitted += omits

    cut_off = _cut_off([line_number for line_number, _ in bad], lines)
    # The times are all in the padded shape (rules.TIME_SHAPE): the earliest is the smallest.
    earliest = min(first_seen, default=None)
    return Verdict(
        problems=_summary(bad[: len(bad) - cut_off]),
        rows=len(rows) - cut_off,
        captured_at=None if earliest is None else rules.utc(earliest),
        cut_off=cut_off,
        omitted=omitted,
    )


def trim(path: Path, lines: int) -> None:
    """Leave the last `lines` lines (a write cut short, check()'s cut_off) out of the file."""
    if lines <= 0:
        return
    kept = path.read_text(encoding="utf-8", errors="surrogateescape").splitlines(keepends=True)[:-lines]
    path.write_text("".join(kept), encoding="utf-8", errors="surrogateescape")


def fill_omitted(path: Path) -> None:
    """Put the columns Kismet left out (check()'s omitted) back in, blank, so
    every row lines up with the header for whatever reads the file next."""
    lines = path.read_text(encoding="utf-8", errors="surrogateescape").splitlines(keepends=True)
    header = _header(lines)
    filled = [_filled(line) if _omits_columns(_fields(line), header) else line for line in lines[2:]]
    path.write_text("".join(lines[:2] + filled), encoding="utf-8", errors="surrogateescape")
