"""Turning query-string parameters into a BrowseQuery, and back into links.

Filter rows travel as repeated ``col``/``op``/``val`` parameters, so a table
view with filters is an ordinary, shareable GET URL.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import zip_longest
from urllib.parse import urlencode

from django.conf import settings
from django.http import QueryDict

from tusk.core.pg.browse import OPERATORS, BrowseError, BrowseQuery, Filter, Sort, decode_token
from tusk.core.pg.catalog import Relation

PAGE_SIZES = (50, 100, 200, 500, 1000)
# Parameters that describe *what* is shown (kept in links and remembered per
# table), as opposed to where in the result the page is (cursors, offset).
STATE_KEYS = ("col", "op", "val", "match", "where", "sort", "desc", "size")
MAX_FILTERS = 20
MAX_OFFSET = 50_000_000


@dataclass(frozen=True)
class FilterRow:
    column: str = ""
    op: str = "eq"
    value: str = ""
    active: bool = False

    @property
    def needs_value(self) -> bool:
        return OPERATORS.get(self.op, ("", True))[1]


@dataclass
class Parsed:
    query: BrowseQuery
    rows: list[FilterRow]
    errors: list[str]


def default_page_size() -> int:
    size = getattr(settings, "TUSK_PAGE_SIZE", 200)
    return size if size in PAGE_SIZES else 200


def has_state(params: QueryDict) -> bool:
    return any(key in params for key in STATE_KEYS)


def parse(params: QueryDict, rel: Relation) -> Parsed:
    errors: list[str] = []
    rows: list[FilterRow] = []
    names = set(rel.column_names)
    triples = zip_longest(
        params.getlist("col"), params.getlist("op"), params.getlist("val"), fillvalue=""
    )
    for column, op, value in list(triples)[:MAX_FILTERS]:
        op = op if op in OPERATORS else "eq"
        known = column in names
        needs_value = OPERATORS[op][1]
        active = known and (bool(value) or not needs_value)
        rows.append(FilterRow(column if known else "", op, value, active))

    remove = params.get("remove")
    if remove is not None and remove.isdigit() and int(remove) < len(rows):
        del rows[int(remove)]
    if "add" in params and len(rows) < MAX_FILTERS:
        rows.append(FilterRow(column=rel.columns[0].name if rel.columns else ""))

    sort = None
    if (column := params.get("sort")) in names:
        sort = Sort(column, params.get("desc") == "1")

    try:
        size = int(params.get("size", ""))
    except ValueError:
        size = default_page_size()
    if size not in PAGE_SIZES:
        size = default_page_size()

    query = BrowseQuery(
        filters=[Filter(r.column, r.op, r.value) for r in rows if r.active],
        match_any=params.get("match") == "any",
        where=params.get("where", "").strip(),
        sort=sort,
        page_size=size,
    )
    for name in ("after", "before"):
        token = params.get(name)
        if token:
            try:
                setattr(query, name, tuple(str(v) for v in decode_token(token)))
            except BrowseError as exc:
                errors.append(str(exc))
            break
    try:
        query.offset = min(max(int(params.get("offset", "0")), 0), MAX_OFFSET)
    except ValueError:
        query.offset = 0
    return Parsed(query=query, rows=rows, errors=errors)


def state_pairs(parsed: Parsed) -> list[tuple[str, str]]:
    """The query-string pairs that reproduce the current view (no cursor)."""
    query = parsed.query
    pairs: list[tuple[str, str]] = []
    for row in parsed.rows:
        if row.active:
            pairs += [("col", row.column), ("op", row.op), ("val", row.value)]
    if query.match_any:
        pairs.append(("match", "any"))
    if query.where:
        pairs.append(("where", query.where))
    if query.sort:
        pairs.append(("sort", query.sort.column))
        if query.sort.descending:
            pairs.append(("desc", "1"))
    if query.page_size != default_page_size():
        pairs.append(("size", str(query.page_size)))
    return pairs


def encode(pairs: list[tuple[str, str]]) -> str:
    return urlencode(pairs)
