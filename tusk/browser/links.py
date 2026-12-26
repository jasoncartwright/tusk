"""Links that follow foreign keys, and the way back.

A foreign key link is an ordinary table URL whose filters pin the key's
columns (``col=id&op=eq&val=17``). Filter values only ever travel as query
parameters to Postgres, so these links never carry raw SQL and need no WHERE
token (see params.py).

The page a link came from travels along in ``from``, so the table it opens can
offer a way back. It names a table and, when the session doesn't already
remember them, its filters. A raw WHERE clause is never put in it, and is
dropped if someone else's link has one.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from django.http import QueryDict

from tusk.core.pg.browse import BrowseError, Cell, decode_token, encode_token
from tusk.core.pg.catalog import ForeignKey, Relation

from . import params as qp

FROM = "from"
PAGING_KEYS = ("after", "before", "offset")
# What a way back may restore. Never "where": see the module docstring.
BACK_KEYS = (*(k for k in qp.STATE_KEYS if k != "where"), *PAGING_KEYS)


@dataclass(frozen=True)
class RowLink:
    url: str
    # The table the link opens, with its schema if that's a different one.
    table: str
    # What it filters on: "id = 17".
    condition: str
    # The key's columns in the table that holds the foreign key.
    columns: str = ""


@dataclass(frozen=True)
class Back:
    url: str
    table: str


def _table_url(target, schema: str, table: str, pairs: list[tuple[str, str]]) -> str:
    from .views import Target

    url = Target(target.profile, target.db, schema, table).url("browser:table")
    return f"{url}&{qp.encode(pairs)}" if pairs else url


def origin(target, params: QueryDict, state: list[tuple[str, str]]) -> str:
    """The ``from`` token for links leaving the current table view."""
    pairs = [(k, params[k]) for k in PAGING_KEYS if params.get(k)]
    if FROM in params:
        # Views opened from a link aren't remembered in the session, so the
        # way back has to carry their filters itself.
        pairs = [(k, v) for k, v in state if k in BACK_KEYS] + pairs
    return encode_token([target.schema, target.table, qp.encode(pairs)])


def back(target, token: str) -> Back | None:
    """The way back described by a ``from`` token, or None if it's unusable."""
    if not token:
        return None
    try:
        values = decode_token(token, length=3)
        "".join(map(str, values)).encode()  # a lone surrogate can't go in a URL
    except (BrowseError, UnicodeEncodeError):
        return None
    schema, table, query = (str(v) for v in values)
    if not schema or not table:
        return None
    pairs = [
        (key, value)
        for key, items in QueryDict(query).lists()
        if key in BACK_KEYS
        for value in items
    ]
    return Back(_table_url(target, schema, table, pairs), _label(target, schema, table))


def _label(target, schema: str, table: str) -> str:
    return table if schema == target.schema else f"{schema}.{table}"


def _link(
    target, schema: str, table: str, columns: Iterable[str], cells: Iterable[Cell], from_token: str
) -> tuple[str, str] | None:
    """(url, condition) for the rows where ``columns`` equal ``cells``."""
    pairs: list[tuple[str, str]] = []
    shown = []
    for column, cell in zip(columns, cells, strict=True):
        # NULL refers to nothing. Cut or empty values can't be filtered on.
        if not cell.value or cell.truncated:
            return None
        pairs += [("col", column), ("op", "eq"), ("val", cell.value)]
        value = cell.value if len(cell.value) <= 40 else cell.value[:39] + "…"
        shown.append(f"{column} = {value}")
    if len(shown) > qp.MAX_FILTERS:
        return None
    pairs.append((FROM, from_token))
    return _table_url(target, schema, table, pairs), ", ".join(shown)


def outgoing(
    target, rel: Relation, keys: Iterable[ForeignKey], cells: Iterable[Cell], from_token: str
) -> list[tuple[ForeignKey, RowLink]]:
    """Links from one row to the rows its foreign keys point at."""
    by_name = dict(zip(rel.column_names, cells, strict=True))
    links = []
    for key in keys:
        made = _link(
            target,
            key.ref_schema,
            key.ref_table,
            key.ref_columns,
            [by_name[c] for c in key.columns],
            from_token,
        )
        if made:
            url, condition = made
            table = _label(target, key.ref_schema, key.ref_table)
            links.append((key, RowLink(url, table, condition, ", ".join(key.columns))))
    return links


def incoming(
    target, rel: Relation, keys: Iterable[ForeignKey], cells: Iterable[Cell], from_token: str
) -> list[RowLink]:
    """Links from one row to the rows whose foreign keys point at it."""
    by_name = dict(zip(rel.column_names, cells, strict=True))
    links = []
    for key in keys:
        made = _link(
            target,
            key.schema,
            key.table,
            key.columns,
            [by_name[c] for c in key.ref_columns],
            from_token,
        )
        if made:
            url, condition = made
            table = _label(target, key.schema, key.table)
            links.append(RowLink(url, table, condition, ", ".join(key.columns)))
    return links


def by_column(links: list[tuple[ForeignKey, RowLink]]) -> Mapping[str, RowLink]:
    """The one link each cell shows: a key on that column alone wins over one
    that spans several columns."""
    chosen: dict[str, RowLink] = {}
    for key, link in sorted(links, key=lambda item: len(item[0].columns)):
        for column in key.columns:
            chosen.setdefault(column, link)
    return chosen
