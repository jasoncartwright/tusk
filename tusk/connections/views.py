from asgiref.sync import sync_to_async
from django.contrib import messages
from django.http import HttpResponseNotAllowed
from django.shortcuts import aget_object_or_404, get_object_or_404, redirect, render
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from tusk.core.pg.editor import sessions
from tusk.core.pg.pool import pools, vault

from . import services
from .forms import ConnectionProfileForm, PasswordPromptForm
from .models import ConnectionProfile

# Errors in these stop a connection test; a missing name doesn't.
FIELDS_TO_CONNECT = ("host", "port", "database", "username", "url", "ssl_root_cert")


def connection_list(request):
    profiles = ConnectionProfile.objects.filter(owner=request.user)
    return render(request, "connections/list.html", {"profiles": profiles})


@sensitive_post_parameters("password", "url")
def connection_create(request):
    form = ConnectionProfileForm(request.POST or None, owner=request.user)
    if request.method == "POST" and form.is_valid():
        profile = form.save()
        messages.success(request, f"Saved “{profile.name}”.")
        return redirect("browser:home", profile.pk)
    return render(request, "connections/form.html", {"form": form, "profile": None})


@sensitive_post_parameters("password", "url")
def connection_edit(request, pk):
    profile = get_object_or_404(ConnectionProfile, pk=pk, owner=request.user)
    form = ConnectionProfileForm(request.POST or None, instance=profile, owner=request.user)
    if request.method == "POST" and form.is_valid():
        profile = form.save()
        # The saved version changed, so the next request opens a fresh pool.
        vault.forget(request.user.pk, profile.pk)
        messages.success(request, f"Saved “{profile.name}”.")
        return redirect("connections:list")
    return render(request, "connections/form.html", {"form": form, "profile": profile})


@require_POST
async def connection_delete(request, pk):
    user = await request.auser()
    profile = await aget_object_or_404(ConnectionProfile, pk=pk, owner=user)
    name = profile.name
    await pools.close_profile(user.pk, profile.pk)
    await sessions.close_where(user.pk, profile.pk)
    vault.forget(user.pk, profile.pk)
    await profile.adelete()
    messages.success(request, f"Deleted “{name}”.")
    return redirect("connections:list")


@require_POST
@sensitive_post_parameters("password", "url")
async def connection_test(request, pk=None):
    """Try the values currently in the form (saved or not), via HTMX."""
    user = await request.auser()
    instance = None
    if pk is not None:
        instance = await aget_object_or_404(ConnectionProfile, pk=pk, owner=user)
    form = ConnectionProfileForm(request.POST, instance=instance, owner=user)
    # Validation touches the database (unique name), so run it in a thread.
    valid = await sync_to_async(form.is_valid)()
    if not valid:
        fields = [f for f in FIELDS_TO_CONNECT if f in form.errors]
        if fields:
            return TemplateResponse(
                request,
                "connections/_test_result.html",
                {"result": services.TestResult(False, "Fix the highlighted fields first.")},
            )
    profile = form.instance
    password = form.cleaned_data.get("password") or None
    if profile.ask_password and not password:
        return TemplateResponse(
            request,
            "connections/_test_result.html",
            {"result": services.TestResult(False, "Type the password to test; it won't be saved.")},
        )
    result = await services.test_connection(profile, password)
    return TemplateResponse(request, "connections/_test_result.html", {"result": result})


@sensitive_post_parameters("password")
async def connection_unlock(request, pk):
    """Ask for the password of an "ask every time" profile."""
    user = await request.auser()
    profile = await aget_object_or_404(ConnectionProfile, pk=pk, owner=user)
    next_url = request.POST.get("next") or request.GET.get("next") or ""
    if not url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        next_url = ""
    next_url = next_url or reverse("browser:home", args=[profile.pk])
    if not profile.ask_password:
        return redirect(next_url)

    error = ""
    form = PasswordPromptForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        password = form.cleaned_data["password"]
        result = await services.test_connection(profile, password)
        if result.ok:
            await pools.close_profile(user.pk, profile.pk)
            vault.put(user.pk, profile.pk, password)
            return redirect(next_url)
        error = result.message
    elif request.method not in ("GET", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])
    return TemplateResponse(
        request,
        "connections/unlock.html",
        {"profile": profile, "form": form, "error": error, "next": next_url},
    )


@require_POST
async def connection_disconnect(request, pk):
    user = await request.auser()
    profile = await aget_object_or_404(ConnectionProfile, pk=pk, owner=user)
    await pools.close_profile(user.pk, profile.pk)
    await sessions.close_where(user.pk, profile.pk)
    vault.forget(user.pk, profile.pk)
    messages.info(request, f"Disconnected from “{profile.name}”.")
    return redirect("connections:list")


async def mark_used(profile: ConnectionProfile) -> None:
    now = timezone.now()
    if profile.last_used_at is None or (now - profile.last_used_at).total_seconds() > 60:
        # update() leaves updated_at alone, so the pool key doesn't change.
        await ConnectionProfile.objects.filter(pk=profile.pk).aupdate(last_used_at=now)
