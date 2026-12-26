"""Changing a table's structure: staged changes, the SQL for them, applying it.

The structure page collects a :class:`Changes` set. Nothing runs until the
user applies it: :func:`plan` turns the whole set into statements, the page
shows them, and :func:`apply` runs exactly that text in one transaction, so a
failure leaves the table as it was.

DDL can't take query parameters, so the statements are composed once with
``sql.Identifier`` and ``sql.Literal`` and the finished text is what is both
shown and run (as the user's own SQL, see ``compose.user_sql``).

Types, defaults, conditions and column lists are SQL the user types, by
design, like the raw WHERE box. :func:`fragment` checks that each is one
self-contained piece, so a stray bracket, quote or semicolon is reported
against its field. The guarantee that nothing extra runs doesn't rest on that:
each statement is sent with the extended protocol, where Postgres refuses more
than one command.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from dataclasses import dataclass, field

import psycopg
from psycopg import sql

from .browse import BrowseError
from .compose import user_sql
from .ddl import Structure
from .sqltext import COMMENT, PARAM, PUNCT, SPACE, tokenize

MAX_CHANGES = 200
MAX_FRAGMENT = 5000
MAX_NAME_BYTES = 63
LOCK_TIMEOUT = "5s"
INDEX_METHODS = ("btree", "hash", "gin", "gist", "brin", "spgist")
ON_DELETE = {
    "": "Refuse the delete",
    "CASCADE": "Delete these rows too",
    "SET NULL": "Set to NULL",
    "SET DEFAULT": "Set to the default",
    "RESTRICT": "Refuse at once, even inside a transaction",
}
UNREADABLE = "The changes couldn't be read. Reload the page and try again."


class StructureError(BrowseError):
    """A change the user can fix."""


# --- Checking what the user typed -----------------------------------------------


def check_name(name: str) -> str:
    """A name for a new or renamed object, or StructureError."""
    if not name.strip():
        raise StructureError("Enter a name.")
    if "\x00" in name:
        raise StructureError("Names can't contain a null character.")
    if len(name.encode("utf-8", "surrogatepass")) > MAX_NAME_BYTES:
        raise StructureError(f"Postgres names can be at most {MAX_NAME_BYTES} bytes long.")
    return name


def fragment(text: str, *, commas: bool = False) -> str:
    """One piece of SQL to put inside a statement, or StructureError.

    ``commas`` allows a list, such as an index's columns.
    """
    text = text.strip()
    if len(text) > MAX_FRAGMENT:
        raise StructureError("That's too long.")
    if "\x00" in text:
        raise StructureError("SQL can't contain a null character.")
    # A quote left open would swallow this last bracket.
    tokens = tokenize(text + "\n)")
    if tokens[-1].kind != PUNCT or tokens[-1].text != ")":
        raise StructureError("A quote is never closed.")
    open_brackets: list[str] = []
    for token in tokens[:-1]:
        if token.kind == COMMENT:
            raise StructureError("Leave SQL comments out.")
        if token.kind == PARAM:
            raise StructureError("Placeholders such as $1 can't be used here.")
        if token.kind != PUNCT:
            continue
        if token.text == ";":
            raise StructureError("Leave the semicolon out.")
        if token.text == "," and not open_brackets and not commas:
            raise StructureError("There's a comma outside brackets.")
        if token.text in "([":
            open_brackets.append(token.text)
        elif token.text in ")]" and (
            not open_brackets or open_brackets.pop() + token.text not in ("()", "[]")
        ):
            raise StructureError("The brackets don't match.")
    if open_brackets:
        raise StructureError("A bracket is never closed.")
    if not any(t.kind != SPACE for t in tokens[:-1]):
        return ""
    return text


# --- The change set ---------------------------------------------------------------


@dataclass
class NewColumn:
    name: str
    type: str
    not_null: bool = False
    default: str = ""
    identity: bool = False
    comment: str = ""


@dataclass
class ColumnEdit:
    """Changes to an existing column. None leaves that part alone."""

    name: str | None = None
    type: str | None = None
    using: str = ""
    not_null: bool | None = None
    default: str | None = None  # "" drops it
    comment: str | None = None

    def __bool__(self) -> bool:
        return any(getattr(self, f) is not None for f in EDIT_FIELDS)


EDIT_FIELDS = ("name", "type", "not_null", "default", "comment")


@dataclass
class NewIndex:
    name: str
    columns: str
    unique: bool = False
    method: str = "btree"
    where: str = ""


@dataclass
class NewConstraint:
    kind: str  # primary, unique, foreign or check
    name: str = ""
    # The columns, or a check's condition.
    body: str = ""
    # A foreign key's target, "public.orgs (id)".
    references: str = ""
    on_delete: str = ""


@dataclass
class Drop:
    kind: str  # column, index or constraint
    name: str
    cascade: bool = False


@dataclass
class Changes:
    name: str | None = None
    comment: str | None = None
    columns: dict[str, ColumnEdit] = field(default_factory=dict)
    add_columns: list[NewColumn] = field(default_factory=list)
    add_indexes: list[NewIndex] = field(default_factory=list)
    add_constraints: list[NewConstraint] = field(default_factory=list)
    drops: list[Drop] = field(default_factory=list)

    def __len__(self) -> int:
        return (
            (self.name is not None)
            + (self.comment is not None)
            + len(self.columns)
            + len(self.add_columns)
            + len(self.add_indexes)
            + len(self.add_constraints)
            + len(self.drops)
        )

    def dropped(self, kind: str, name: str) -> Drop | None:
        return next((d for d in self.drops if d.kind == kind and d.name == name), None)

    def to_json(self) -> str:
        if not len(self):
            return ""
        return json.dumps(dataclasses.asdict(self), separators=(",", ":"), ensure_ascii=False)

    @classmethod
    def from_json(cls, text: str) -> Changes:
        if not text.strip():
            return cls()
        try:
            data = json.loads(text)
        except ValueError:
            raise StructureError(UNREADABLE) from None
        if not isinstance(data, dict):
            raise StructureError(UNREADABLE)
        edits = data.get("columns", {})
        if not isinstance(edits, dict):
            raise StructureError(UNREADABLE)
        changes = cls(
            name=_typed(data.get("name"), str, optional=True),
            comment=_typed(data.get("comment"), str, optional=True),
            columns={k: _load(ColumnEdit, v) for k, v in edits.items()},
            add_columns=_load_list(NewColumn, data.get("add_columns")),
            add_indexes=_load_list(NewIndex, data.get("add_indexes")),
            add_constraints=_load_list(NewConstraint, data.get("add_constraints")),
            drops=_load_list(Drop, data.get("drops")),
        )
        if len(changes) > MAX_CHANGES:
            raise StructureError(f"Apply at most {MAX_CHANGES} changes at a time.")
        return changes


def _typed(value, kind: type, *, optional: bool = False):
    if (value is None and optional) or type(value) is kind:
        return value
    raise StructureError(UNREADABLE)


def _load(cls, data):
    if not isinstance(data, dict):
        raise StructureError(UNREADABLE)
    values = {}
    for f in dataclasses.fields(cls):
        if f.name in data:
            # Annotations are strings here: "str", "bool | None"...
            kind = bool if f.type.startswith("bool") else str
            values[f.name] = _typed(data[f.name], kind, optional=f.type.endswith("None"))
    try:
        return cls(**values)
    except TypeError:
        raise StructureError(UNREADABLE) from None


def _load_list(cls, data) -> list:
    if data is None:
        return []
    if not isinstance(data, list):
        raise StructureError(UNREADABLE)
    return [_load(cls, item) for item in data]


# --- Planning -----------------------------------------------------------------------

_id = sql.Identifier


def _piece(text: str, *, commas: bool = False) -> sql.SQL:
    """User-typed SQL, checked again: it has been through the browser."""
    checked = fragment(text, commas=commas)
    if not checked:
        raise StructureError("Part of a change is empty.")
    return sql.SQL(checked)


def _column_sql(col: NewColumn) -> sql.Composable:
    parts: list[sql.Composable] = [_id(check_name(col.name)), _piece(col.type)]
    if col.identity:
        parts.append(sql.SQL("GENERATED BY DEFAULT AS IDENTITY"))
    elif col.default:
        parts.append(sql.SQL("DEFAULT {}").format(_piece(col.default)))
    if col.not_null and not col.identity:
        parts.append(sql.SQL("NOT NULL"))
    return sql.SQL(" ").join(parts)


def _comment_sql(what: str, name: sql.Composable, text: str) -> sql.Composable:
    value = sql.Literal(text) if text else sql.SQL("NULL")
    return sql.SQL("COMMENT ON {} {} IS {};").format(sql.SQL(what), name, value)


def _constraint_sql(con: NewConstraint) -> sql.Composable:
    head = sql.SQL("CONSTRAINT {} ").format(_id(check_name(con.name))) if con.name else sql.SQL("")
    match con.kind:
        case "primary":
            body = sql.SQL("PRIMARY KEY ({})").format(_piece(con.body, commas=True))
        case "unique":
            body = sql.SQL("UNIQUE ({})").format(_piece(con.body, commas=True))
        case "check":
            body = sql.SQL("CHECK ({})").format(_piece(con.body))
        case "foreign":
            body = sql.SQL("FOREIGN KEY ({}) REFERENCES {}").format(
                _piece(con.body, commas=True), _piece(con.references)
            )
            if con.on_delete:
                if con.on_delete not in ON_DELETE:
                    raise StructureError(UNREADABLE)
                body += sql.SQL(" ON DELETE " + con.on_delete)
        case _:
            raise StructureError(UNREADABLE)
    return head + body


def _cascade(drop: Drop) -> sql.SQL:
    return sql.SQL(" CASCADE" if drop.cascade else "")


def plan(structure: Structure, changes: Changes) -> list[sql.Composable]:
    """The statements that make ``changes``, in an order that works: drops,
    renames, column changes, new columns, constraints, indexes, comments, and
    the table's own name last."""
    if structure.not_editable_reason:
        raise StructureError(structure.not_editable_reason)
    rel = structure.rel
    table = _id(rel.schema, rel.name)
    out: list[sql.Composable] = []

    def alter(action: sql.Composable) -> None:
        out.append(sql.SQL("ALTER TABLE {} {};").format(table, action))

    order = {"constraint": 0, "index": 1, "column": 2}
    if any(d.kind not in order for d in changes.drops):
        raise StructureError(UNREADABLE)
    for drop in sorted(changes.drops, key=lambda d: order[d.kind]):
        found = {
            "constraint": structure.constraint,
            "index": structure.index,
            "column": rel.column,
        }[drop.kind](drop.name)
        if found is None:
            raise StructureError(f"The {drop.kind} {drop.name} no longer exists.")
        if drop.kind == "index":
            out.append(
                sql.SQL("DROP INDEX {}{};").format(_id(rel.schema, drop.name), _cascade(drop))
            )
        else:
            alter(
                sql.SQL("DROP {} {}{}").format(
                    sql.SQL(drop.kind.upper()), _id(drop.name), _cascade(drop)
                )
            )

    edits = []
    for original, edit in changes.columns.items():
        col = rel.column(original)
        if col is None or changes.dropped("column", original):
            raise StructureError(f"The column {original} no longer exists.")
        edits.append((col, edit, edit.name if edit.name is not None else original))
    edits.sort(key=lambda item: item[0].attnum)

    for col, edit, name in edits:
        if edit.name is not None:
            alter(sql.SQL("RENAME COLUMN {} TO {}").format(_id(col.name), _id(check_name(name))))
    for col, edit, name in edits:
        column = sql.SQL("ALTER COLUMN {} ").format(_id(name))
        if col.generated and (edit.type is not None or edit.default is not None):
            raise StructureError(f"{col.name} is a generated column, so only its name can change.")
        if col.identity and (edit.default is not None or edit.not_null is not None):
            raise StructureError(f"{col.name} numbers itself, so it can't have a default or NULLs.")
        # A default of the old type can stop the type changing.
        replaced = edit.default is not None and col.default is not None
        if replaced and (edit.type is not None or not edit.default):
            alter(column + sql.SQL("DROP DEFAULT"))
        if edit.type is not None:
            action = sql.SQL("TYPE {}").format(_piece(edit.type))
            if edit.using:
                action += sql.SQL(" USING {}").format(_piece(edit.using))
            alter(column + action)
        if edit.default:
            alter(column + sql.SQL("SET DEFAULT {}").format(_piece(edit.default)))
        if edit.not_null is not None:
            alter(column + sql.SQL("SET NOT NULL" if edit.not_null else "DROP NOT NULL"))

    for new in changes.add_columns:
        alter(sql.SQL("ADD COLUMN {}").format(_column_sql(new)))
    for con in changes.add_constraints:
        alter(sql.SQL("ADD {}").format(_constraint_sql(con)))
    for index in changes.add_indexes:
        if index.method not in INDEX_METHODS:
            raise StructureError(UNREADABLE)
        out.append(
            sql.SQL("CREATE {}INDEX {}ON {} USING {} ({}){};").format(
                sql.SQL("UNIQUE " if index.unique else ""),
                _id(check_name(index.name)) + sql.SQL(" ") if index.name else sql.SQL(""),
                table,
                sql.SQL(index.method),
                _piece(index.columns, commas=True),
                sql.SQL(" WHERE {}").format(_piece(index.where)) if index.where else sql.SQL(""),
            )
        )

    if changes.comment is not None:
        out.append(_comment_sql("TABLE", table, changes.comment))
    for _, edit, name in edits:
        if edit.comment is not None:
            out.append(_comment_sql("COLUMN", _id(rel.schema, rel.name, name), edit.comment))
    for new in changes.add_columns:
        if new.comment:
            out.append(_comment_sql("COLUMN", _id(rel.schema, rel.name, new.name), new.comment))
    if changes.name is not None:
        alter(sql.SQL("RENAME TO {}").format(_id(check_name(changes.name))))
    return out


def plan_create(
    schema: str, name: str, columns: list[NewColumn], primary_key: list[str], comment: str = ""
) -> list[sql.Composable]:
    """The statements for a new table."""
    check_name(name)
    names = [c.name for c in columns]
    for n in names:
        if names.count(n) > 1:
            raise StructureError(f"Two columns are called {n}.")
    lines = [_column_sql(c) for c in columns]
    if primary_key:
        lines.append(
            sql.SQL("PRIMARY KEY ({})").format(sql.SQL(", ").join(_id(c) for c in primary_key))
        )
    body = sql.SQL(",\n").join(sql.SQL("    {}").format(line) for line in lines)
    table = _id(schema, name)
    out: list[sql.Composable] = [
        sql.SQL("CREATE TABLE {} (\n{}\n);").format(table, body)
        if lines
        else sql.SQL("CREATE TABLE {} ();").format(table)
    ]
    if comment:
        out.append(_comment_sql("TABLE", table, comment))
    for col in columns:
        if col.comment:
            out.append(_comment_sql("COLUMN", _id(schema, name, col.name), col.comment))
    return out


def plan_drop(structure: Structure, *, cascade: bool = False) -> list[sql.Composable]:
    if structure.not_editable_reason:
        raise StructureError(structure.not_editable_reason)
    return [
        sql.SQL("DROP TABLE {}{};").format(
            _id(structure.rel.schema, structure.rel.name), sql.SQL(" CASCADE" if cascade else "")
        )
    ]


def texts(conn: psycopg.AsyncConnection, statements: list[sql.Composable]) -> list[str]:
    """The statements as they are shown, and as they run."""
    return [s.as_string(conn) for s in statements]


def digest(statements: list[str]) -> str:
    return hashlib.sha256(json.dumps(statements).encode()).hexdigest()[:32]


# --- Applying -------------------------------------------------------------------------


class StatementFailed(Exception):
    """Postgres refused one of the statements; nothing was changed."""

    def __init__(self, error: psycopg.Error, index: int):
        super().__init__(str(error))
        self.error = error
        self.index = index

    @property
    def needs_cascade(self) -> bool:
        return isinstance(self.error, psycopg.errors.DependentObjectsStillExist)


async def apply(conn: psycopg.AsyncConnection, statements: list[str]) -> None:
    """Run the reviewed statements in one transaction: all of them or none.

    The caller must have checked that the profile isn't read-only; Postgres
    refuses it there too (``default_transaction_read_only``).
    """
    async with conn.transaction():
        # Changing a table needs it to itself, and everyone else queues behind
        # the wait. Give up quickly rather than block a busy table.
        await conn.execute(
            sql.SQL("SET LOCAL lock_timeout = {}").format(sql.Literal(LOCK_TIMEOUT)), []
        )
        for index, text in enumerate(statements):
            try:
                # binary=True forces the extended protocol: one command only.
                await conn.execute(user_sql(text), [], prepare=False, binary=True)
            except psycopg.Error as exc:
                raise StatementFailed(exc, index) from exc
