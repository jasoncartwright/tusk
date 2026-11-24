"""Changing rows from the table browser: updates, inserts and deletes.

The browser stages edits as a :class:`ChangeSet`. Before anything runs, the
user sees the exact SQL (:func:`plan`); saving rebuilds the same statements
from the same change set, checks they match what was shown (by digest), and
runs them in one transaction (:func:`apply`).

Each statement is composed twice from the same parts (see ``_Twin``): for
display, with ``sql.Identifier`` and ``sql.Literal``, and for execution,
with ``Ident`` and placeholders. Values are sent as untyped parameters, so
Postgres casts them to each column's type exactly as it would cast a quoted
literal typed into psql: the statement that runs means what the preview
says.

Rows are found by primary key. Each UPDATE also checks that the columns it
changes still hold the values the user started from (``IS NOT DISTINCT
FROM``, compared as text): if someone else changed the row in the meantime,
the statement matches no row and the whole save is rolled back. Tables
without a primary key aren't editable (see ``Relation.editable``).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

import psycopg
from psycopg import sql

from .browse import BrowseError, decode_token
from .catalog import Relation
from .compose import Ident

MAX_CHANGES = 1000
MAX_VALUE_LENGTH = 10_000_000

Value = str | None
UNREADABLE = "The changes couldn't be read. Reload the page and try again."


class EditError(BrowseError):
    """A change set the user can fix: unknown column, bad JSON, too big..."""


class Conflict(Exception):
    """A row changed or disappeared between loading it and saving."""

    def __init__(self, message: str, index: int):
        super().__init__(message)
        self.index = index


@dataclass
class Update:
    key: str
    values: dict[str, Value]
    original: dict[str, Value] = field(default_factory=dict)


@dataclass
class Insert:
    # Columns left out take their default.
    values: dict[str, Value]


@dataclass
class ChangeSet:
    updates: list[Update] = field(default_factory=list)
    inserts: list[Insert] = field(default_factory=list)
    deletes: list[str] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.updates) + len(self.inserts) + len(self.deletes)

    def to_json(self) -> str:
        return json.dumps(
            {
                "update": [
                    {"key": u.key, "set": u.values, "was": u.original} for u in self.updates
                ],
                "insert": [{"set": i.values} for i in self.inserts],
                "delete": self.deletes,
            },
            separators=(",", ":"),
            ensure_ascii=False,
        )

    @classmethod
    def from_json(cls, text: str) -> ChangeSet:
        if not text.strip():
            return cls()
        try:
            data = json.loads(text)
        except ValueError:
            raise EditError(UNREADABLE) from None
        if not isinstance(data, dict):
            raise EditError(UNREADABLE)
        changes = cls()
        for item in _list(data.get("update")):
            changes.updates.append(
                Update(
                    key=_str(item.get("key") if isinstance(item, dict) else None),
                    values=_values(item.get("set")),
                    original=_values(item.get("was")),
                )
            )
        for item in _list(data.get("insert")):
            changes.inserts.append(
                Insert(values=_values(item.get("set") if isinstance(item, dict) else None))
            )
        changes.deletes = [_str(k) for k in _list(data.get("delete"))]
        return changes

    def merge(self, other: ChangeSet) -> ChangeSet:
        """This change set with ``other`` on top: later values win, and a
        deleted row drops its pending update."""
        by_key: dict[str, Update] = {}
        for upd in [*self.updates, *other.updates]:
            if upd.key in by_key:
                existing = by_key[upd.key]
                existing.values.update(upd.values)
                for col, was in upd.original.items():
                    existing.original.setdefault(col, was)
            else:
                by_key[upd.key] = Update(upd.key, dict(upd.values), dict(upd.original))
        deletes = list(dict.fromkeys([*self.deletes, *other.deletes]))
        for key in deletes:
            by_key.pop(key, None)
        return ChangeSet(
            updates=list(by_key.values()),
            inserts=[*self.inserts, *other.inserts],
            deletes=deletes,
        )


def _list(value) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise EditError(UNREADABLE)
    return value


def _str(value) -> str:
    if not isinstance(value, str) or not value:
        raise EditError(UNREADABLE)
    return value


def _values(value) -> dict[str, Value]:
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and (v is None or isinstance(v, str)) for k, v in value.items()
    ):
        raise EditError(UNREADABLE)
    return dict(value)


# --- Planning ------------------------------------------------------------------


class _Twin:
    """One statement built twice from the same parts: as display text, with
    ``sql.Identifier`` and ``sql.Literal`` (what the user reviews), and as an
    executable query, with ``Ident`` and placeholders plus a parameter list
    (what runs). Building both in one pass keeps them in step."""

    def __init__(self, display: sql.Composable, query: sql.Composable, params: list):
        self.display = display
        self.query = query
        self.params = params

    @classmethod
    def raw(cls, text: str) -> _Twin:
        return cls(sql.SQL(text), sql.SQL(text), [])

    @classmethod
    def name(cls, *parts: str) -> _Twin:
        return cls(sql.Identifier(*parts), Ident(*parts), [])

    @classmethod
    def value(cls, value: Value) -> _Twin:
        if value is None:
            return cls.raw("NULL")
        return cls(sql.Literal(value), sql.Placeholder(), [value])

    @classmethod
    def join(cls, sep: str, items: Sequence[_Twin]) -> _Twin:
        return cls(
            sql.SQL(sep).join(i.display for i in items),
            sql.SQL(sep).join(i.query for i in items),
            [p for i in items for p in i.params],
        )

    def format(self, *args: _Twin) -> _Twin:
        template = self.display
        if not isinstance(template, sql.SQL):  # pragma: no cover
            raise TypeError("Only an SQL template can be formatted.")
        return _Twin(
            template.format(*(a.display for a in args)),
            template.format(*(a.query for a in args)),
            [p for a in args for p in a.params],
        )


def _sql(text: str) -> _Twin:
    return _Twin.raw(text)


@dataclass(frozen=True)
class Planned:
    kind: str  # update, insert or delete
    display: sql.Composable
    query: sql.Composable
    params: list
    # The primary key values of the row, for messages ("id 5").
    key_label: str = ""
    # Finds the row by primary key alone (executable form and parameters),
    # to tell a deleted row from a changed one.
    key_query: sql.Composable | None = None
    key_params: list = field(default_factory=list)


@dataclass
class Plan:
    rel: Relation
    statements: list[Planned]

    @property
    def counts(self) -> dict[str, int]:
        result = {"update": 0, "insert": 0, "delete": 0}
        for p in self.statements:
            result[p.kind] += 1
        return result

    def texts(self, conn: psycopg.AsyncConnection) -> list[str]:
        """The statements as the user reviews them."""
        return [p.display.as_string(conn) for p in self.statements]

    def digest(self, conn: psycopg.AsyncConnection) -> str:
        joined = "\n".join(self.texts(conn))
        return hashlib.sha256(joined.encode()).hexdigest()[:32]


def _key_values(rel: Relation, key: str) -> tuple[str, ...]:
    try:
        values = decode_token(key, length=len(rel.primary_key))
    except BrowseError:
        values = ()
    if len(values) != len(rel.primary_key) or not all(isinstance(v, str) for v in values):
        raise EditError("A row reference is out of date. Reload the page and try again.")
    return values


def _key_condition(rel: Relation, values: Sequence[str]) -> _Twin:
    return _Twin.join(
        " AND ",
        [
            _sql("{} = {}").format(_Twin.name(col), _Twin.value(value))
            for col, value in zip(rel.primary_key, values, strict=True)
        ],
    )


def _key_label(rel: Relation, values: Sequence[str]) -> str:
    return ", ".join(f"{col} {value}" for col, value in zip(rel.primary_key, values, strict=True))


def _check_columns(rel: Relation, values: Mapping[str, Value], *, inserting: bool) -> None:
    for name, value in values.items():
        col = rel.column(name)
        if col is None:
            raise EditError("A change refers to a column this table doesn't have.")
        if not col.editable:
            verb = "given a value" if inserting else "changed"
            raise EditError(f"The column {name} is generated, so it can't be {verb}.")
        if value is None:
            continue
        if len(value) > MAX_VALUE_LENGTH:
            raise EditError(f"The value for {name} is too long.")
        if col.is_json:
            try:
                json.loads(value)
            except ValueError:
                raise EditError(f"The value for {name} isn't valid JSON.") from None


def _planned(kind: str, stmt: _Twin, label: str = "", key: _Twin | None = None) -> Planned:
    return Planned(
        kind,
        stmt.display,
        stmt.query,
        stmt.params,
        label,
        key.query if key else None,
        key.params if key else [],
    )


def plan(rel: Relation, changes: ChangeSet) -> Plan:
    """The statements that apply ``changes``: deletes, then updates, then
    inserts. Raises EditError for anything Postgres would only reject later
    in a less helpful way."""
    if not rel.editable:
        raise EditError(rel.not_editable_reason)
    if not len(changes):
        raise EditError("There are no changes to save.")
    if len(changes) > MAX_CHANGES:
        raise EditError(f"Save at most {MAX_CHANGES:,} changes at a time.")
    table = _Twin.name(rel.schema, rel.name)
    planned: list[Planned] = []

    for key in changes.deletes:
        values = _key_values(rel, key)
        cond = _key_condition(rel, values)
        stmt = _sql("DELETE FROM {} WHERE {};").format(table, cond)
        planned.append(_planned("delete", stmt, _key_label(rel, values), cond))

    for upd in changes.updates:
        values = _key_values(rel, upd.key)
        _check_columns(rel, upd.values, inserting=False)
        changed = {
            col: val
            for col, val in upd.values.items()
            if col not in upd.original or upd.original[col] != val
        }
        if not changed:
            continue
        cond = _key_condition(rel, values)
        # Columns in table order, so the statement is the same however the
        # edits were made. Only the changed columns are checked for conflicts.
        order = [c.name for c in rel.columns if c.name in changed]
        checks = [
            _sql("{}::text IS NOT DISTINCT FROM {}").format(
                _Twin.name(col), _Twin.value(upd.original[col])
            )
            for col in order
            if col in upd.original
        ]
        assignments = _Twin.join(
            ", ",
            [_sql("{} = {}").format(_Twin.name(col), _Twin.value(changed[col])) for col in order],
        )
        where = _Twin.join(" AND ", [cond, *checks])
        stmt = _sql("UPDATE {} SET {} WHERE {};").format(table, assignments, where)
        planned.append(_planned("update", stmt, _key_label(rel, values), cond))

    for ins in changes.inserts:
        _check_columns(rel, ins.values, inserting=True)
        order = [c.name for c in rel.columns if c.name in ins.values]
        if order:
            stmt = _sql("INSERT INTO {} ({}) VALUES ({});").format(
                table,
                _Twin.join(", ", [_Twin.name(c) for c in order]),
                _Twin.join(", ", [_Twin.value(ins.values[c]) for c in order]),
            )
        else:
            stmt = _sql("INSERT INTO {} DEFAULT VALUES;").format(table)
        planned.append(_planned("insert", stmt))

    if not planned:
        raise EditError("There are no changes to save.")
    return Plan(rel, planned)


# --- Applying ------------------------------------------------------------------


@dataclass
class Applied:
    counts: dict[str, int]

    @property
    def summary(self) -> str:
        parts = []
        for kind, verb in (("update", "updated"), ("insert", "added"), ("delete", "deleted")):
            n = self.counts.get(kind, 0)
            if n:
                parts.append(f"{n:,} {'row' if n == 1 else 'rows'} {verb}")
        text = ", ".join(parts)
        return (text[:1].upper() + text[1:] + ".") if text else "Nothing changed."


class StatementFailed(Exception):
    """Postgres refused one of the statements; nothing was saved."""

    def __init__(self, error: psycopg.Error, index: int):
        super().__init__(str(error))
        self.error = error
        self.index = index


async def apply(conn: psycopg.AsyncConnection, the_plan: Plan) -> Applied:
    """Run the plan in one transaction: all of it or none of it.

    The caller must have checked that the profile isn't read-only. Postgres
    enforces it too: read-only profiles connect with
    ``default_transaction_read_only = on`` and nothing here turns it off.
    """
    table = Ident(the_plan.rel.schema, the_plan.rel.name)
    async with conn.transaction():
        for index, planned in enumerate(the_plan.statements):
            try:
                cur = await conn.execute(planned.query, planned.params, prepare=False)
            except psycopg.Error as exc:
                raise StatementFailed(exc, index) from exc
            if cur.rowcount == 1 or planned.kind == "insert":
                continue
            # No row matched: find out why, then roll everything back.
            probe = sql.SQL("SELECT 1 FROM {} WHERE {}").format(table, planned.key_query)
            found = await (await conn.execute(probe, planned.key_params)).fetchone()
            if found is None:
                message = f"The row with {planned.key_label} no longer exists."
            else:
                message = (
                    f"The row with {planned.key_label} was changed by someone else "
                    "after you loaded it."
                )
            raise Conflict(message, index)
    return Applied(the_plan.counts)
