"""Reading CSV files and copying them into a table.

:func:`detect` guesses how a file is written, :func:`scan` reads its columns,
a few samples and the types that would fit, and :func:`run` sends the rows with
``COPY ... FROM STDIN``. Postgres converts every value to its column's type, so
a guess that's wrong is an error with a row and a column, never a changed value.
The whole import is one transaction: all of the rows or none.

Reading is blocking work. Callers run ``detect`` and ``scan`` in a thread;
``run`` does that itself, a batch at a time.
"""

from __future__ import annotations

import asyncio
import codecs
import csv
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from itertools import islice
from pathlib import Path

import psycopg
from psycopg import sql

from . import structure
from .browse import BrowseError

DELIMITERS = {",": "Comma", ";": "Semicolon", "\t": "Tab", "|": "Vertical bar"}
ENCODINGS = {"utf-8-sig": "UTF-8", "cp1252": "Windows-1252", "utf-16": "UTF-16"}
NULLS = {
    "unquoted": "Empty values, unless in quotes",
    "empty": "All empty values",
    "none": "Nothing",
}
MAX_COLUMNS = 1600  # Postgres's own limit
MAX_FIELD_CHARS = 64 * 1024 * 1024
SCAN_ROWS = 50_000
SAMPLES = 3
BATCH = 1000

csv.field_size_limit(MAX_FIELD_CHARS)


class CsvError(BrowseError):
    """The file can't be read as it is."""


@dataclass(frozen=True)
class Format:
    delimiter: str = ","
    encoding: str = "utf-8-sig"
    header: bool = True
    nulls: str = "unquoted"


@dataclass(frozen=True)
class CsvColumn:
    name: str  # as in the file, or "Column 1"
    type: str
    samples: tuple[str | None, ...]


@dataclass(frozen=True)
class Scan:
    columns: tuple[CsvColumn, ...]
    rows: int
    complete: bool  # False when the file has more rows than were scanned


# --- Reading ----------------------------------------------------------------------


def _records(path: Path, fmt: Format) -> Iterator[tuple[int, list[str | None]]]:
    """Every non-blank record with its line number. Empty values without quotes
    are None."""
    try:
        with open(path, encoding=fmt.encoding, newline="") as source:
            reader = csv.reader(
                source, delimiter=fmt.delimiter, quoting=csv.QUOTE_NOTNULL, strict=True
            )
            for record in reader:
                if record:
                    yield reader.line_num, record
    except UnicodeError:
        raise CsvError(
            f"The file isn't {ENCODINGS[fmt.encoding]} text. Try another encoding."
        ) from None
    except csv.Error as exc:
        raise CsvError(
            f"The file can't be read as CSV near line {reader.line_num}: {exc}."
        ) from None


def read_rows(path: Path, fmt: Format, width: int) -> Iterator[list[str | None]]:
    """The data rows, with NULLs as the format says."""
    records = _records(path, fmt)
    if fmt.header:
        next(records, None)
    for line, record in records:
        if len(record) != width:
            raise CsvError(
                f"Line {line} has {len(record)} {'value' if len(record) == 1 else 'values'}, "
                f"but the first line has {width}."
            )
        if fmt.nulls == "none":
            yield [v or "" for v in record]
        elif fmt.nulls == "empty":
            yield [v or None for v in record]
        else:
            yield record


def detect(path: Path) -> Format:
    encoding = _detect_encoding(path)
    with open(path, encoding=encoding, newline="", errors="replace") as source:
        lines = source.read(64 * 1024).splitlines(keepends=True)[:50]
    delimiter = max(DELIMITERS, key=lambda d: _fit(lines, d))
    fmt = Format(delimiter=delimiter, encoding=encoding)
    first = next((record for _, record in _records(path, fmt)), None)
    if first is None:
        raise CsvError("The file is empty.")
    # Names are never blank or numbers; data often is.
    header = all(v and not NUMERIC.fullmatch(v.strip()) for v in first)
    return Format(delimiter=delimiter, encoding=encoding, header=header)


def _detect_encoding(path: Path) -> str:
    with open(path, "rb") as source:
        start = source.read(4)
        if start.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            return "utf-16"
        source.seek(0)
        decoder = codecs.getincrementaldecoder("utf-8")()
        try:
            while chunk := source.read(1024 * 1024):
                decoder.decode(chunk)
            decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            return "cp1252"
    return "utf-8-sig"


def _fit(lines: list[str], delimiter: str) -> tuple[float, int]:
    """How well a delimiter splits these lines into rows of one width."""
    widths = []
    try:
        for record in csv.reader(lines, delimiter=delimiter):
            if record:
                widths.append(len(record))
    except csv.Error:
        pass
    if not widths:
        return 0, 0
    width = max(set(widths), key=widths.count)
    return (widths.count(width) / len(widths) if width > 1 else 0), width


# --- Columns ------------------------------------------------------------------------

NUMERIC = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", re.A)
INTEGER = re.compile(r"-?(?:0|[1-9]\d{0,18})", re.A)
LEADING_ZERO = re.compile(r"[+-]?0\d", re.A)
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
MOMENT = re.compile(
    r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d(?::\d\d(?:\.\d{1,6})?)?( ?(?:Z|[+-]\d\d(?::?\d\d)?))?",
    re.A,
)
DAY = re.compile(r"\d{4}-\d\d-\d\d", re.A)


def _whole(value: str, bits: int) -> bool:
    return bool(INTEGER.fullmatch(value)) and -(2 ** (bits - 1)) <= int(value) < 2 ** (bits - 1)


def _day(value: str) -> bool:
    if not DAY.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _moment(value: str, *, zone: bool) -> bool:
    match = MOMENT.fullmatch(value)
    if not match or bool(match[1]) != zone:
        return False
    try:
        datetime.fromisoformat(value[:16])
    except ValueError:
        return False
    return True


# In order: the first type that fits every value wins.
FITS = {
    "boolean": lambda v: v.lower() in ("true", "false"),
    "integer": lambda v: _whole(v, 32),
    "bigint": lambda v: _whole(v, 64),
    # "007" is a code, not the number 7.
    "numeric": lambda v: bool(NUMERIC.fullmatch(v)) and not LEADING_ZERO.match(v),
    "date": _day,
    "timestamp": lambda v: _day(v) or _moment(v, zone=False),
    "timestamptz": lambda v: _moment(v, zone=True),
    "uuid": lambda v: bool(UUID.fullmatch(v)),
}


def scan(path: Path, fmt: Format, limit: int = SCAN_ROWS) -> Scan:
    """The file's columns, judged on its first ``limit`` rows."""
    first = next((record for _, record in _records(path, fmt)), None)
    if first is None:
        raise CsvError("The file is empty.")
    width = len(first)
    if width > MAX_COLUMNS:
        raise CsvError(f"The file has {width:,} columns. A table can have {MAX_COLUMNS:,}.")
    possible = [list(FITS) for _ in first]
    filled = [False] * width
    samples: list[tuple] = []
    count = 0
    rows = read_rows(path, fmt, width)
    for row in islice(rows, limit):
        count += 1
        if len(samples) < SAMPLES:
            samples.append(tuple(None if v is None else v[:80] for v in row))
        for index, value in enumerate(row):
            if value is not None:
                filled[index] = True
                if possible[index]:
                    possible[index] = [t for t in possible[index] if FITS[t](value)]
    columns = tuple(
        CsvColumn(
            name=(first[i] or "").strip() if fmt.header else f"Column {i + 1}",
            type=possible[i][0] if filled[i] and possible[i] else "text",
            samples=tuple(row[i] for row in samples),
        )
        for i in range(width)
    )
    return Scan(columns, count, complete=next(rows, None) is None)


def simple_name(text: str, fallback: str) -> str:
    """A name that needs no quotes: "Order date" becomes order_date."""
    text = unicodedata.normalize("NFC", text).lower()
    name = re.sub(r"\W+", "_", text).strip("_")
    if name[:1].isdigit():
        name = f"_{name}"
    while len(name.encode()) > structure.MAX_NAME_BYTES:
        name = name[:-1]
    return name or fallback


def simple_names(columns: tuple[CsvColumn, ...]) -> list[str]:
    """One different name for each column."""
    names: list[str] = []
    for index, column in enumerate(columns, 1):
        base = name = simple_name(column.name, f"column_{index}")
        number = 2
        while name in names:
            name = f"{base[:50]}_{number}"
            number += 1
        names.append(name)
    return names


# --- Importing ------------------------------------------------------------------------


@dataclass(frozen=True)
class Plan:
    """What an import runs: ``create`` (may be empty), then the COPY."""

    schema: str
    table: str
    # Position in the file and column name in the table.
    columns: tuple[tuple[int, str], ...]
    create: list[str] = field(default_factory=list)

    @property
    def copy(self) -> sql.Composed:
        # Plain identifiers: psycopg's copy() without parameters sends the text
        # as it is, unlike execute() (see compose.py).
        return sql.SQL("COPY {} ({}) FROM STDIN").format(
            sql.Identifier(self.schema, self.table),
            sql.SQL(", ").join(sql.Identifier(name) for _, name in self.columns),
        )

    def texts(self, conn: psycopg.AsyncConnection) -> list[str]:
        """The statements to show the user."""
        return [*self.create, self.copy.as_string(conn) + ";"]


async def run(
    conn: psycopg.AsyncConnection,
    plan: Plan,
    path: Path,
    fmt: Format,
    width: int,
    *,
    timeout_ms: int,
) -> int:
    """Import the file and return how many rows went in."""
    wanted = [index for index, _ in plan.columns]
    rows = read_rows(path, fmt, width)

    def batch() -> list[list[str | None]]:
        return [[row[i] for i in wanted] for row in islice(rows, BATCH)]

    async with conn.transaction():
        if plan.create:
            await structure.apply(conn, plan.create)
        await conn.execute(
            sql.SQL("SET LOCAL statement_timeout = {}").format(sql.Literal(int(timeout_ms)))
        )
        async with conn.cursor() as cur:
            async with cur.copy(plan.copy) as copy:
                while found := await asyncio.to_thread(batch):
                    for row in found:
                        await copy.write_row(row)
            return cur.rowcount


CONTEXT = re.compile(r"line (\d+)(?:, column ([^:]+))?")


def failure_message(exc: psycopg.Error) -> str:
    """What Postgres refused, and where in the file."""
    message = exc.diag.message_primary or str(exc).strip()
    where = CONTEXT.search(exc.diag.context or "")
    if not where:
        return message
    place = f"Row {int(where[1]):,}"
    if where[2]:
        place += f", column {where[2]}"
    return f"{place}: {message}"
