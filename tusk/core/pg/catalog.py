"""Read-only introspection of a target server, straight from ``pg_catalog``.

Every query here is a fixed SQL string with ``%s`` placeholders for names;
nothing is ever formatted into SQL text. The functions take an open psycopg
connection and return plain dataclasses that templates can render.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import psycopg

SYSTEM_SCHEMAS = ("pg_catalog", "information_schema")

# relkind codes for things that hold rows the browser can show.
BROWSABLE_KINDS = ("r", "p", "v", "m", "f")

KIND_LABELS = {
    "r": "table",
    "p": "partitioned table",
    "v": "view",
    "m": "materialised view",
    "f": "foreign table",
    "S": "sequence",
    "function": "function",
    "procedure": "procedure",
    "aggregate": "aggregate",
    "window": "window function",
    "enum": "enum type",
    "composite": "composite type",
    "domain": "domain",
    "range": "range type",
}

# Sidebar groups, in display order: (group id, heading, kinds in the group).
GROUPS = (
    ("tables", "Tables", ("r", "p", "f")),
    ("views", "Views", ("v",)),
    ("matviews", "Materialised views", ("m",)),
    ("sequences", "Sequences", ("S",)),
    ("functions", "Functions", ("function", "procedure", "aggregate", "window")),
    ("types", "Types", ("enum", "composite", "domain", "range")),
)


@dataclass(frozen=True)
class Database:
    name: str
    is_current: bool


@dataclass(frozen=True)
class Schema:
    name: str
    is_system: bool
    comment: str | None = None


@dataclass(frozen=True)
class DbObject:
    schema: str
    name: str
    kind: str
    # Function identity arguments, so overloads are told apart.
    arguments: str = ""
    estimate: int | None = None

    @property
    def kind_label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)

    @property
    def browsable(self) -> bool:
        return self.kind in BROWSABLE_KINDS

    @property
    def has_ddl(self) -> bool:
        """Has a page showing its CREATE statement (see ddl.DDL_KINDS)."""
        return not self.browsable and self.kind not in ("aggregate", "range")


@dataclass(frozen=True)
class ObjectGroup:
    id: str
    heading: str
    objects: list[DbObject] = field(default_factory=list)


@dataclass(frozen=True)
class Column:
    attnum: int
    name: str
    type: str
    not_null: bool
    category: str
    default: str | None
    comment: str | None
    is_pk: bool = False
    # 's' for a stored generated column, '' otherwise.
    generated: str = ""
    # 'a' (GENERATED ALWAYS AS IDENTITY), 'd' (BY DEFAULT) or ''.
    identity: str = ""
    # Labels of an enum type, in order; empty for other types.
    enum_values: tuple[str, ...] = ()

    @property
    def is_bool(self) -> bool:
        return self.type == "boolean"

    @property
    def is_date(self) -> bool:
        return self.type == "date"

    @property
    def is_array(self) -> bool:
        return self.category == "A"

    @property
    def editable(self) -> bool:
        """Whether a row edit can set this column. Generated columns and
        GENERATED ALWAYS identity columns only take their default."""
        return not self.generated and self.identity != "a"

    @property
    def has_default(self) -> bool:
        return self.default is not None or bool(self.identity) or bool(self.generated)

    @property
    def is_numeric(self) -> bool:
        return self.category == "N"

    @property
    def is_json(self) -> bool:
        return self.type in ("json", "jsonb")

    @property
    def is_bytea(self) -> bool:
        return self.type == "bytea"


@dataclass(frozen=True)
class Relation:
    oid: int
    schema: str
    name: str
    kind: str
    estimate: int | None
    columns: tuple[Column, ...]
    primary_key: tuple[str, ...]
    comment: str | None

    @property
    def kind_label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns)

    def column(self, name: str) -> Column | None:
        return next((c for c in self.columns if c.name == name), None)

    @property
    def identity(self) -> str:
        """How a single row is found again: by primary key, by ctid, or by
        its position in the current sort (views and keyless partitions)."""
        if self.primary_key:
            return "pk"
        if self.kind in ("r", "m"):
            return "ctid"
        return "offset"

    @property
    def editable(self) -> bool:
        """Rows can be edited in place: a table with a primary key.

        Without one there is no stable way to point at a row (``ctid``
        changes on every update and after VACUUM FULL), so those tables are
        read-only here; the SQL editor can still change them."""
        return self.kind in ("r", "p") and bool(self.primary_key)

    @property
    def not_editable_reason(self) -> str:
        if self.editable:
            return ""
        if self.kind not in ("r", "p"):
            return f"A {self.kind_label} can't be edited here."
        return "This table has no primary key, so its rows can't be edited here."


async def current_database(conn: psycopg.AsyncConnection) -> str:
    cur = await conn.execute("SELECT current_database()")
    return (await cur.fetchone())[0]


async def list_databases(conn: psycopg.AsyncConnection) -> list[Database]:
    cur = await conn.execute(
        """
        SELECT datname, datname = current_database()
        FROM pg_database
        WHERE datallowconn AND NOT datistemplate
          AND has_database_privilege(oid, 'CONNECT')
        ORDER BY datname
        """
    )
    return [Database(name, current) for name, current in await cur.fetchall()]


async def list_schemas(conn: psycopg.AsyncConnection, *, include_system: bool) -> list[Schema]:
    cur = await conn.execute(
        """
        SELECT n.nspname,
               n.nspname = ANY(%s) AS is_system,
               obj_description(n.oid, 'pg_namespace')
        FROM pg_namespace n
        WHERE n.nspname NOT LIKE 'pg\\_toast%%'
          AND n.nspname NOT LIKE 'pg\\_temp\\_%%'
          AND (%s OR NOT n.nspname = ANY(%s))
        ORDER BY n.nspname = ANY(%s), n.nspname
        """,
        [list(SYSTEM_SCHEMAS), include_system, list(SYSTEM_SCHEMAS), list(SYSTEM_SCHEMAS)],
    )
    return [Schema(name, is_system, comment) for name, is_system, comment in await cur.fetchall()]


async def schema_exists(conn: psycopg.AsyncConnection, schema: str) -> bool:
    cur = await conn.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", [schema])
    return await cur.fetchone() is not None


_OBJECTS_SQL = """
SELECT n.nspname, c.relname,
       c.relkind::text,
       '' AS arguments,
       CASE WHEN c.reltuples < 0 OR c.relkind = 'S' THEN NULL ELSE c.reltuples::bigint END
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
  AND NOT c.relispartition
  AND n.nspname = ANY(%(schemas)s)
  AND (%(q)s = '' OR strpos(lower(c.relname), lower(%(q)s)) > 0)
UNION ALL
SELECT n.nspname, p.proname,
       CASE p.prokind WHEN 'p' THEN 'procedure' WHEN 'a' THEN 'aggregate'
                      WHEN 'w' THEN 'window' ELSE 'function' END,
       pg_get_function_identity_arguments(p.oid),
       NULL
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = ANY(%(schemas)s)
  AND (%(q)s = '' OR strpos(lower(p.proname), lower(%(q)s)) > 0)
  AND NOT EXISTS (
      SELECT 1 FROM pg_depend d
      WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e'
  )
UNION ALL
SELECT n.nspname, t.typname,
       CASE t.typtype WHEN 'e' THEN 'enum' WHEN 'd' THEN 'domain'
                      WHEN 'r' THEN 'range' ELSE 'composite' END,
       '',
       NULL
FROM pg_type t
JOIN pg_namespace n ON n.oid = t.typnamespace
LEFT JOIN pg_class tc ON tc.oid = t.typrelid
WHERE n.nspname = ANY(%(schemas)s)
  AND (t.typtype IN ('e', 'd', 'r') OR (t.typtype = 'c' AND tc.relkind = 'c'))
  AND (%(q)s = '' OR strpos(lower(t.typname), lower(%(q)s)) > 0)
  AND NOT EXISTS (
      SELECT 1 FROM pg_depend d
      WHERE d.classid = 'pg_type'::regclass AND d.objid = t.oid AND d.deptype = 'e'
  )
ORDER BY 1, 2, 4
LIMIT %(limit)s
"""


async def list_objects(
    conn: psycopg.AsyncConnection, schemas: list[str], *, q: str = "", limit: int = 5000
) -> list[DbObject]:
    """Objects in the given schemas, optionally filtered by a name substring.

    Partitions are left out (their parent is listed), and so are functions and
    types that belong to extensions.
    """
    if not schemas:
        return []
    cur = await conn.execute(_OBJECTS_SQL, {"schemas": schemas, "q": q, "limit": limit})
    return [DbObject(*row) for row in await cur.fetchall()]


def group_objects(objects: list[DbObject]) -> list[ObjectGroup]:
    """Split objects into the sidebar groups, dropping empty groups."""
    groups = []
    for group_id, heading, kinds in GROUPS:
        members = [o for o in objects if o.kind in kinds]
        if members:
            groups.append(ObjectGroup(group_id, heading, members))
    return groups


async def get_relation(conn: psycopg.AsyncConnection, schema: str, name: str) -> Relation | None:
    """Describe a table, view, materialised view or foreign table, or None."""
    cur = await conn.execute(
        """
        SELECT c.oid, c.relkind::text,
               CASE
                 WHEN c.relkind = 'p' THEN (
                   SELECT sum(lc.reltuples)::bigint
                   FROM pg_partition_tree(c.oid) pt
                   JOIN pg_class lc ON lc.oid = pt.relid
                   WHERE pt.isleaf AND lc.reltuples >= 0)
                 WHEN c.reltuples < 0 THEN NULL
                 ELSE c.reltuples::bigint
               END,
               obj_description(c.oid, 'pg_class')
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = %s AND c.relname = %s AND c.relkind = ANY(%s)
        """,
        [schema, name, list(BROWSABLE_KINDS)],
    )
    row = await cur.fetchone()
    if row is None:
        return None
    oid, kind, estimate, comment = row

    cur = await conn.execute(
        """
        SELECT a.attname
        FROM pg_index i
        CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord)
        JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
        WHERE i.indrelid = %s AND i.indisprimary
        ORDER BY k.ord
        """,
        [oid],
    )
    primary_key = tuple(r[0] for r in await cur.fetchall())

    cur = await conn.execute(
        """
        SELECT a.attnum, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
               t.typcategory::text, pg_get_expr(d.adbin, d.adrelid),
               col_description(a.attrelid, a.attnum),
               a.attgenerated::text, a.attidentity::text,
               CASE WHEN t.typtype = 'e' THEN ARRAY(
                 SELECT e.enumlabel::text FROM pg_enum e
                 WHERE e.enumtypid = t.oid ORDER BY e.enumsortorder)
               END
        FROM pg_attribute a
        JOIN pg_type t ON t.oid = a.atttypid
        LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY a.attnum
        """,
        [oid],
    )
    columns = tuple(
        Column(
            attnum=attnum,
            name=attname,
            type=type_,
            not_null=not_null,
            category=category,
            default=default,
            comment=col_comment,
            is_pk=attname in primary_key,
            generated=generated or "",
            identity=identity or "",
            enum_values=tuple(enum_values or ()),
        )
        for (
            attnum,
            attname,
            type_,
            not_null,
            category,
            default,
            col_comment,
            generated,
            identity,
            enum_values,
        ) in await cur.fetchall()
    )
    return Relation(
        oid=oid,
        schema=schema,
        name=name,
        kind=kind,
        estimate=estimate,
        columns=columns,
        primary_key=primary_key,
        comment=comment,
    )


@dataclass(frozen=True)
class ForeignKey:
    name: str
    schema: str
    table: str
    columns: tuple[str, ...]
    ref_schema: str
    ref_table: str
    ref_columns: tuple[str, ...]


# A key to or from a partitioned table also has a row per partition. Those
# repeat the key as seen from one side, so they're left out.
_FOREIGN_KEYS_SQL = """
SELECT c.conname, n.nspname, t.relname,
       ARRAY(SELECT a.attname::text
             FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
             JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
             ORDER BY k.ord),
       rn.nspname, rt.relname,
       ARRAY(SELECT a.attname::text
             FROM unnest(c.confkey) WITH ORDINALITY AS k(attnum, ord)
             JOIN pg_attribute a ON a.attrelid = c.confrelid AND a.attnum = k.attnum
             ORDER BY k.ord)
FROM pg_constraint c
JOIN pg_class t ON t.oid = c.conrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
JOIN pg_class rt ON rt.oid = c.confrelid
JOIN pg_namespace rn ON rn.oid = rt.relnamespace
WHERE c.contype = 'f'
  AND ((%(outgoing)s AND c.conrelid = %(oid)s
        AND NOT EXISTS (SELECT 1 FROM pg_constraint p
                        WHERE p.oid = c.conparentid AND p.conrelid = c.conrelid))
    OR (NOT %(outgoing)s AND c.confrelid = %(oid)s
        AND NOT EXISTS (SELECT 1 FROM pg_constraint p
                        WHERE p.oid = c.conparentid AND p.confrelid = c.confrelid)))
ORDER BY n.nspname, t.relname, c.conname
"""


async def _keys(conn: psycopg.AsyncConnection, oid: int, *, outgoing: bool) -> list[ForeignKey]:
    cur = await conn.execute(_FOREIGN_KEYS_SQL, {"oid": oid, "outgoing": outgoing})
    return [
        ForeignKey(name, schema, table, tuple(columns), ref_schema, ref_table, tuple(ref_columns))
        for (
            name,
            schema,
            table,
            columns,
            ref_schema,
            ref_table,
            ref_columns,
        ) in await cur.fetchall()
    ]


async def foreign_keys(conn: psycopg.AsyncConnection, oid: int) -> list[ForeignKey]:
    """The foreign keys a table holds."""
    return await _keys(conn, oid, outgoing=True)


async def referencing_keys(conn: psycopg.AsyncConnection, oid: int) -> list[ForeignKey]:
    """The foreign keys, in any table, that point at this one."""
    return await _keys(conn, oid, outgoing=False)


@dataclass(frozen=True)
class CompletionData:
    """Names for the editor's autocomplete."""

    # {schema: {relation: [column, ...]}}
    schemas: dict[str, dict[str, list[str]]]
    default_schema: str
    functions: list[str]
    truncated: bool


async def completion_data(
    conn: psycopg.AsyncConnection, *, max_relations: int = 3000
) -> CompletionData:
    """Tables, views and their columns in the schemas the user can see, plus
    function names, for the query editor's autocomplete."""
    cur = await conn.execute(
        """
        SELECT n.nspname, c.relname,
               coalesce(array_agg(a.attname ORDER BY a.attnum)
                        FILTER (WHERE a.attnum > 0), '{}')
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_attribute a
               ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
        WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
          AND NOT c.relispartition
          AND NOT n.nspname = ANY(%s)
          AND n.nspname NOT LIKE 'pg\\_%%'
          AND has_schema_privilege(n.oid, 'USAGE')
        GROUP BY n.nspname, c.relname
        ORDER BY n.nspname, c.relname
        LIMIT %s
        """,
        [list(SYSTEM_SCHEMAS), max_relations + 1],
    )
    rows = await cur.fetchall()
    truncated = len(rows) > max_relations
    schemas: dict[str, dict[str, list[str]]] = {}
    for schema, rel, cols in rows[:max_relations]:
        schemas.setdefault(schema, {})[rel] = list(cols)
    cur = await conn.execute(
        """
        SELECT DISTINCT p.proname
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE NOT n.nspname = ANY(%s) AND n.nspname NOT LIKE 'pg\\_%%'
        ORDER BY 1
        LIMIT 2000
        """,
        [list(SYSTEM_SCHEMAS)],
    )
    functions = [r[0] for r in await cur.fetchall()]
    cur = await conn.execute("SELECT current_schema()")
    default = (await cur.fetchone())[0] or "public"
    return CompletionData(schemas, default, functions, truncated)
