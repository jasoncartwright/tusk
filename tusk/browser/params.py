"""Turning query-string parameters into a BrowseQuery, and back into links.

Filter rows travel as repeated ``col``/``op``/``val`` parameters, so a table
view with filters is an ordinary GET URL.

The raw ``where`` text is SQL, so a URL alone must not be able to run it: a
link on another site would otherwise run SQL as the signed-in user, and a
READ ONLY transaction doesn't stop functions with side effects (``dblink``,
``pg_terminate_backend``). The filter form and Tusk's own links carry a random
token kept in the session (``WHERE_TOKEN``). Without it the clause is *held*:
shown in the filter bar, but not run until the user presses Apply.
"""

from __future__ import annotations

import secrets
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
WHERE_TOKEN = "where_token"  # noqa: S105 (a parameter name, not a secret)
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
    # The session's token, if the request proved it may run raw SQL.
    where_token: str = ""

    @property
    def held(self) -> bool:
        """There is a WHERE clause this request may show but not run."""
        return bool(self.query.where) and not self.where_token


def default_page_size() -> int:
    size = getattr(settings, "TUSK_PAGE_SIZE", 200)
    return size if size in PAGE_SIZES else 200


def has_state(params: QueryDict) -> bool:
    return any(key in params for key in STATE_KEYS)


def parse(params: QueryDict, rel: Relation, where_token: str) -> Parsed:
    """Read the parameters. ``where_token`` is the session's token ("" if it
    has none yet, which holds any WHERE clause)."""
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
    given = params.get(WHERE_TOKEN, "")
    trusted = bool(where_token) and secrets.compare_digest(given.encode(), where_token.encode())
    return Parsed(query=query, rows=rows, errors=errors, where_token=where_token if trusted else "")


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
        if parsed.where_token:
            pairs.append((WHERE_TOKEN, parsed.where_token))
    if query.sort:
        pairs.append(("sort", query.sort.column))
        if query.sort.descending:
            pairs.append(("desc", "1"))
    if query.page_size != default_page_size():
        pairs.append(("size", str(query.page_size)))
    return pairs


def encode(pairs: list[tuple[str, str]]) -> str:
    return urlencode(pairs)
