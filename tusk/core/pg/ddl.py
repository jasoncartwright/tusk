"""How a table is built, and the SQL that would create an object again.

:func:`get_structure` reads what the structure page shows beyond the columns
in ``catalog.Relation``: indexes, constraints and who may change the table.

:func:`relation_ddl` and :func:`object_ddl` write out ``CREATE`` statements
for the DDL page. Postgres has no function for a table's own definition, so it
is put together here from the catalog and the ``pg_get_*def`` functions. The
text is for reading and copying; Tusk never runs it. It leaves out owners,
privileges and row security policies.
"""

from __future__ import annotations

from dataclasses import dataclass

import psycopg
from psycopg import sql

from . import catalog
from .browse import read_only
from .catalog import ForeignKey, Relation

CONSTRAINT_KINDS = {
    "p": "Primary key",
    "u": "Unique",
    "f": "Foreign key",
    "c": "Check",
    "x": "Exclusion",
    "t": "Trigger",
}


@dataclass(frozen=True)
class Index:
    name: str
    definition: str
    method: str
    unique: bool
    # Made by a constraint, so it goes when the constraint does.
    from_constraint: bool
    # False while a concurrent build runs, or after one failed.
    valid: bool
    # Follows the parent table's index.
    inherited: bool

    @property
    def summary(self) -> str:
        """The definition from the method on: ``btree (id) WHERE ...``."""
        _, sep, rest = self.definition.partition(" USING ")
        return rest if sep else self.definition


@dataclass(frozen=True)
class Constraint:
    name: str
    kind: str
    definition: str
    inherited: bool

    @property
    def kind_label(self) -> str:
        return CONSTRAINT_KINDS.get(self.kind, self.kind)


@dataclass(frozen=True)
class Structure:
    rel: Relation
    indexes: tuple[Index, ...]
    constraints: tuple[Constraint, ...]
    foreign_keys: tuple[ForeignKey, ...]
    referenced_by: tuple[ForeignKey, ...]
    # Columns that come from a parent table.
    inherited: frozenset[str]
    is_owner: bool

    @property
    def not_editable_reason(self) -> str:
        if self.rel.kind not in ("r", "p"):
            return f"The structure of a {self.rel.kind_label} can only be viewed here."
        if self.rel.schema in catalog.SYSTEM_SCHEMAS:
            return "This table belongs to Postgres itself, so its structure can't be changed."
        if not self.is_owner:
            return "Only the table's owner can change its structure."
        return ""

    def index(self, name: str) -> Index | None:
        return next((i for i in self.indexes if i.name == name), None)

    def constraint(self, name: str) -> Constraint | None:
        return next((c for c in self.constraints if c.name == name), None)


async def _indexes(conn: psycopg.AsyncConnection, oid: int) -> tuple[Index, ...]:
    cur = await conn.execute(
        """
        SELECT ic.relname, pg_get_indexdef(i.indexrelid), am.amname, i.indisunique,
               EXISTS (SELECT 1 FROM pg_constraint c
                       WHERE c.conindid = i.indexrelid AND c.conrelid = i.indrelid
                         AND c.contype IN ('p', 'u', 'x')),
               i.indisvalid, ic.relispartition
        FROM pg_index i
        JOIN pg_class ic ON ic.oid = i.indexrelid
        JOIN pg_am am ON am.oid = ic.relam
        WHERE i.indrelid = %s
        ORDER BY i.indisprimary DESC, ic.relname
        """,
        [oid],
    )
    return tuple(Index(*row) for row in await cur.fetchall())


async def _constraints(conn: psycopg.AsyncConnection, oid: int) -> tuple[Constraint, ...]:
    # Postgres 18 also lists NOT NULL ('n') here; the columns show those. A
    # key to a partitioned table has an extra row per partition.
    cur = await conn.execute(
        """
        SELECT c.conname, c.contype::text, pg_get_constraintdef(c.oid, true),
               c.coninhcount > 0 OR c.conparentid <> 0
        FROM pg_constraint c
        WHERE c.conrelid = %s AND c.contype <> 'n'
          AND NOT EXISTS (SELECT 1 FROM pg_constraint p
                          WHERE p.oid = c.conparentid AND p.conrelid = c.conrelid)
        ORDER BY array_position('{p,u,f,c,x}'::text[], c.contype::text), c.conname
        """,
        [oid],
    )
    return tuple(Constraint(*row) for row in await cur.fetchall())


async def get_structure(conn: psycopg.AsyncConnection, rel: Relation) -> Structure:
    cur = await conn.execute(
        """
        SELECT pg_has_role(c.relowner, 'USAGE'),
               ARRAY(SELECT a.attname::text FROM pg_attribute a
                     WHERE a.attrelid = c.oid AND a.attnum > 0 AND a.attinhcount > 0)
        FROM pg_class c WHERE c.oid = %s
        """,
        [rel.oid],
    )
    row = await cur.fetchone()
    is_owner, inherited = row if row else (False, [])
    return Structure(
        rel=rel,
        indexes=await _indexes(conn, rel.oid),
        constraints=await _constraints(conn, rel.oid),
        foreign_keys=tuple(await catalog.foreign_keys(conn, rel.oid)),
        referenced_by=tuple(await catalog.referencing_keys(conn, rel.oid)),
        inherited=frozenset(inherited),
        is_owner=is_owner,
    )


async def type_names(conn: psycopg.AsyncConnection) -> list[str]:
    """Types to suggest for a column: the everyday ones, then this database's own."""
    cur = await conn.execute(
        """
        SELECT format_type(t.oid, NULL)
        FROM pg_type t
        JOIN pg_namespace n ON n.oid = t.typnamespace
        WHERE t.typtype IN ('e', 'd') AND NOT n.nspname = ANY(%s)
        ORDER BY 1 LIMIT 200
        """,
        [list(catalog.SYSTEM_SCHEMAS)],
    )
    return [*COMMON_TYPES, *(r[0] for r in await cur.fetchall())]


COMMON_TYPES = (
    "text",
    "integer",
    "bigint",
    "boolean",
    "numeric(12,2)",
    "timestamptz",
    "date",
    "uuid",
    "jsonb",
    "double precision",
    "varchar(255)",
    "time",
    "interval",
    "bytea",
    "text[]",
    "inet",
)


async def key_targets(conn: psycopg.AsyncConnection) -> list[str]:
    """What a new foreign key can point at, written as SQL: ``public.orgs (id)``."""
    cur = await conn.execute(
        """
        SELECT format('%%I.%%I (%%s)', n.nspname, t.relname,
                      (SELECT string_agg(quote_ident(a.attname), ', ' ORDER BY k.ord)
                       FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
                       JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum))
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE c.contype IN ('p', 'u') AND NOT t.relispartition AND NOT n.nspname = ANY(%s)
        ORDER BY n.nspname, t.relname, c.contype LIMIT 1000
        """,
        [list(catalog.SYSTEM_SCHEMAS)],
    )
    return [r[0] for r in await cur.fetchall()]


async def quoted_names(conn: psycopg.AsyncConnection, names: list[str]) -> list[str]:
    """Names as they'd be typed in SQL, quoted only where needed."""
    cur = await conn.execute(
        "SELECT quote_ident(n) FROM unnest(%s::text[]) WITH ORDINALITY AS u(n, ord) ORDER BY ord",
        [names],
    )
    return [r[0] for r in await cur.fetchall()]


# --- DDL text ----------------------------------------------------------------------

_id = sql.Identifier


def _comment(what: str, name: sql.Composable, text: str) -> sql.Composable:
    return sql.SQL("COMMENT ON {} {} IS {};").format(sql.SQL(what), name, sql.Literal(text))


def _options(options: list[str] | None) -> sql.Composable:
    """``WITH (fillfactor='70')`` from a reloptions array."""
    if not options:
        return sql.SQL("")
    pairs = [o.partition("=") for o in options]
    return sql.SQL(" WITH ({})").format(
        sql.SQL(", ").join(sql.SQL("{}={}").format(sql.SQL(k), sql.Literal(v)) for k, _, v in pairs)
    )


async def relation_ddl(conn: psycopg.AsyncConnection, schema: str, name: str) -> str | None:
    """The statements that would create a table, view or foreign table."""
    async with read_only(conn):
        # With an empty path every name in the definitions is qualified.
        await conn.execute("SET LOCAL search_path = ''")
        rel = await catalog.get_relation(conn, schema, name)
        if rel is None:
            return None
        if rel.kind in ("v", "m"):
            parts = await _view_parts(conn, rel)
        else:
            parts = await _table_parts(conn, rel)
        full = _id(rel.schema, rel.name)
        kind = {"v": "VIEW", "m": "MATERIALIZED VIEW", "f": "FOREIGN TABLE"}.get(rel.kind, "TABLE")
        if rel.comment:
            parts.append(_comment(kind, full, rel.comment))
        parts += [
            _comment("COLUMN", _id(rel.schema, rel.name, c.name), c.comment)
            for c in rel.columns
            if c.comment
        ]
        return _join(conn, parts)


def _join(conn, parts: list[sql.Composable]) -> str:
    return "\n\n".join(p.as_string(conn) for p in parts) + "\n"


async def _view_parts(conn, rel: Relation) -> list[sql.Composable]:
    cur = await conn.execute(
        "SELECT pg_get_viewdef(c.oid, true), c.reloptions FROM pg_class c WHERE c.oid = %s",
        [rel.oid],
    )
    body, options = await cur.fetchone()
    parts = [
        sql.SQL("CREATE {} {}{} AS\n{}").format(
            sql.SQL("VIEW" if rel.kind == "v" else "MATERIALIZED VIEW"),
            _id(rel.schema, rel.name),
            _options(options),
            sql.SQL(body),
        )
    ]
    parts += [sql.SQL(i.definition + ";") for i in await _indexes(conn, rel.oid)]
    return parts


async def _table_parts(conn, rel: Relation) -> list[sql.Composable]:
    full = _id(rel.schema, rel.name)
    cur = await conn.execute(
        """
        SELECT c.relpersistence::text, c.relispartition, c.reloptions,
               pg_get_expr(c.relpartbound, c.oid), pg_get_partkeydef(c.oid),
               ARRAY(SELECT format('%%I.%%I', n.nspname, p.relname)
                     FROM pg_inherits i JOIN pg_class p ON p.oid = i.inhparent
                     JOIN pg_namespace n ON n.oid = p.relnamespace
                     WHERE i.inhrelid = c.oid ORDER BY i.inhseqno),
               (SELECT s.srvname::text FROM pg_foreign_table f
                JOIN pg_foreign_server s ON s.oid = f.ftserver WHERE f.ftrelid = c.oid),
               (SELECT array_agg(o.option_name || '=' || o.option_value)
                FROM pg_foreign_table f, pg_options_to_table(f.ftoptions) o
                WHERE f.ftrelid = c.oid)
        FROM pg_class c WHERE c.oid = %s
        """,
        [rel.oid],
    )
    (
        persistence,
        is_partition,
        options,
        bound,
        partition_key,
        parents,
        server,
        server_options,
    ) = await cur.fetchone()
    cur = await conn.execute(
        """
        SELECT a.attname, cn.nspname, co.collname, a.attislocal
        FROM pg_attribute a
        JOIN pg_type t ON t.oid = a.atttypid
        LEFT JOIN pg_collation co ON co.oid = a.attcollation AND a.attcollation <> t.typcollation
        LEFT JOIN pg_namespace cn ON cn.oid = co.collnamespace
        WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
        """,
        [rel.oid],
    )
    details = {
        name: (schema, collation, local) for name, schema, collation, local in await cur.fetchall()
    }
    constraints = await _constraints(conn, rel.oid)

    # A serial column's sequence has to exist before the table's default.
    cur = await conn.execute(
        """
        SELECT n.nspname, s.relname, format_type(q.seqtypid, NULL), a.attname
        FROM pg_depend d
        JOIN pg_class s ON s.oid = d.objid AND s.relkind = 'S'
        JOIN pg_namespace n ON n.oid = s.relnamespace
        JOIN pg_sequence q ON q.seqrelid = s.oid
        JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
        WHERE d.classid = 'pg_class'::regclass AND d.refclassid = 'pg_class'::regclass
          AND d.refobjid = %s AND d.deptype = 'a'
        ORDER BY 1, 2
        """,
        [rel.oid],
    )
    sequences = await cur.fetchall()
    parts: list[sql.Composable] = [
        sql.SQL("CREATE SEQUENCE {} AS {};").format(_id(schema, seq), sql.SQL(type_))
        for schema, seq, type_, _ in sequences
    ]

    lines: list[sql.Composable] = []
    if not is_partition:
        for col in rel.columns:
            collation_schema, collation, local = details[col.name]
            if not local:
                continue  # comes from INHERITS
            line = [_id(col.name), sql.SQL(col.type)]
            if collation:
                line.append(sql.SQL("COLLATE {}").format(_id(collation_schema, collation)))
            line.append(_column_value(col))
            if col.not_null:
                line.append(sql.SQL("NOT NULL"))
            lines.append(sql.SQL(" ").join(p for p in line if p.as_string(conn)))
    lines += [
        sql.SQL("CONSTRAINT {} {}").format(_id(c.name), sql.SQL(c.definition))
        for c in constraints
        if not c.inherited and c.kind != "t"
    ]
    body = sql.SQL(",\n").join(sql.SQL("    {}").format(line) for line in lines)
    what = {"u": "UNLOGGED TABLE", "t": "TEMPORARY TABLE"}.get(persistence, "TABLE")
    if rel.kind == "f":
        what = "FOREIGN TABLE"
    head = sql.SQL("CREATE {} {}").format(sql.SQL(what), full)
    if is_partition:
        head += sql.SQL(" PARTITION OF {}").format(sql.SQL(parents[0]))
        if lines:
            head += sql.SQL(" (\n{}\n)").format(body)
        head += sql.SQL(" " + bound)
    else:
        head += sql.SQL(" (\n{}\n)").format(body) if lines else sql.SQL(" ()")
        if parents:
            head += sql.SQL(" INHERITS ({})").format(sql.SQL(", ".join(parents)))
    if partition_key:
        head += sql.SQL(" PARTITION BY {}").format(sql.SQL(partition_key))
    if server:
        head += sql.SQL(" SERVER {}").format(_id(server))
        if server_options:
            pairs = [o.partition("=") for o in server_options]
            head += sql.SQL(" OPTIONS ({})").format(
                sql.SQL(", ").join(
                    sql.SQL("{} {}").format(_id(k), sql.Literal(v)) for k, _, v in pairs
                )
            )
    head += _options(options) + sql.SQL(";")
    parts.append(head)

    parts += [
        sql.SQL("ALTER SEQUENCE {} OWNED BY {};").format(
            _id(schema, seq), _id(rel.schema, rel.name, column)
        )
        for schema, seq, _, column in sequences
    ]
    parts += [
        sql.SQL(i.definition + ";")
        for i in await _indexes(conn, rel.oid)
        if not i.from_constraint and not i.inherited
    ]
    cur = await conn.execute(
        """
        SELECT pg_get_triggerdef(t.oid, true) FROM pg_trigger t
        WHERE t.tgrelid = %s AND NOT t.tgisinternal AND t.tgparentid = 0 ORDER BY t.tgname
        """,
        [rel.oid],
    )
    parts += [sql.SQL(r[0] + ";") for r in await cur.fetchall()]
    return parts


def _column_value(col: catalog.Column) -> sql.Composable:
    if col.generated:
        return sql.SQL("GENERATED ALWAYS AS ({}) {}").format(
            sql.SQL(col.default or ""),
            sql.SQL("VIRTUAL" if col.generated == "v" else "STORED"),
        )
    if col.identity:
        return sql.SQL("GENERATED {} AS IDENTITY").format(
            sql.SQL("ALWAYS" if col.identity == "a" else "BY DEFAULT")
        )
    if col.default is not None:
        return sql.SQL("DEFAULT {}").format(sql.SQL(col.default))
    return sql.SQL("")


# Sidebar objects other than relations that have a DDL page.
DDL_KINDS = ("function", "procedure", "window", "enum", "domain", "composite", "S")


async def object_ddl(
    conn: psycopg.AsyncConnection, kind: str, schema: str, name: str, arguments: str = ""
) -> str | None:
    """The statement that would create a function, type or sequence, or None."""
    if kind not in DDL_KINDS:
        return None
    # Overloads are told apart by their arguments as the sidebar lists them,
    # which depends on the search path, so look the function up first.
    oid = None
    if kind in ("function", "procedure", "window"):
        cur = await conn.execute(
            """
            SELECT p.oid FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = %s AND p.proname = %s AND p.prokind <> 'a'
              AND pg_get_function_identity_arguments(p.oid) = %s
            """,
            [schema, name, arguments],
        )
        row = await cur.fetchone()
        if row is None:
            return None
        oid = row[0]
    async with read_only(conn):
        await conn.execute("SET LOCAL search_path = ''")
        if oid is not None:
            cur = await conn.execute("SELECT pg_get_functiondef(%s)", [oid])
            row = await cur.fetchone()
            return row[0].rstrip() + ";\n" if row and row[0] else None
        full = _id(schema, name)
        if kind == "S":
            statement = await _sequence_ddl(conn, full, schema, name)
        else:
            statement = await _type_ddl(conn, full, kind, schema, name)
        return _join(conn, [statement]) if statement else None


async def _sequence_ddl(conn, full, schema, name) -> sql.Composable | None:
    cur = await conn.execute(
        """
        SELECT format_type(q.seqtypid, NULL), q.seqincrement, q.seqmin, q.seqmax,
               q.seqstart, q.seqcache, q.seqcycle
        FROM pg_sequence q
        JOIN pg_class c ON c.oid = q.seqrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = %s AND c.relname = %s
        """,
        [schema, name],
    )
    row = await cur.fetchone()
    if row is None:
        return None
    type_, increment, low, high, start, cache, cycle = row
    return sql.SQL(
        "CREATE SEQUENCE {} AS {}\n    INCREMENT BY {} MINVALUE {} MAXVALUE {}"
        "\n    START WITH {} CACHE {}{};"
    ).format(
        full,
        sql.SQL(type_),
        *(sql.Literal(v) for v in (increment, low, high, start, cache)),
        sql.SQL(" CYCLE" if cycle else ""),
    )


async def _type_ddl(conn, full, kind, schema, name) -> sql.Composable | None:
    cur = await conn.execute(
        """
        SELECT t.oid, t.typrelid, format_type(t.typbasetype, t.typtypmod), t.typnotnull,
               t.typdefault
        FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
        WHERE n.nspname = %s AND t.typname = %s
          AND t.typtype = CASE %s WHEN 'enum' THEN 'e' WHEN 'domain' THEN 'd' ELSE 'c' END
        """,
        [schema, name, kind],
    )
    row = await cur.fetchone()
    if row is None:
        return None
    oid, relid, base, not_null, default = row
    if kind == "enum":
        cur = await conn.execute(
            "SELECT enumlabel::text FROM pg_enum WHERE enumtypid = %s ORDER BY enumsortorder",
            [oid],
        )
        labels = [sql.SQL("    {}").format(sql.Literal(r[0])) for r in await cur.fetchall()]
        return sql.SQL("CREATE TYPE {} AS ENUM (\n{}\n);").format(full, sql.SQL(",\n").join(labels))
    if kind == "composite":
        cur = await conn.execute(
            """
            SELECT attname, format_type(atttypid, atttypmod) FROM pg_attribute
            WHERE attrelid = %s AND attnum > 0 AND NOT attisdropped ORDER BY attnum
            """,
            [relid],
        )
        fields = [sql.SQL("    {} {}").format(_id(n), sql.SQL(t)) for n, t in await cur.fetchall()]
        return sql.SQL("CREATE TYPE {} AS (\n{}\n);").format(full, sql.SQL(",\n").join(fields))
    cur = await conn.execute(
        """
        SELECT conname, pg_get_constraintdef(oid, true) FROM pg_constraint
        WHERE contypid = %s AND contype = 'c' ORDER BY conname
        """,
        [oid],
    )
    statement = sql.SQL("CREATE DOMAIN {} AS {}").format(full, sql.SQL(base))
    if default is not None:
        statement += sql.SQL("\n    DEFAULT {}").format(sql.SQL(default))
    if not_null:
        statement += sql.SQL("\n    NOT NULL")
    for conname, definition in await cur.fetchall():
        statement += sql.SQL("\n    CONSTRAINT {} {}").format(_id(conname), sql.SQL(definition))
    return statement + sql.SQL(";")
