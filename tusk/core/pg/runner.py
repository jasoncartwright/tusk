"""Running the user's SQL from the query editor.

Each statement is sent on its own, in pipeline mode, so psycopg always uses
the extended query protocol: Postgres then refuses a message holding more
than one command, whatever the splitter in ``sqltext.py`` decided.

Results come back as text, read straight from libpq (the same output psql
shows), and are capped: at most ``max_rows`` rows per result and
``max_chars`` characters of cell text per run, with each cell cut to
``CELL_LIMIT`` characters. Plain queries (``SELECT``, ``VALUES``, ``TABLE``
and read-only ``WITH``) run through ``DECLARE … CURSOR`` and ``FETCH`` so the
server never sends more rows than the editor shows; other statements that
return rows (``INSERT … RETURNING``, ``SHOW``, ``EXPLAIN``) are fetched whole
and trimmed.

Transactions follow psql: auto-commit, with ``BEGIN`` opening a transaction
that stays open across runs on the editor's pinned connection.

**Read-only profiles.** The connection starts with
``default_transaction_read_only = on``, but a session can switch that off.
So for a read-only profile every statement also runs inside a transaction
that Tusk opens ``READ ONLY`` and then reads from (``SELECT 1``): once a
transaction has taken a snapshot, Postgres refuses ``SET TRANSACTION READ
WRITE``. A ``BEGIN`` the user types is followed by ``SET TRANSACTION READ
ONLY`` and the same read. Procedures can't commit inside that block, and
after a ``COMMIT`` the next statement gets a fresh read-only transaction.
"""

from __future__ import annotations

import contextlib
import csv
import dataclasses
import io
import json
import secrets
import time
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field

import psycopg
from psycopg import errors, sql
from psycopg.pq import TransactionStatus

from .browse import CELL_LIMIT, Cell
from .compose import Ident, user_sql
from .sqltext import Statement

FETCH_BATCH = 500
ROW_GROUP = 50
MAX_NOTICES = 100
NUMERIC_TYPES = {"int2", "int4", "int8", "oid", "float4", "float8", "numeric", "money"}
BOOL_OID = 16
# psycopg names built-in types by their internal names; show the SQL names
# that format_type() gives (and the table browser shows) instead.
SQL_TYPE_NAMES = {
    "int2": "smallint",
    "int4": "integer",
    "int8": "bigint",
    "float4": "real",
    "float8": "double precision",
    "bool": "boolean",
    "varchar": "character varying",
    "bpchar": "character",
    "varbit": "bit varying",
    "timestamptz": "timestamp with time zone",
    "timestamp": "timestamp without time zone",
    "timetz": "time with time zone",
    "time": "time without time zone",
}

IDLE = TransactionStatus.IDLE
INTRANS = TransactionStatus.INTRANS
INERROR = TransactionStatus.INERROR


class RunRefused(Exception):
    """A statement Tusk won't send (e.g. COPY to the client)."""


@dataclass(frozen=True)
class Column:
    name: str
    type_name: str = ""
    oid: int = 0

    @property
    def is_numeric(self) -> bool:
        return self.type_name.removesuffix("[]") in NUMERIC_TYPES and not self.is_array

    @property
    def is_array(self) -> bool:
        return self.type_name.endswith("[]")

    @property
    def display_type(self) -> str:
        base = self.type_name.removesuffix("[]")
        return SQL_TYPE_NAMES.get(base, base) + ("[]" if self.is_array else "")


@dataclass
class QueryError:
    message: str
    detail: str = ""
    hint: str = ""
    sqlstate: str = ""
    # Offset of the error in the whole editor text, when Postgres says.
    position: int | None = None
    cancelled: bool = False
    timed_out: bool = False
    lost_connection: bool = False


@dataclass
class StatementResult:
    index: int
    statement: Statement
    status: str = ""
    columns: list[Column] | None = None
    rows: list[tuple[Cell, ...]] = field(default_factory=list)
    more_rows: bool = False
    rowcount: int | None = None
    duration_ms: float = 0.0
    notices: list[str] = field(default_factory=list)
    error: QueryError | None = None

    @property
    def has_rows(self) -> bool:
        return self.columns is not None

    @property
    def row_groups(self) -> list[RowGroup]:
        """Rows in groups of ``ROW_GROUP``, so the page can skip rendering
        off-screen groups (``content-visibility``)."""
        numeric = tuple(c.is_numeric for c in self.columns or [])
        return [
            RowGroup(start, self.rows[start : start + ROW_GROUP], numeric)
            for start in range(0, len(self.rows), ROW_GROUP)
        ]


@dataclass(frozen=True)
class RowGroup:
    start: int
    rows: list[tuple[Cell, ...]]
    numeric: tuple[bool, ...] = ()

    @property
    def lines(self) -> list[list[tuple[Cell, bool]]]:
        """Each row's cells paired with "is this column numeric"."""
        flags = self.numeric
        return [
            [(cell, flags[i] if i < len(flags) else False) for i, cell in enumerate(row)]
            for row in self.rows
        ]


@dataclass
class RunResult:
    results: list[StatementResult] = field(default_factory=list)
    transaction: str = "idle"  # idle, open or failed
    skipped: int = 0
    duration_ms: float = 0.0
    truncated_by_size: bool = False

    @property
    def error(self) -> QueryError | None:
        return next((r.error for r in self.results if r.error), None)

    @property
    def failed_result(self) -> StatementResult | None:
        """The statement that failed, when it isn't the only one."""
        if len(self.results) < 2:
            return None
        return next((r for r in self.results if r.error), None)

    @property
    def row_total(self) -> int:
        return sum(len(r.rows) for r in self.results)


@dataclass
class Limits:
    max_rows: int = 10_000
    max_chars: int = 16_000_000
    cell_limit: int = CELL_LIMIT


def transaction_state(conn: psycopg.AsyncConnection | None) -> str:
    if conn is None or conn.closed:
        return "idle"
    status = conn.info.transaction_status
    if status == INTRANS:
        return "open"
    if status == INERROR:
        return "failed"
    return "idle"


async def _exec(conn: psycopg.AsyncConnection, query: sql.Composable) -> psycopg.AsyncCursor:
    """Execute one statement with the extended protocol and return the cursor."""
    cur = conn.cursor()
    async with conn.pipeline():
        await cur.execute(query, [], prepare=False)
    return cur


def _query_error(
    exc: psycopg.Error, stmt: Statement | None, *, cancelled: bool, prefix: int = 0
) -> QueryError:
    diag = getattr(exc, "diag", None)
    primary = (diag.message_primary if diag else None) or str(exc).strip().splitlines()[0]
    position = None
    if diag is not None and diag.statement_position and stmt is not None:
        try:
            # ``prefix``: characters Tusk put before the user's text (DECLARE).
            position = stmt.start + max(int(diag.statement_position) - 1 - prefix, 0)
        except ValueError:
            position = None
    timed_out = isinstance(exc, errors.QueryCanceled) and not cancelled
    if isinstance(exc, errors.QueryCanceled):
        primary = (
            "The query was cancelled."
            if cancelled
            else "The query took too long and was stopped (statement timeout)."
        )
    return QueryError(
        message=primary or exc.__class__.__name__,
        detail=(diag.message_detail or "") if diag else "",
        hint=(diag.message_hint or "") if diag else "",
        sqlstate=getattr(exc, "sqlstate", "") or "",
        position=position,
        cancelled=cancelled and isinstance(exc, errors.QueryCanceled),
        timed_out=timed_out,
        lost_connection=isinstance(exc, psycopg.OperationalError),
    )


class Runner:
    """Runs statements on one connection. Not safe for concurrent use: the
    editor session's lock serialises runs."""

    def __init__(
        self,
        conn: psycopg.AsyncConnection,
        *,
        read_only: bool,
        limits: Limits | None = None,
        type_names: dict[int, str] | None = None,
        cancelled: Callable[[], bool] = lambda: False,
    ):
        self.conn = conn
        self.read_only = read_only
        self.limits = limits or Limits()
        self.type_names = type_names if type_names is not None else {}
        self.cancelled = cancelled
        self._chars = 0
        self._notices: list[str] | None = None
        # True while a transaction Tusk opened for a read-only profile is open.
        self._implicit = False
        # Length of the text Tusk wrapped around the statement being run.
        self._prefix = 0

    @property
    def status(self) -> TransactionStatus:
        return self.conn.info.transaction_status

    def _on_notice(self, diag: psycopg.errors.Diagnostic) -> None:
        if self._notices is not None and len(self._notices) < MAX_NOTICES:
            severity = diag.severity_nonlocalized or diag.severity or "NOTICE"
            self._notices.append(f"{severity}: {diag.message_primary or ''}")

    async def set_timeout(self, timeout_ms: int) -> None:
        """Apply the editor's statement timeout to the session."""
        if self.status == INERROR:
            return  # nothing but ROLLBACK runs now anyway
        await _exec(
            self.conn,
            sql.SQL("SELECT set_config('statement_timeout', {}, false)").format(
                sql.Literal(f"{int(timeout_ms)}ms")
            ),
        )

    async def run(self, statements: Sequence[Statement]) -> RunResult:
        result = RunResult()
        started = time.perf_counter()
        self.conn.add_notice_handler(self._on_notice)
        try:
            for index, stmt in enumerate(statements, start=1):
                if self.cancelled():
                    result.skipped = len(statements) - index + 1
                    break
                res = await self._run_one(index, stmt)
                result.results.append(res)
                if res.error is not None:
                    result.skipped = len(statements) - index
                    break
                if self._chars >= self.limits.max_chars:
                    result.truncated_by_size = True
        finally:
            self.conn.remove_notice_handler(self._on_notice)
            self._notices = None
        result.duration_ms = (time.perf_counter() - started) * 1000
        result.transaction = transaction_state(self.conn)
        return result

    async def _run_one(self, index: int, stmt: Statement) -> StatementResult:
        res = StatementResult(index=index, statement=stmt)
        self._notices = res.notices
        started = time.perf_counter()
        try:
            if stmt.client_copy:
                raise RunRefused(
                    "COPY to or from the client isn't supported here. Use the table "
                    "export, or COPY to a file on the database server."
                )
            if self.read_only:
                await self._enter_read_only(stmt)
            if stmt.cursorable and self.status != INERROR:
                await self._run_cursor(res, stmt)
            else:
                cur = await _exec(self.conn, user_sql(stmt.text))
                await self._collect(res, cur)
            if self.read_only:
                await self._after_read_only(stmt)
            await self._resolve_types(res)
        except RunRefused as exc:
            res.error = QueryError(message=str(exc))
        except psycopg.Error as exc:
            res.error = _query_error(exc, stmt, cancelled=self.cancelled(), prefix=self._prefix)
            await self._recover()
        finally:
            self._prefix = 0
        res.duration_ms = (time.perf_counter() - started) * 1000
        return res

    # --- read-only profiles -------------------------------------------------

    async def _enter_read_only(self, stmt: Statement) -> None:
        status = self.status
        if status == IDLE and stmt.txn != "begin":
            await _exec(self.conn, sql.SQL("BEGIN READ ONLY"))
            await _exec(self.conn, sql.SQL("SELECT 1"))
            self._implicit = True
        elif status == INTRANS:
            # Covers COMMIT AND CHAIN, which starts a transaction that has
            # not read anything yet.
            await _exec(self.conn, sql.SQL("SELECT 1"))

    async def _after_read_only(self, stmt: Statement) -> None:
        status = self.status
        if stmt.txn == "begin" and status == INTRANS and not self._implicit:
            await _exec(self.conn, sql.SQL("SET TRANSACTION READ ONLY"))
            await _exec(self.conn, sql.SQL("SELECT 1"))
        if status == IDLE:
            self._implicit = False
        elif self._implicit and status == INTRANS:
            await _exec(self.conn, sql.SQL("COMMIT"))
            self._implicit = False

    async def _recover(self) -> None:
        """After an error: undo a transaction the user didn't open."""
        if self.conn.closed or self.conn.broken:
            self._implicit = False
            return
        if self._implicit and self.status in (INTRANS, INERROR):
            with contextlib.suppress(psycopg.Error):
                await _exec(self.conn, sql.SQL("ROLLBACK"))
            self._implicit = False

    # --- fetching -----------------------------------------------------------

    async def _run_cursor(self, res: StatementResult, stmt: Statement) -> None:
        name = f"tusk_rows_{secrets.token_hex(4)}"
        own = self.status == IDLE
        if own:
            await _exec(self.conn, sql.SQL("BEGIN"))
        try:
            declare = sql.SQL("DECLARE {} NO SCROLL CURSOR FOR ").format(Ident(name))
            self._prefix = len(declare.as_string(self.conn))
            await _exec(self.conn, declare + user_sql(stmt.text))
            self._prefix = 0
            fetch = sql.SQL("FETCH {} FROM {}").format(sql.Literal(FETCH_BATCH), Ident(name))
            res.rows = []
            while True:
                cur = await _exec(self.conn, fetch)
                if res.columns is None:
                    res.columns = await self._columns(cur)
                got = self._take_rows(res, cur)
                if got < FETCH_BATCH:
                    break
                if len(res.rows) >= self.limits.max_rows or self._chars >= self.limits.max_chars:
                    # Peek one more row so "more rows" is exact.
                    peek = await _exec(self.conn, sql.SQL("FETCH 1 FROM {}").format(Ident(name)))
                    res.more_rows = bool(peek.pgresult and peek.pgresult.ntuples)
                    break
            await _exec(self.conn, sql.SQL("CLOSE {}").format(Ident(name)))
            if own:
                await _exec(self.conn, sql.SQL("COMMIT"))
        except psycopg.Error:
            if own and not (self.conn.closed or self.conn.broken):
                with contextlib.suppress(psycopg.Error):
                    await _exec(self.conn, sql.SQL("ROLLBACK"))
            raise
        res.rowcount = len(res.rows)
        res.status = f"{stmt.keyword if stmt.keyword != 'WITH' else 'SELECT'} {len(res.rows)}"

    async def _collect(self, res: StatementResult, cur: psycopg.AsyncCursor) -> None:
        res.status = cur.statusmessage or ""
        res.rowcount = cur.rowcount if cur.rowcount >= 0 else None
        if cur.description is not None:
            res.columns = await self._columns(cur)
            res.rows = []
            self._take_rows(res, cur)

    def _take_rows(self, res: StatementResult, cur: psycopg.AsyncCursor) -> int:
        pgres = cur.pgresult
        if pgres is None:
            return 0
        total = pgres.ntuples
        fields = pgres.nfields
        encoding = self.conn.info.encoding
        limit = self.limits.cell_limit
        room = self.limits.max_rows - len(res.rows)
        # Booleans read as true/false, as in the table browser (libpq says t/f).
        bools = {c for c in range(fields) if pgres.ftype(c) == BOOL_OID}
        for r in range(total):
            if room <= 0 or self._chars >= self.limits.max_chars:
                res.more_rows = True
                break
            cells = []
            for c in range(fields):
                raw = pgres.get_value(r, c)
                if raw is None:
                    cells.append(Cell(None))
                    continue
                value = bytes(raw).decode(encoding, errors="replace")
                if c in bools:
                    value = {"t": "true", "f": "false"}.get(value, value)
                truncated = len(value) > limit
                if truncated:
                    value = value[:limit]
                self._chars += len(value)
                cells.append(Cell(value, truncated))
            res.rows.append(tuple(cells))
            room -= 1
        return total

    async def _columns(self, cur: psycopg.AsyncCursor) -> list[Column]:
        description = cur.description or []
        unknown = [d.type_code for d in description if d.type_code not in self.type_names]
        for oid in unknown:
            info = self.conn.adapters.types.get(oid)
            if info is not None:
                self.type_names[oid] = info.name + ("[]" if oid == info.array_oid else "")
        return [
            Column(d.name, self.type_names.get(d.type_code, ""), d.type_code) for d in description
        ]

    async def _resolve_types(self, res: StatementResult) -> None:
        """Name domains, enums and other user types once the statement is
        done. Only outside a transaction: an unexpected error here must not
        abort the user's work."""
        missing = sorted({c.oid for c in res.columns or [] if not c.type_name and c.oid})
        if not missing or self.status != IDLE:
            return
        try:
            look = await _execute_params(
                self.conn,
                sql.SQL("SELECT oid::int, format_type(oid, NULL) FROM pg_type WHERE oid = ANY(%s)"),
                [missing],
            )
            for oid, name in await look.fetchall():
                self.type_names[oid] = name
        except psycopg.Error:
            return
        res.columns = [
            dataclasses.replace(c, type_name=self.type_names.get(c.oid, "")) for c in res.columns
        ]

    # --- EXPLAIN --------------------------------------------------------------

    async def explain(self, stmt: Statement, *, analyze: bool) -> Plan:
        """EXPLAIN one statement. With ``analyze`` it really runs, then is
        rolled back (to a savepoint inside an open transaction)."""
        if stmt.client_copy:
            raise RunRefused("COPY can't be explained.")
        status = self.status
        if status == INERROR:
            raise RunRefused("The transaction has failed. Roll it back before explaining.")
        options = sql.SQL("FORMAT JSON, ANALYZE, BUFFERS" if analyze else "FORMAT JSON")
        query = sql.SQL("EXPLAIN ({}) ").format(options) + user_sql(stmt.text)
        own = status == IDLE
        if own:
            await _exec(self.conn, sql.SQL("BEGIN READ ONLY" if self.read_only else "BEGIN"))
        else:
            await _exec(self.conn, sql.SQL("SAVEPOINT tusk_explain"))
        try:
            if self.read_only:
                await _exec(self.conn, sql.SQL("SELECT 1"))
            cur = await _exec(self.conn, query)
            row = await cur.fetchone()
        finally:
            if not (self.conn.closed or self.conn.broken):
                if own:
                    await _exec(self.conn, sql.SQL("ROLLBACK"))
                else:
                    await _exec(self.conn, sql.SQL("ROLLBACK TO SAVEPOINT tusk_explain"))
                    await _exec(self.conn, sql.SQL("RELEASE SAVEPOINT tusk_explain"))
        data = row[0] if row else None
        if isinstance(data, str):
            data = json.loads(data)
        return Plan.from_json(data, analyze=analyze)


EXPORT_FORMATS = {
    "csv": ("text/csv; charset=utf-8", "csv"),
    "tsv": ("text/tab-separated-values; charset=utf-8", "tsv"),
    "json": ("application/json", "json"),
}


async def export_query(
    conn: psycopg.AsyncConnection, stmt: Statement, fmt: str, *, batch: int = 1000
) -> AsyncIterator[str]:
    """Stream every row of one plain query, in a READ ONLY transaction.

    The first item is yielded only after the first rows arrive, so a caller
    can prime the generator to turn SQL errors into a message before it
    starts a download. JSON keeps real types (``row_to_json``); CSV and TSV
    use Postgres's text output.
    """
    if fmt not in EXPORT_FORMATS:
        raise RunRefused("Unknown export format.")
    if not stmt.cursorable:
        raise RunRefused("Only a single SELECT, VALUES, TABLE or WITH query can be downloaded.")
    name = f"tusk_export_{secrets.token_hex(4)}"
    if fmt == "json":
        body = sql.SQL("SELECT row_to_json(tusk_row)::text FROM (") + user_sql(stmt.text)
        body += sql.SQL("\n) AS tusk_row")
    else:
        body = user_sql(stmt.text)
    await _exec(conn, sql.SQL("BEGIN READ ONLY"))
    try:
        await _exec(conn, sql.SQL("SELECT 1"))
        await _exec(conn, sql.SQL("DECLARE {} NO SCROLL CURSOR FOR ").format(Ident(name)) + body)
        fetch = sql.SQL("FETCH {} FROM {}").format(sql.Literal(batch), Ident(name))
        encoding = conn.info.encoding
        first = True
        while True:
            cur = await _exec(conn, fetch)
            pgres = cur.pgresult
            rows = [
                [
                    None
                    if pgres.get_value(r, c) is None
                    else bytes(pgres.get_value(r, c)).decode(encoding, errors="replace")
                    for c in range(pgres.nfields)
                ]
                for r in range(pgres.ntuples)
            ]
            out = []
            if first:
                if fmt == "json":
                    out.append("[")
                else:
                    out.append(_delimited([[d.name for d in cur.description or []]], fmt))
            if fmt == "json":
                if rows:
                    out.append(
                        ("\n" if first else ",\n") + ",\n".join(r[0] or "null" for r in rows)
                    )
            else:
                out.append(_delimited([["" if v is None else v for v in r] for r in rows], fmt))
            first = False
            if len(rows) < batch:
                if fmt == "json":
                    out.append("\n]\n")
                yield "".join(out)
                break
            yield "".join(out)
    finally:
        if not (conn.closed or conn.broken):
            with contextlib.suppress(psycopg.Error):
                await _exec(conn, sql.SQL("ROLLBACK"))


def _delimited(rows: list[list[str]], fmt: str) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter="\t" if fmt == "tsv" else ",", lineterminator="\n")
    writer.writerows(rows)
    return buf.getvalue()


async def _execute_params(conn, query: sql.Composable, params: list) -> psycopg.AsyncCursor:
    cur = conn.cursor()
    async with conn.pipeline():
        await cur.execute(query, params, prepare=False)
    return cur


# --- Plans ---------------------------------------------------------------------

_DETAIL_KEYS = (
    "Index Cond",
    "Recheck Cond",
    "Hash Cond",
    "Merge Cond",
    "Join Filter",
    "Filter",
    "Sort Key",
    "Group Key",
    "Output",
)


@dataclass
class PlanNode:
    node_type: str
    target: str
    startup_cost: float | None
    total_cost: float | None
    plan_rows: int | None
    plan_width: int | None
    actual_time: float | None = None
    actual_rows: float | None = None
    loops: int | None = None
    details: list[tuple[str, str]] = field(default_factory=list)
    children: list[PlanNode] = field(default_factory=list)
    share: float = 0.0  # this node's share of total cost (or time), 0 to 1

    @property
    def label(self) -> str:
        return f"{self.node_type}{' ' + self.target if self.target else ''}"

    @property
    def share_percent(self) -> int:
        return round(self.share * 100)

    @property
    def share_bucket(self) -> int:
        """0 to 10, for a CSS class (no inline styles under the CSP)."""
        return min(10, max(0, round(self.share * 10)))


@dataclass
class Plan:
    root: PlanNode | None
    analyze: bool
    planning_ms: float | None = None
    execution_ms: float | None = None
    text: str = ""

    @classmethod
    def from_json(cls, data, *, analyze: bool) -> Plan:
        if not data:
            return cls(root=None, analyze=analyze)
        top = data[0] if isinstance(data, list) else data
        root = _node(top.get("Plan", {}))
        plan = cls(
            root=root,
            analyze=analyze,
            planning_ms=top.get("Planning Time"),
            execution_ms=top.get("Execution Time"),
        )
        total = (root.actual_time if analyze else root.total_cost) or 0
        _shares(root, total, analyze)
        plan.text = "\n".join(_text_lines(root, 0, analyze))
        return plan


def _node(raw: dict) -> PlanNode:
    target = ""
    if raw.get("Relation Name"):
        target = f"on {raw.get('Schema') + '.' if raw.get('Schema') else ''}{raw['Relation Name']}"
        if raw.get("Alias") and raw.get("Alias") != raw.get("Relation Name"):
            target += f" {raw['Alias']}"
    elif raw.get("Function Name"):
        target = f"on {raw['Function Name']}"
    elif raw.get("CTE Name"):
        target = f"on {raw['CTE Name']}"
    node_type = raw.get("Node Type", "?")
    if raw.get("Join Type") and "Join" in node_type and raw.get("Join Type") != "Inner":
        node_type = f"{node_type} ({raw['Join Type']})"
    if raw.get("Index Name"):
        target = f"using {raw['Index Name']} {target}".strip()
    details = []
    for key in _DETAIL_KEYS:
        value = raw.get(key)
        if value in (None, "", []):
            continue
        if isinstance(value, list):
            value = ", ".join(str(v) for v in value)
        details.append((key, str(value)))
    node = PlanNode(
        node_type=node_type,
        target=target,
        startup_cost=raw.get("Startup Cost"),
        total_cost=raw.get("Total Cost"),
        plan_rows=raw.get("Plan Rows"),
        plan_width=raw.get("Plan Width"),
        actual_time=raw.get("Actual Total Time"),
        actual_rows=raw.get("Actual Rows"),
        loops=raw.get("Actual Loops"),
        details=details,
    )
    node.children = [_node(child) for child in raw.get("Plans", [])]
    return node


def _shares(node: PlanNode, total: float, analyze: bool) -> None:
    """Each node's own (exclusive) share of the plan's cost or time."""
    own = (node.actual_time * (node.loops or 1)) if analyze else node.total_cost
    own = own or 0
    for child in node.children:
        child_total = (child.actual_time * (child.loops or 1)) if analyze else child.total_cost
        own -= child_total or 0
        _shares(child, total, analyze)
    node.share = max(own, 0) / total if total else 0.0


def _num(value, fmt: str) -> str:
    return "?" if value is None else format(value, fmt)


def _text_lines(node: PlanNode, depth: int, analyze: bool) -> list[str]:
    prefix = ("  " * (depth * 3 - 2) + "->  ") if depth else ""
    line = (
        f"{prefix}{node.label}  (cost={_num(node.startup_cost, '.2f')}.."
        f"{_num(node.total_cost, '.2f')} rows={_num(node.plan_rows, 'd')} "
        f"width={_num(node.plan_width, 'd')})"
    )
    if analyze and node.actual_time is not None:
        line += (
            f" (actual time={_num(node.actual_time, '.3f')} "
            f"rows={_num(node.actual_rows, 'g')} loops={_num(node.loops, 'd')})"
        )
    lines = [line]
    pad = " " * (len(prefix) + (2 if depth else 0))
    lines += [f"{pad}{key}: {value}" for key, value in node.details]
    for child in node.children:
        lines += _text_lines(child, depth + 1, analyze)
    return lines
