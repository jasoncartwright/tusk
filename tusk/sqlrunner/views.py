"""The query editor: run SQL, cancel, explain, history and saved queries.

Runs use the editor's pinned connection (``tusk.core.pg.editor``), one per
browser session, connection and database, so a transaction opened with
``BEGIN`` stays open between runs. The run itself is shielded from the HTTP
request: if the browser goes away mid-query, the statement still finishes
(or times out) and the session stays consistent.

Without JavaScript the editor is a plain form whose Run button runs the
whole script and reloads the page. With JavaScript, htmx posts only the
selection or the statement under the cursor, and ``offset`` says where that
text starts in the editor, so error positions point at the right place.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import secrets
from dataclasses import dataclass, field
from datetime import timedelta
from urllib.parse import urlencode

import psycopg
from django.conf import settings
from django.db import IntegrityError
from django.db.models import Case, IntegerField, Q, Value, When
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse, StreamingHttpResponse
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_GET, require_POST

from tusk.audit.services import Action, arecord, describe_statements
from tusk.browser.views import Target, sidebar_context, target_view
from tusk.connections import services
from tusk.connections.models import ConnectionProfile
from tusk.core.pg import catalog, runner, sqltext
from tusk.core.pg.editor import EditorKey, SessionBusy, TransactionLost, sessions
from tusk.tabs import services as open_tabs

from .models import QueryHistory, SavedQuery

EDITOR_TOKENS = "tusk_editor_tokens"
MAX_SQL_CHARS = 1_000_000
MAX_HISTORY_SQL = 100_000
HISTORY_PAGE = 50
MODES = ("run", "explain", "analyze")
BUSY = "A query is still running in this editor. Wait for it, or cancel it."


# --- helpers -------------------------------------------------------------------


def _int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def timeout_choices() -> list[tuple[int, str]]:
    default = settings.TUSK_STATEMENT_TIMEOUT_MS // 1000
    longest = settings.TUSK_MAX_STATEMENT_TIMEOUT_MS // 1000
    values = sorted({default, *(v for v in (30, 60, 120, 300, 600, 900, 1800) if v <= longest)})

    def label(seconds: int) -> str:
        if seconds % 60:
            return f"{seconds} seconds"
        minutes = seconds // 60
        return "1 minute" if minutes == 1 else f"{minutes} minutes"

    return [(v, label(v)) for v in values if v <= longest]


def _timeout_ms(raw) -> int:
    seconds = _int(raw, settings.TUSK_STATEMENT_TIMEOUT_MS // 1000)
    allowed = {v for v, _ in timeout_choices()}
    if seconds not in allowed:
        seconds = settings.TUSK_STATEMENT_TIMEOUT_MS // 1000
    return seconds * 1000


def _tab_id(request) -> int:
    return _int(request.GET.get("tab"), 0)


def _token_name(target: Target, tab_id: int) -> str:
    return f"{target.profile.pk}|{target.db}|{tab_id}"


async def _editor_key(request, target: Target) -> EditorKey:
    """This browser session's connection for the query tab in the URL. Each
    tab has its own, so a transaction in one doesn't reach into another."""
    user = await request.auser()
    tokens: dict = await request.session.aget(EDITOR_TOKENS, {})
    name = _token_name(target, _tab_id(request))
    token = tokens.get(name)
    if not token:
        token = secrets.token_urlsafe(18)
        tokens[name] = token
        while len(tokens) > 100:
            tokens.pop(next(iter(tokens)))
        await request.session.aset(EDITOR_TOKENS, tokens)
    return EditorKey(user.pk, token)


def _transaction_state(key: EditorKey, target: Target) -> str:
    session = sessions.find(key)
    if session is None or not session.matches(target.profile.pk, target.profile.version, target.db):
        return "idle"
    return session.state


async def open_transactions(request, target: Target, tab_ids: list[int]) -> set[int]:
    """Which of these query tabs have a transaction open."""
    user = await request.auser()
    tokens: dict = await request.session.aget(EDITOR_TOKENS, {})
    return {
        tab_id
        for tab_id in tab_ids
        if (token := tokens.get(_token_name(target, tab_id)))
        and _transaction_state(EditorKey(user.pk, token), target) != "idle"
    }


async def close_editor(request, target: Target, tab_id: int) -> None:
    """Close the connection of a query tab that is being closed."""
    user = await request.auser()
    tokens: dict = await request.session.aget(EDITOR_TOKENS, {})
    if token := tokens.pop(_token_name(target, tab_id), None):
        await sessions.close(EditorKey(user.pk, token))
        await request.session.aset(EDITOR_TOKENS, tokens)


async def saved_queries_for(user, profile: ConnectionProfile, *, everything: bool = False):
    """Saved queries tagged with this connection first, then untagged ones
    (and, with ``everything``, those tagged with other connections)."""
    qs = SavedQuery.objects.filter(owner=user).select_related("profile")
    if not everything:
        qs = qs.filter(Q(profile=profile) | Q(profile__isnull=True))
    qs = qs.annotate(
        here=Case(
            When(profile=profile, then=Value(0)),
            When(profile__isnull=True, then=Value(1)),
            default=Value(2),
            output_field=IntegerField(),
        )
    ).order_by("here", "name")
    return [q async for q in qs[:200]]


async def _history(user, target: Target, *, q: str = "", before: int | None = None):
    qs = QueryHistory.objects.filter(owner=user, profile=target.profile, database=target.db)
    if q:
        qs = qs.filter(sql__icontains=q)
    if before:
        qs = qs.filter(pk__lt=before)
    items = [h async for h in qs.order_by("-pk")[: HISTORY_PAGE + 1]]
    return items[:HISTORY_PAGE], len(items) > HISTORY_PAGE


def _urls(target: Target, tab_id: int) -> dict:
    pk = target.profile.pk
    db = urlencode({"db": target.db} | ({"tab": tab_id} if tab_id else {}))
    return {
        "editor_url": f"{reverse('sqlrunner:editor', args=[pk])}?{db}",
        "run_url": f"{reverse('sqlrunner:run', args=[pk])}?{db}",
        "cancel_url": f"{reverse('sqlrunner:cancel', args=[pk])}?{db}",
        "export_url": f"{reverse('sqlrunner:export', args=[pk])}?{db}",
        "save_url": f"{reverse('sqlrunner:save', args=[pk])}?{db}",
        "history_url": f"{reverse('sqlrunner:history', args=[pk])}?{db}",
        "completions_url": f"{reverse('sqlrunner:completions', args=[pk])}?{db}",
    }


async def _page_context(request, target: Target, **extra) -> dict:
    user = await request.auser()
    history, more = await _history(user, target)
    key = await _editor_key(request, target)
    context = {
        "target": target,
        "profile": target.profile,
        "saved_queries": await saved_queries_for(user, target.profile, everything=True),
        "history": history,
        "history_more": more,
        "history_enabled": settings.TUSK_HISTORY_DAYS > 0,
        "timeouts": timeout_choices(),
        "timeout": settings.TUSK_STATEMENT_TIMEOUT_MS // 1000,
        "txn": _transaction_state(key, target),
        "max_rows": settings.TUSK_MAX_ROWS,
        **_urls(target, _tab_id(request)),
    }
    context.update(extra)
    return context


async def _full_page(request, target: Target, **extra):
    user = await request.auser()
    tab = await open_tabs.show_query(user, target, _tab_id(request))
    async with services.connection(target.profile, target.db) as conn:
        sidebar = await sidebar_context(request, conn, target, tab=tab)
    context = await _page_context(request, target, sidebar=sidebar, tab=tab, **extra)
    return TemplateResponse(request, "sqlrunner/editor.html", context)


# --- pages ---------------------------------------------------------------------


@require_GET
@target_view
async def editor(request, target: Target):
    """A query tab. Its address is ``?db=&tab=``; the others open a tab and
    redirect there, so reloading never opens another."""
    user = await request.auser()
    if tab := await _opened(request, user, target):
        return redirect(open_tabs.url(target, tab))
    tab = await open_tabs.show_query(user, target, _tab_id(request))
    if tab.pk != _tab_id(request):
        return redirect(open_tabs.url(target, tab))
    return await _full_page(request, target, sql=tab.text, saved=tab.saved)


async def _opened(request, user, target: Target):
    """The tab for what the link asks to open, if it asks for anything."""
    if saved_id := _int(request.GET.get("saved"), 0):
        saved = await SavedQuery.objects.filter(pk=saved_id, owner=user).afirst()
        return await open_tabs.open_query(user, target, saved=saved) if saved else None
    if history_id := _int(request.GET.get("history"), 0):
        entry = await QueryHistory.objects.filter(pk=history_id, owner=user).afirst()
        return await open_tabs.open_query(user, target, sql=entry.sql) if entry else None
    if target.schema and target.table:
        # "Open in SQL editor" from the sidebar's right-click menu.
        text = sqltext.select_all(target.schema, target.table)
        return await open_tabs.open_query(user, target, sql=text)
    if "new" in request.GET:
        return await open_tabs.open_query(user, target)
    return None


# --- running -------------------------------------------------------------------


@dataclass
class Confirmation:
    digest: str
    dangerous: list[sqltext.Statement] = field(default_factory=list)
    writes: int = 0
    production: bool = False
    error: str = ""

    @property
    def reasons(self) -> list[tuple[sqltext.Statement, str]]:
        return [(s, sqltext.DANGER_LABELS.get(s.danger, s.danger)) for s in self.dangerous]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:24]


def _confirmation(profile: ConnectionProfile, statements, text: str) -> Confirmation | None:
    """What the user must confirm before this script runs, if anything.

    Read-only profiles need nothing: Postgres refuses the writes.
    """
    if profile.read_only:
        return None
    dangerous = [s for s in statements if s.danger]
    writes = sum(1 for s in statements if s.is_write)
    production = profile.is_production and writes > 0
    if not dangerous and not production:
        return None
    return Confirmation(_digest(text), dangerous, writes, production)


@dataclass
class Outcome:
    mode: str
    run: runner.RunResult | None = None
    plan: runner.Plan | None = None
    error: runner.QueryError | None = None
    message: str = ""
    lost: bool = False
    reconnected: bool = False
    statement: sqltext.Statement | None = None


async def _execute(
    request, user, target: Target, key: EditorKey, statements, mode: str, timeout_ms: int, text: str
) -> Outcome:
    profile = target.profile
    out = Outcome(mode=mode)
    conninfo = await services.conninfo(profile, target.db)
    options = sessions.options(services.session_options(profile))
    try:
        session = await sessions.get(key, profile.pk, profile.version, target.db)
    except SessionBusy:
        out.message = BUSY
        return out
    if session.running:
        out.message = BUSY
        return out

    limits = runner.Limits(max_rows=settings.TUSK_MAX_ROWS)

    def make_runner():
        return runner.Runner(
            session.conn,
            read_only=profile.read_only,
            limits=limits,
            type_names=session.type_names,
            cancelled=lambda: session.cancel_requested,
        )

    async with session.lock:
        try:
            out.reconnected = await session.connect(conninfo, options)
            run = make_runner()
            try:
                await run.set_timeout(timeout_ms)
            except psycopg.OperationalError:
                # The connection died while idle (server restart, network).
                await session.expire()
                out.reconnected = await session.connect(conninfo, options)
                run = make_runner()
                await run.set_timeout(timeout_ms)
            if mode == "run":
                out.run = await run.run(statements)
            elif len(statements) > 1:
                out.message = (
                    "Explain works on one statement at a time. Put the cursor in the "
                    "statement you want, or select it."
                )
            else:
                out.statement = statements[0]
                try:
                    out.plan = await run.explain(statements[0], analyze=mode == "analyze")
                except runner.RunRefused as exc:
                    out.message = str(exc)
                except psycopg.Error as exc:
                    out.error = runner._query_error(
                        exc, statements[0], cancelled=session.cancel_requested
                    )
        except TransactionLost:
            out.lost = True
        except psycopg.OperationalError as exc:
            out.message = services.error_message(exc)
        finally:
            session.finish()
    if out.run is not None:
        await _record(user, target, text, out.run)
    await _log(request, target, out)
    return out


async def _log(request, target: Target, out: Outcome) -> None:
    """Note in the activity log what ran: the kinds of statement, not the SQL."""
    if out.run is not None and out.run.results:
        detail = describe_statements(r.statement.keyword for r in out.run.results)
        if out.run.error is not None:
            detail += " (cancelled)" if out.run.error.cancelled else " (failed)"
    elif out.plan is not None and out.mode == "analyze":
        detail = f"EXPLAIN ANALYZE, {describe_statements([out.statement.keyword])}"
    else:
        return
    await arecord(
        request, Action.RAN_SQL, profile=target.profile, database=target.db, detail=detail
    )


async def _record(user, target: Target, text: str, result: runner.RunResult) -> None:
    if settings.TUSK_HISTORY_DAYS <= 0 or not result.results:
        return
    error = result.error
    if error is not None and error.cancelled:
        status = QueryHistory.Status.CANCELLED
    elif error is not None:
        status = QueryHistory.Status.ERROR
    else:
        status = QueryHistory.Status.OK
    summary = _summary(result)
    stored = sqltext.redact(text)
    if len(stored) > MAX_HISTORY_SQL:
        stored = stored[:MAX_HISTORY_SQL] + "\n-- (cut: too long for history)"
    await QueryHistory.objects.acreate(
        owner=user,
        profile=target.profile,
        database=target.db,
        sql=stored,
        duration_ms=round(result.duration_ms),
        status=status,
        summary=summary[:255],
    )
    cutoff = timezone.now() - timedelta(days=settings.TUSK_HISTORY_DAYS)
    await QueryHistory.objects.filter(started_at__lt=cutoff).adelete()
    keep = settings.TUSK_HISTORY_MAX_ENTRIES
    extra = QueryHistory.objects.filter(owner=user, profile=target.profile).order_by("-pk")
    doomed = [pk async for pk in extra.values_list("pk", flat=True)[keep : keep + 1000]]
    if doomed:
        await QueryHistory.objects.filter(pk__in=doomed).adelete()


def _summary(result: runner.RunResult) -> str:
    if result.error is not None:
        return result.error.message
    if len(result.results) == 1:
        res = result.results[0]
        return res.status or res.statement.keyword
    return f"{len(result.results)} statements"


@require_POST
@target_view
async def run(request, target: Target):
    user = await request.auser()
    # Browsers send textarea line breaks as CRLF; the editor counts offsets
    # in LF. One form keeps error positions and confirmations consistent.
    text = request.POST.get("sql", "").replace("\r\n", "\n").replace("\r", "\n")
    mode = request.POST.get("mode", "run")
    if mode not in MODES:
        mode = "run"
    offset = max(_int(request.POST.get("offset"), 0), 0)
    timeout_ms = _timeout_ms(request.POST.get("timeout"))
    context = {"target": target, "profile": target.profile, "timeout": timeout_ms // 1000}

    if len(text) > MAX_SQL_CHARS:
        return await _respond(request, target, text, context, message="That script is too long.")
    statements = [dataclasses.replace(s, start=s.start + offset) for s in sqltext.split(text)]
    if not statements:
        return await _respond(request, target, text, context, message="There's nothing to run.")

    if mode == "run" and (confirm := _confirmation(target.profile, statements, text)):
        given = request.POST.get("confirm", "")
        typed = request.POST.get("confirm_db", "")
        ok = given == confirm.digest and (not confirm.production or typed.strip() == target.db)
        if not ok:
            if given and confirm.production and typed.strip() != target.db:
                confirm.error = "That isn't the database name."
            context.update(confirm=confirm, sql_text=text, offset=offset)
            return await _respond(request, target, text, context)

    key = await _editor_key(request, target)
    task = asyncio.ensure_future(
        _execute(request, user, target, key, statements, mode, timeout_ms, text)
    )
    outcome = await asyncio.shield(task)
    context["outcome"] = outcome
    response = await _respond(request, target, text, context)
    if request.htmx and outcome.run is not None:
        response["HX-Trigger"] = "tusk:history"
    return response


async def _respond(request, target: Target, text: str, context: dict, *, message: str = ""):
    if message:
        context["outcome"] = Outcome(mode="run", message=message)
    context["txn"] = _transaction_state(await _editor_key(request, target), target)
    context.update(_urls(target, _tab_id(request)))
    context["max_rows"] = settings.TUSK_MAX_ROWS
    if request.htmx:
        tab = await open_tabs.find(await request.auser(), target, _tab_id(request))
        context["tabs"] = await open_tabs.strip(request, target, tab)
        return TemplateResponse(request, "sqlrunner/_outcome.html", context)
    extra = {k: v for k, v in context.items() if k not in ("target", "profile")}
    return await _full_page(request, target, sql=text, from_server=True, **extra)


@require_POST
@target_view
async def cancel(request, target: Target):
    key = await _editor_key(request, target)
    session = sessions.find(key)
    if session is not None:
        await session.cancel()
    if request.htmx:
        return HttpResponse(status=204)
    return redirect(_urls(target, _tab_id(request))["editor_url"])


@require_POST
@target_view
async def export(request, target: Target):
    """Download every row of one query (the statement under the cursor)."""
    fmt = request.POST.get("format", "csv")
    if fmt not in runner.EXPORT_FORMATS:
        return HttpResponseBadRequest("Unknown export format.")
    statements = sqltext.split(request.POST.get("sql", "")[:MAX_SQL_CHARS])
    if len(statements) != 1 or not statements[0].cursorable:
        return HttpResponseBadRequest(
            "Downloads work on a single SELECT, VALUES, TABLE or WITH query."
        )
    stmt = statements[0]
    profile, db = target.profile, target.db

    async def rows():
        async with services.connection(profile, db) as conn:
            async for chunk in runner.export_query(conn, stmt, fmt):
                yield chunk

    stream = rows()
    try:
        first = await anext(stream)
    except (psycopg.Error, runner.RunRefused) as exc:
        await stream.aclose()
        message = services.error_message(exc) if isinstance(exc, psycopg.Error) else str(exc)
        return HttpResponseBadRequest(f"Couldn't download the result: {message}")

    await arecord(
        request,
        Action.EXPORTED,
        profile=profile,
        database=db,
        detail=f"Query result as {fmt.upper()}",
    )

    async def body():
        yield first
        async for chunk in stream:
            yield chunk

    content_type, extension = runner.EXPORT_FORMATS[fmt]
    response = StreamingHttpResponse(body(), content_type=content_type)
    response["Content-Disposition"] = content_disposition_header(
        as_attachment=True, filename=f"query.{extension}"
    )
    return response


@require_GET
@target_view
async def completions(request, target: Target):
    async with services.connection(target.profile, target.db) as conn:
        data = await catalog.completion_data(conn)
    response = JsonResponse(
        {
            "schemas": data.schemas,
            "defaultSchema": data.default_schema,
            "functions": data.functions,
            "truncated": data.truncated,
        }
    )
    response["Cache-Control"] = "private, max-age=60"
    return response


# --- history and saved queries ---------------------------------------------------


@require_GET
@target_view
async def history(request, target: Target):
    user = await request.auser()
    q = request.GET.get("q", "").strip()[:200]
    before = _int(request.GET.get("before"), 0) or None
    items, more = await _history(user, target, q=q, before=before)
    return TemplateResponse(
        request,
        "sqlrunner/_history_items.html" if before else "sqlrunner/_history.html",
        {
            "target": target,
            "profile": target.profile,
            "history": items,
            "history_more": more,
            "history_enabled": settings.TUSK_HISTORY_DAYS > 0,
            "q": q,
            "appending": before is not None,
            **_urls(target, _tab_id(request)),
        },
    )


@require_GET
@target_view
async def history_sql(request, target: Target, hid: int):
    user = await request.auser()
    entry = await QueryHistory.objects.filter(pk=hid, owner=user).afirst()
    if entry is None:
        return JsonResponse({"error": "Not found."}, status=404)
    return JsonResponse({"sql": entry.sql})


@require_POST
@target_view
async def save(request, target: Target):
    """Save the editor's text as a named query (or update the one open)."""
    user = await request.auser()
    name = " ".join(request.POST.get("name", "").split())[:200]
    text = request.POST.get("sql", "")
    saved_id = _int(request.POST.get("saved_id"), 0)
    tag = request.POST.get("tag") == "1"
    error, saved = "", None
    if not name:
        error = "Give the query a name."
    elif not text.strip():
        error = "There's no SQL to save."
    elif len(text) > MAX_SQL_CHARS:
        error = "That query is too long to save."
    else:
        existing = None
        if saved_id:
            existing = await SavedQuery.objects.filter(pk=saved_id, owner=user).afirst()
        try:
            if existing is not None and request.POST.get("as_new") != "1":
                existing.name, existing.sql = name, text
                existing.profile = target.profile if tag else None
                await existing.asave()
                saved = existing
            else:
                saved = await SavedQuery.objects.acreate(
                    owner=user, name=name, sql=text, profile=target.profile if tag else None
                )
        except IntegrityError:
            error = "You already have a saved query with that name."
    tab = None
    if tab_id := _tab_id(request):
        tab = await open_tabs.find(user, target, tab_id)
    if saved is not None and tab is not None:
        tab.saved = saved
        await tab.asave(update_fields=["saved"])
    if not request.htmx:
        if saved is None:
            return await _full_page(
                request, target, sql=text, from_server=True, save_error=error, save_name=name
            )
        tab = tab or await open_tabs.open_query(user, target, saved=saved)
        return redirect(open_tabs.url(target, tab))
    response = TemplateResponse(
        request,
        "sqlrunner/_saved.html",
        {
            "target": target,
            "profile": target.profile,
            "saved_queries": await saved_queries_for(user, target.profile, everything=True),
            "saved": saved,
            "save_error": error,
            "save_name": name,
            "oob_save": True,
            "tabs": await open_tabs.strip(request, target, tab),
            **_urls(target, _tab_id(request)),
        },
    )
    if saved is not None:
        response["HX-Trigger"] = "tusk:query-saved"
    return response


@require_POST
@target_view
async def delete_saved(request, target: Target, sid: int):
    user = await request.auser()
    await SavedQuery.objects.filter(pk=sid, owner=user).adelete()
    if not request.htmx:
        return redirect(_urls(target, _tab_id(request))["editor_url"])
    return TemplateResponse(
        request,
        "sqlrunner/_saved.html",
        {
            "target": target,
            "profile": target.profile,
            "saved_queries": await saved_queries_for(user, target.profile, everything=True),
            "deleted": True,
            **_urls(target, _tab_id(request)),
        },
    )
