"""Importing a CSV file into an existing table (``?table=``) or a new one.

Choosing a file uploads it and redirects to the same page with ``?file=``,
which shows a guess at the file's format and where each column goes. The
choices travel in the form; Import only runs if the statements and the format
are the ones the user was shown (the digest), as on the structure page.
"""

from __future__ import annotations

import asyncio
import dataclasses

import psycopg
from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.views.decorators.http import require_http_methods

from tusk.audit.services import Action, arecord
from tusk.browser.views import (
    RelationMissing,
    Target,
    _base,
    _error,
    _relation,
    sidebar_context,
    target_view,
)
from tusk.connections import services
from tusk.core.pg import catalog, csvimport, ddl
from tusk.core.pg import structure as pg
from tusk.core.pg.csvimport import CsvError, Format, Plan, Scan
from tusk.core.pg.structure import StructureError
from tusk.structure.views import CHECK_AGAIN, WRONG_DB, _confirmed, _failure_message, _redirect

from .forms import FormatForm, NewColumnForm, TableNameForm, TargetForm, UploadForm
from .uploads import Upload, uploads

READ_ONLY = "This connection is read-only, so nothing can be imported."
GONE = "That file is no longer here. Files are kept for an hour, and only until they're imported."


@require_http_methods(["GET", "POST"])
@target_view
async def import_csv(request, target: Target):
    if target.profile.read_only:
        return _error(request, target, READ_ONLY, status=403)
    user = await request.auser()
    async with services.connection(target.profile, target.db) as conn:
        rel = None
        if target.table:
            rel = await _relation(conn, target)
            if rel.kind not in ("r", "p"):
                message = f"Rows can't be imported into a {rel.kind_label}."
                return _error(request, target, message, status=400)
        elif not await catalog.schema_exists(conn, target.schema):
            raise RelationMissing(f"There's no schema called “{target.schema}” in this database.")
        page = _Page(request, target, conn, rel)
        token = request.GET.get("file", "")
        if not token:
            return await page.upload(user)
        upload = uploads.get(user.pk, token)
        if upload is None:
            return await page.choose(error=GONE)
        return await page.options(upload)


class _Page:
    """One request to the import page."""

    def __init__(self, request, target: Target, conn, rel: catalog.Relation | None):
        self.request = request
        self.target = target
        self.conn = conn
        self.rel = rel

    # Choosing a file

    async def upload(self, user):
        if self.request.method == "GET":
            return await self.choose()
        form = self._upload_form(self.request.POST, self.request.FILES)
        if not form.is_valid():
            return await self.choose(form)
        upload = await sync_to_async(uploads.add)(user.pk, form.cleaned_data["file"])
        return redirect(self.target.url("importer:import", file=upload.token))

    def _upload_form(self, *data) -> UploadForm:
        return UploadForm(*data, max_mb=settings.TUSK_IMPORT_MAX_MB)

    async def choose(self, form: UploadForm | None = None, error: str = ""):
        context = _base(
            self.target,
            rel=self.rel,
            form=form or self._upload_form(),
            error=error,
            url=self.target.url("importer:import"),
        )
        return await self._render("importer/choose.html", context)

    # Where the columns go

    async def options(self, upload: Upload):
        data = self.request.POST if self.request.method == "POST" else None
        self.context = _base(
            self.target,
            rel=self.rel,
            upload=upload,
            url=self.target.url("importer:import", file=upload.token),
            production=self.target.profile.is_production,
            errors=[],
        )
        errors = self.context["errors"]
        fmt, format_form = Format(), FormatForm(data)
        try:
            if data is None:
                fmt = await asyncio.to_thread(csvimport.detect, upload.path)
                format_form = FormatForm(initial=dataclasses.asdict(fmt))
            elif format_form.is_valid():
                fmt = format_form.format()
            self.context["format_form"] = format_form
            # Different columns, so choices made for the old ones don't apply.
            shape = f"{ord(fmt.delimiter)} {fmt.encoding} {fmt.header}"
            fresh = data is None or data.get("shape") != shape
            self.context["shape"] = shape
            scan = await asyncio.to_thread(csvimport.scan, upload.path, fmt)
        except CsvError as exc:
            errors.append(str(exc))
            self.context["format_form"] = format_form
            return await self._render_options()
        self.context["scan"] = scan
        try:
            plan = await self._plan(upload, scan, None if fresh else data)
        except StructureError as exc:
            errors.append(str(exc))
            plan = None
        if plan is not None:
            statements = plan.texts(self.conn)
            digest = pg.digest([*statements, repr(fmt), upload.token])
            self.context |= {"statements": statements, "digest": digest}
            if data is not None and data.get("do") == "import":
                if data.get("digest") != digest:
                    errors.append(CHECK_AGAIN)
                elif not _confirmed(self.target, data):
                    self.context["confirm_error"] = WRONG_DB
                elif done := await self._import(upload, plan, fmt, scan):
                    return done
        return await self._render_options()

    async def _plan(self, upload: Upload, scan: Scan, data) -> Plan:
        """The statements for the choices on the page, or StructureError if one
        of them needs fixing. Without ``data``, for Tusk's own suggestions."""
        if self.rel is not None:
            return self._plan_existing(scan, data)
        self.context["type_names"] = await ddl.type_names(self.conn)
        table = csvimport.simple_name(upload.name.rsplit(".", 1)[0], "imported")
        names = csvimport.simple_names(scan.columns)
        initial = [{"name": n, "type": c.type} for n, c in zip(names, scan.columns, strict=True)]
        # Shown before anything is posted, but judged as if it had been.
        if data is None:
            data = {"table": table}
            for index, values in enumerate(initial):
                data |= {f"col{index}-{key}": value for key, value in values.items()}
        name_form = TableNameForm(data)
        forms = [NewColumnForm(data, index=i, source=c) for i, c in enumerate(scan.columns)]
        self.context |= {"name_form": name_form, "column_forms": forms}
        if not all([name_form.is_valid(), *(f.is_valid() for f in forms)]):
            raise StructureError(_first_problem([name_form, *forms]))
        used = [f for f in forms if not f.cleaned_data["skip"]]
        if not used:
            raise StructureError("Import at least one column.")
        name = name_form.cleaned_data["table"]
        create = pg.plan_create(
            self.target.schema,
            name,
            [f.column() for f in used],
            [f.cleaned_data["name"] for f in used if f.cleaned_data["primary_key"]],
        )
        columns = tuple((f.index, f.cleaned_data["name"]) for f in used)
        return Plan(self.target.schema, name, columns, pg.texts(self.conn, create))

    def _plan_existing(self, scan: Scan, data) -> Plan:
        columns = [c for c in self.rel.columns if not c.generated]
        choices = [(c.name, f"{c.name} ({c.type})") for c in columns]
        if data is None:
            guesses = _match([c.name for c in scan.columns], [c.name for c in columns])
            data = {f"col{i}-target": name for i, name in enumerate(guesses)}
        forms = [
            TargetForm(data, index=i, source=c, columns=choices) for i, c in enumerate(scan.columns)
        ]
        self.context["column_forms"] = forms
        if not all([f.is_valid() for f in forms]):
            raise StructureError(_first_problem(forms))
        used = [(f.index, f.cleaned_data["target"]) for f in forms if f.cleaned_data["target"]]
        if not used:
            raise StructureError("Choose where at least one column goes.")
        seen = set()
        for _, name in used:
            if name in seen:
                raise StructureError(f"Two columns of the file go to {name}.")
            seen.add(name)
        return Plan(self.rel.schema, self.rel.name, tuple(used))

    async def _import(self, upload: Upload, plan: Plan, fmt: Format, scan: Scan):
        if not uploads.take(upload):
            self.context["errors"].append(GONE)
            return None
        kept = True
        try:
            count = await csvimport.run(
                self.conn,
                plan,
                upload.path,
                fmt,
                len(scan.columns),
                timeout_ms=settings.TUSK_MAX_STATEMENT_TIMEOUT_MS,
            )
            kept = False
        except CsvError as exc:
            reasons = [str(exc)]
        except pg.StatementFailed as exc:
            reasons = _failure_message(exc)
            self.context["failed"] = exc.index
        except psycopg.errors.QueryCanceled:
            seconds = settings.TUSK_MAX_STATEMENT_TIMEOUT_MS // 1000
            reasons = [f"It took longer than {seconds} seconds and was cancelled."]
        except psycopg.OperationalError:
            raise
        except psycopg.Error as exc:
            reasons = [csvimport.failure_message(exc)]
            self.context["failed"] = len(plan.create)
        finally:
            if kept:
                uploads.put_back(upload)
        if kept:
            self.context["errors"] += ["Nothing was imported.", *reasons]
            return None
        uploads.remove(upload)
        rows = "1 row" if count == 1 else f"{count:,} rows"
        await arecord(
            self.request,
            Action.IMPORTED,
            profile=self.target.profile,
            database=self.target.db,
            detail=f"{rows} into {plan.schema}.{plan.table}{' (new)' if plan.create else ''}",
        )
        messages.success(self.request, f"Imported {rows} into {plan.table}.")
        after = Target(self.target.profile, self.target.db, plan.schema, plan.table)
        return _redirect(self.request, after.url("browser:table"))

    async def _render_options(self):
        if self.request.htmx:
            return TemplateResponse(self.request, "importer/_options.html", self.context)
        return await self._render("importer/options.html", self.context)

    async def _render(self, template: str, context: dict):
        context["sidebar"] = await sidebar_context(
            self.request, self.conn, self.target, open_schema=self.target.schema
        )
        return TemplateResponse(self.request, template, context)


def _first_problem(forms: list) -> str:
    """The first error in these forms, said so that it makes sense on its own."""
    form = next(f for f in forms if f.errors)
    name, errors = next(iter(form.errors.items()))
    source = getattr(form, "source", None)
    place = f"{source.name or 'Unnamed column'}, " if source else ""
    return f"{place}{form.fields[name].label or name.replace('_', ' ')}: {errors[0]}"


def _match(names: list[str], targets: list[str]) -> list[str]:
    """The table column for each of the file's: by name, whatever its case and
    spacing. If no name fits, by position."""
    left = {csvimport.simple_name(t, t): t for t in reversed(targets)}
    found = [left.pop(csvimport.simple_name(n, n), "") for n in names]
    if any(found):
        return found
    return [targets[i] if i < len(targets) else "" for i in range(len(names))]
