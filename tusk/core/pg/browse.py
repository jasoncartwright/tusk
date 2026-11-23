"""Reading rows from one relation: paging, sorting, filtering and export.

All SQL is composed with ``psycopg.sql``. Column and table names are always
``Ident`` (see compose.py); filter values are always query parameters. The single
exception is the optional raw ``WHERE`` text the user types into the filter
bar, which is their own SQL by design. It is wrapped in parentheses on lines
of its own, its ``%`` signs are escaped so it can't take parameters, and every
browse query runs inside a ``READ ONLY`` transaction, so it can only read.

Values are fetched as text (``col::text``): the same canonical output psql
shows, with NULL kept apart from the empty string. Grid cells are cut to
``CELL_LIMIT`` characters on the server; the row detail view fetches up to
``DETAIL_LIMIT``.
"""

from __future__ import annotations

import base64
import binascii
import csv
import io
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import psycopg
from psycopg import sql

from .catalog import Relation
from .compose import Ident

CELL_LIMIT = 2048
DETAIL_LIMIT = 1_000_000
MAX_WHERE_LENGTH = 10_000
MAX_SELECTED_ROWS = 1000
EXPORT_BATCH = 1000

# code: (label, needs a value)
OPERATORS: dict[str, tuple[str, bool]] = {
    "eq": ("=", True),
    "ne": ("≠", True),
    "lt": ("<", True),
    "le": ("≤", True),
    "gt": (">", True),
    "ge": ("≥", True),
    "contains": ("contains", True),
    "not_contains": ("doesn't contain", True),
    "starts": ("starts with", True),
    "ends": ("ends with", True),
    "like": ("LIKE", True),
    "regex": ("matches regex", True),
    "in": ("is one of", True),
    "null": ("is NULL", False),
    "not_null": ("is not NULL", False),
}


class BrowseError(Exception):
    """A browse request the user can fix (bad cursor, unknown column...)."""


@dataclass(frozen=True)
class Filter:
    column: str
    op: str
    value: str = ""


@dataclass(frozen=True)
class Sort:
    column: str
    descending: bool = False


@dataclass
class BrowseQuery:
    filters: list[Filter] = field(default_factory=list)
    match_any: bool = False
    where: str = ""
    sort: Sort | None = None
    page_size: int = 200
    after: tuple[str, ...] | None = None
    before: tuple[str, ...] | None = None
    offset: int = 0

    @property
    def is_filtered(self) -> bool:
        return bool(self.filters or self.where.strip())


@dataclass(frozen=True)
class Cell:
    value: str | None
    truncated: bool = False

    @property
    def is_null(self) -> bool:
        return self.value is None

    @property
    def is_empty(self) -> bool:
        return self.value == ""


@dataclass(frozen=True)
class Row:
    cells: tuple[Cell, ...]
    # Opaque token that finds this row again (see Relation.identity).
    key: str


@dataclass
class Page:
    rows: list[Row]
    keyset: bool
    offset: int
    next_cursor: str | None = None
    prev_cursor: str | None = None
    has_next: bool = False
    has_prev: bool = False


# --- Tokens ------------------------------------------------------------------


def encode_token(values: Sequence[str | int]) -> str:
    raw = json.dumps(list(values), separators=(",", ":"), ensure_ascii=False).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def decode_token(token: str, *, length: int | None = None) -> tuple:
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        values = json.loads(raw)
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise BrowseError(
            "That page link is out of date. Start again from the first page."
        ) from None
    if not isinstance(values, list) or not all(isinstance(v, str | int) for v in values):
        raise BrowseError("That page link is out of date. Start again from the first page.")
    if length is not None and len(values) != length:
        raise BrowseError("That page link is out of date. Start again from the first page.")
    return tuple(values)


# --- SQL building ------------------------------------------------------------


def _ident(rel: Relation) -> sql.Composable:
    return Ident(rel.schema, rel.name)


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def filter_sql(rel: Relation, flt: Filter) -> tuple[sql.Composable, list[str]]:
    if rel.column(flt.column) is None:
        raise BrowseError("A filter refers to a column this table doesn't have.")
    if flt.op not in OPERATORS:
        raise BrowseError("A filter uses an unknown operator.")
    col = Ident(flt.column)
    as_text = sql.SQL("{}::text").format(col)
    simple = {"eq": "=", "ne": "<>", "lt": "<", "le": "<=", "gt": ">", "ge": ">="}
    match flt.op:
        case op if op in simple:
            return sql.SQL("{} {} %s").format(col, sql.SQL(simple[op])), [flt.value]
        case "contains":
            return sql.SQL("{} ILIKE %s").format(as_text), [f"%{_like_escape(flt.value)}%"]
        case "not_contains":
            return sql.SQL("NOT ({} ILIKE %s)").format(as_text), [f"%{_like_escape(flt.value)}%"]
        case "starts":
            return sql.SQL("{} ILIKE %s").format(as_text), [f"{_like_escape(flt.value)}%"]
        case "ends":
            return sql.SQL("{} ILIKE %s").format(as_text), [f"%{_like_escape(flt.value)}"]
        case "like":
            return sql.SQL("{} LIKE %s").format(as_text), [flt.value]
        case "regex":
            return sql.SQL("{} ~ %s").format(as_text), [flt.value]
        case "in":
            items = [v.strip() for v in flt.value.split(",") if v.strip()]
            if not items:
                raise BrowseError("“is one of” needs a comma-separated list of values.")
            placeholders = sql.SQL(", ").join(sql.Placeholder() * len(items))
            return sql.SQL("{} IN ({})").format(col, placeholders), items
        case "null":
            return sql.SQL("{} IS NULL").format(col), []
        case "not_null":
            return sql.SQL("{} IS NOT NULL").format(col), []
    raise BrowseError("A filter uses an unknown operator.")  # pragma: no cover


def where_parts(rel: Relation, query: BrowseQuery) -> tuple[list[sql.Composable], list]:
    """The filter conditions (already parenthesised) and their parameters."""
    parts: list[sql.Composable] = []
    params: list = []
    if query.filters:
        conds = []
        for flt in query.filters:
            cond, cond_params = filter_sql(rel, flt)
            conds.append(sql.SQL("({})").format(cond))
            params.extend(cond_params)
        joiner = sql.SQL(" OR ") if query.match_any else sql.SQL(" AND ")
        parts.append(sql.SQL("({})").format(joiner.join(conds)))
    raw = query.where.strip()
    if raw:
        if len(raw) > MAX_WHERE_LENGTH:
            raise BrowseError("The WHERE clause is too long.")
        # The user's own SQL, on its own lines so a trailing "--" comment
        # can't swallow the rest of the query. "%" is doubled because the
        # query is sent with parameters.
        parts.append(sql.SQL("(\n" + raw.replace("%", "%%") + "\n)"))
    return parts, params


def _where(parts: list[sql.Composable]) -> sql.Composable:
    if not parts:
        return sql.SQL("")
    return sql.SQL(" WHERE ") + sql.SQL(" AND ").join(parts)


def _select_list(rel: Relation, limit: int | None) -> sql.Composable:
    if limit is None:
        items = [sql.SQL("{}::text").format(Ident(c.name)) for c in rel.columns]
    else:
        items = [
            sql.SQL("left({}::text, {})").format(Ident(c.name), sql.Literal(limit + 1))
            for c in rel.columns
        ]
    return sql.SQL(", ").join(items) if items else sql.SQL("NULL")


def _key_list(rel: Relation) -> sql.Composable:
    if rel.identity == "pk":
        return sql.SQL(", ").join(sql.SQL("{}::text").format(Ident(c)) for c in rel.primary_key)
    if rel.identity == "ctid":
        return sql.SQL("ctid::text")
    return sql.SQL("NULL::text")


def _pk_tuple(rel: Relation) -> sql.Composable:
    return sql.SQL("({})").format(
        sql.SQL(", ").join(Ident(rel.schema, rel.name, c) for c in rel.primary_key)
    )


def _order(rel: Relation, sort: Sort | None, *, reverse: bool = False) -> sql.Composable:
    """ORDER BY the chosen column, then the primary key (or ctid) to break
    ties. Unsorted tables without a primary key get no ORDER BY at all:
    sorting a huge heap by ctid would read the whole table for every page.

    Columns are qualified with the table name: a bare name in ORDER BY would
    match an *output* column first, such as the ``id::text`` key column."""

    def qualified(column: str) -> sql.Composable:
        return Ident(rel.schema, rel.name, column)

    keys: list[sql.Composable] = []
    if sort is not None:
        if rel.column(sort.column) is None:
            raise BrowseError("You can only sort by one of the table's columns.")
        desc = sort.descending != reverse
        keys.append(
            sql.SQL("{} {}").format(qualified(sort.column), sql.SQL("DESC" if desc else "ASC"))
        )
    tiebreak_desc = reverse if sort is None else (sort.descending != reverse)
    direction = sql.SQL("DESC" if tiebreak_desc else "ASC")
    if rel.identity == "pk":
        keys.extend(
            sql.SQL("{} {}").format(qualified(c), direction)
            for c in rel.primary_key
            if sort is None or c != sort.column
        )
    elif rel.identity == "ctid" and sort is not None:
        keys.append(sql.SQL("{} {}").format(qualified("ctid"), direction))
    if not keys:
        return sql.SQL("")
    return sql.SQL(" ORDER BY ") + sql.SQL(", ").join(keys)


def uses_keyset(rel: Relation, sort: Sort | None) -> bool:
    """Keyset paging works when rows are ordered by the primary key alone."""
    if rel.identity != "pk":
        return False
    if sort is None:
        return True
    return len(rel.primary_key) == 1 and sort.column == rel.primary_key[0]


@asynccontextmanager
async def read_only(conn: psycopg.AsyncConnection):
    """A READ ONLY transaction on an auto-commit connection."""
    async with conn.transaction():
        await conn.execute("SET TRANSACTION READ ONLY")
        yield


def _row_from(rel: Relation, record: Sequence, limit: int) -> Row:
    n = len(rel.columns)
    cells = tuple(
        Cell(None) if v is None else Cell(v[:limit], truncated=len(v) > limit) for v in record[:n]
    )
    key_values = record[n:] if rel.columns else record[1:]
    return Row(cells=cells, key=encode_token(key_values) if rel.identity != "offset" else "")


async def fetch_page(conn: psycopg.AsyncConnection, rel: Relation, query: BrowseQuery) -> Page:
    parts, params = where_parts(rel, query)
    size = query.page_size
    keyset = uses_keyset(rel, query.sort)
    descending = bool(query.sort and query.sort.descending)
    backwards = keyset and query.before is not None
    offset = 0 if keyset else max(query.offset, 0)

    if keyset and (query.after is not None or query.before is not None):
        cursor = query.after if query.after is not None else query.before
        if len(cursor) != len(rel.primary_key):
            raise BrowseError("That page link is out of date. Start again from the first page.")
        # Moving forwards in an ascending sort means "greater than".
        greater = (query.after is not None) != descending
        placeholders = sql.SQL(", ").join(sql.Placeholder() * len(cursor))
        parts = [
            *parts,
            sql.SQL("{} {} ({})").format(
                _pk_tuple(rel), sql.SQL(">" if greater else "<"), placeholders
            ),
        ]
        params = [*params, *cursor]

    stmt = sql.SQL("SELECT {cols}, {keys} FROM {rel}{where}{order} LIMIT %s OFFSET %s").format(
        cols=_select_list(rel, CELL_LIMIT),
        keys=_key_list(rel),
        rel=_ident(rel),
        where=_where(parts),
        order=_order(rel, query.sort, reverse=backwards),
    )
    async with read_only(conn):
        cur = await conn.execute(stmt, [*params, size + 1, offset])
        records = await cur.fetchall()

    more = len(records) > size
    records = records[:size]
    if backwards:
        records.reverse()
    rows = [_row_from(rel, r, CELL_LIMIT) for r in records]
    page = Page(rows=rows, keyset=keyset, offset=offset)

    if keyset:
        if backwards:
            page.has_prev, page.has_next = more, True
        else:
            page.has_next = more
            page.has_prev = query.after is not None
        if rows:
            page.next_cursor = rows[-1].key if page.has_next else None
            page.prev_cursor = rows[0].key if page.has_prev else None
        elif backwards:
            page.has_next = False
    else:
        page.has_next = more
        page.has_prev = offset > 0
    return page


def _key_condition(rel: Relation, key: str) -> tuple[sql.Composable, list]:
    if rel.identity == "pk":
        values = decode_token(key, length=len(rel.primary_key))
        placeholders = sql.SQL(", ").join(sql.Placeholder() * len(values))
        return sql.SQL("{} = ({})").format(_pk_tuple(rel), placeholders), list(values)
    if rel.identity == "ctid":
        values = decode_token(key, length=1)
        return sql.SQL("ctid = %s::tid"), [values[0]]
    raise BrowseError("Rows in this relation can't be looked up by key.")


async def fetch_row(
    conn: psycopg.AsyncConnection,
    rel: Relation,
    *,
    key: str = "",
    query: BrowseQuery | None = None,
    position: int | None = None,
) -> Row | None:
    """One row with values up to DETAIL_LIMIT characters.

    Found by its key token, or for relations without one (views), by its
    position in the given filtered, sorted query.
    """
    if rel.identity == "offset":
        if query is None or position is None or position < 0:
            raise BrowseError("Rows in this relation can't be looked up by key.")
        parts, params = where_parts(rel, query)
        stmt = sql.SQL(
            "SELECT {cols}, NULL::text FROM {rel}{where}{order} LIMIT 1 OFFSET %s"
        ).format(
            cols=_select_list(rel, DETAIL_LIMIT),
            rel=_ident(rel),
            where=_where(parts),
            order=_order(rel, query.sort),
        )
        params = [*params, position]
    else:
        cond, params = _key_condition(rel, key)
        stmt = sql.SQL("SELECT {cols}, {keys} FROM {rel} WHERE {cond}").format(
            cols=_select_list(rel, DETAIL_LIMIT), keys=_key_list(rel), rel=_ident(rel), cond=cond
        )
    async with read_only(conn):
        cur = await conn.execute(stmt, params)
        record = await cur.fetchone()
    return None if record is None else _row_from(rel, record, DETAIL_LIMIT)


async def exact_count(
    conn: psycopg.AsyncConnection,
    rel: Relation,
    query: BrowseQuery,
    *,
    timeout_ms: int | None = None,
) -> int:
    """count(*) of the rows matching the filters.

    ``timeout_ms`` caps this one statement (raising QueryCanceled), so an
    automatic count on a huge table can't hold a pooled connection for the
    full session timeout.
    """
    parts, params = where_parts(rel, query)
    stmt = sql.SQL("SELECT count(*) FROM {rel}{where}").format(rel=_ident(rel), where=_where(parts))
    async with read_only(conn):
        if timeout_ms is not None:
            await conn.execute(
                sql.SQL("SET LOCAL statement_timeout = {}").format(sql.Literal(int(timeout_ms))), []
            )
        cur = await conn.execute(stmt, params)
        return (await cur.fetchone())[0]


# --- Export ------------------------------------------------------------------

EXPORT_FORMATS = {
    "csv": ("text/csv; charset=utf-8", "csv"),
    "tsv": ("text/tab-separated-values; charset=utf-8", "tsv"),
    "json": ("application/json; charset=utf-8", "json"),
    "sql": ("application/sql; charset=utf-8", "sql"),
}


def selection_condition(rel: Relation, keys: Sequence[str]) -> tuple[sql.Composable, list]:
    if not keys:
        raise BrowseError("No rows are selected.")
    if len(keys) > MAX_SELECTED_ROWS:
        raise BrowseError(f"Select at most {MAX_SELECTED_ROWS:,} rows at a time.")
    conds, params = [], []
    for key in keys:
        cond, cond_params = _key_condition(rel, key)
        conds.append(sql.SQL("({})").format(cond))
        params.extend(cond_params)
    return sql.SQL("({})").format(sql.SQL(" OR ").join(conds)), params


async def export_rows(
    conn: psycopg.AsyncConnection,
    rel: Relation,
    query: BrowseQuery,
    fmt: str,
    *,
    keys: Sequence[str] | None = None,
) -> AsyncIterator[str]:
    """Stream the filtered, sorted rows (or just the selected ones) as text.

    Uses a server-side cursor inside a READ ONLY transaction, so memory use
    stays flat however many rows match.
    """
    if fmt not in EXPORT_FORMATS:
        raise BrowseError("Unknown export format.")
    parts, params = where_parts(rel, query)
    if keys is not None:
        cond, key_params = selection_condition(rel, keys)
        parts = [*parts, cond]
        params = [*params, *key_params]
    if fmt == "json":
        inner = sql.SQL("SELECT {cols} FROM {rel}{where}{order}").format(
            cols=sql.SQL(", ").join(Ident(c.name) for c in rel.columns) or sql.SQL("1"),
            rel=_ident(rel),
            where=_where(parts),
            order=_order(rel, query.sort),
        )
        stmt = sql.SQL("SELECT row_to_json(t)::text FROM ({}) AS t").format(inner)
    else:
        stmt = sql.SQL("SELECT {cols} FROM {rel}{where}{order}").format(
            cols=_select_list(rel, None),
            rel=_ident(rel),
            where=_where(parts),
            order=_order(rel, query.sort),
        )

    names = list(rel.column_names)
    # Shown to the user, not executed here: plain identifiers, no % doubling.
    insert_prefix = sql.SQL("INSERT INTO {} ({}) VALUES ").format(
        sql.Identifier(rel.schema, rel.name), sql.SQL(", ").join(sql.Identifier(n) for n in names)
    )
    async with read_only(conn), conn.cursor(name="tusk_export") as cur:
        await cur.execute(stmt, params)
        first = True
        if fmt in ("csv", "tsv"):
            yield _delimited([names], fmt)
        elif fmt == "json":
            yield "["
        prefix = insert_prefix.as_string(conn) if fmt == "sql" else ""
        while batch := await cur.fetchmany(EXPORT_BATCH):
            if fmt in ("csv", "tsv"):
                yield _delimited([["" if v is None else v for v in r] for r in batch], fmt)
            elif fmt == "json":
                chunk = ",\n".join(r[0] for r in batch)
                yield ("\n" if first else ",\n") + chunk
            else:
                yield "".join(
                    prefix
                    + sql.SQL("({});\n")
                    .format(sql.SQL(", ").join(sql.Literal(v) for v in r))
                    .as_string(conn)
                    for r in batch
                )
            first = False
        if fmt == "json":
            yield "\n]\n"


def _delimited(rows: list[list[str]], fmt: str) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter="\t" if fmt == "tsv" else ",", lineterminator="\n")
    writer.writerows(rows)
    return buffer.getvalue()
