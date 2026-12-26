from urllib.parse import urlencode

from asgiref.sync import async_to_sync, sync_to_async
from django.contrib import messages
from django.http import Http404, HttpResponseBadRequest, HttpResponseNotAllowed
from django.shortcuts import redirect, render
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST

from tusk.audit.services import Action, arecord, record
from tusk.core.pg.pool import pools, vault
from tusk.core.pg.tunnel import (
    HostKeyUntrusted,
    TunnelError,
    clean_host_key,
    fingerprint,
    temporary,
)

from . import access, services
from .forms import ConnectionProfileForm, PasswordPromptForm, ShareForm
from .models import ConnectionProfile, ConnectionShare

# Errors in these stop a connection test; a missing name doesn't.
FIELDS_TO_CONNECT = (
    "host",
    "port",
    "database",
    "username",
    "url",
    "ssl_root_cert",
    "ssl_client_cert",
    "ssl_client_key",
    "ssh_host",
    "ssh_port",
    "ssh_username",
    "ssh_password",
    "ssh_private_key",
)
# Kept out of error reports.
SECRETS = (
    "password",
    "url",
    "ssl_client_key",
    "ssl_client_key_passphrase",
    "ssh_password",
    "ssh_private_key",
    "ssh_key_passphrase",
)


def connection_list(request):
    context = {
        "profiles": access.usable(request.user),
        "can_share": access.has_colleagues(request.user),
    }
    return render(request, "connections/list.html", context)


@sensitive_post_parameters(*SECRETS)
def connection_create(request):
    form = ConnectionProfileForm(request.POST or None, owner=request.user)
    if request.method == "POST" and form.is_valid():
        profile = form.save()
        record(request, Action.CONNECTION_ADDED, profile=profile, detail=profile.address)
        messages.success(request, f"Saved “{profile.name}”.")
        return redirect("browser:home", profile.pk)
    return render(request, "connections/form.html", {"form": form, "profile": None})


@sensitive_post_parameters(*SECRETS)
def connection_edit(request, pk):
    profile = access.get_owned(request.user, pk)
    form = ConnectionProfileForm(request.POST or None, instance=profile, owner=request.user)
    if request.method == "POST" and form.is_valid():
        profile = form.save()
        # The saved version changed, so the next request opens a fresh pool.
        # Nobody's typed password may go to what could be another server.
        vault.forget(None, profile.pk)
        record(request, Action.CONNECTION_CHANGED, profile=profile, detail=profile.address)
        messages.success(request, f"Saved “{profile.name}”.")
        return redirect("connections:list")
    return render(request, "connections/form.html", {"form": form, "profile": profile})


@require_POST
async def connection_delete(request, pk):
    user = await request.auser()
    profile = await access.aget_owned(user, pk)
    name = profile.name
    # Deleted first, so nobody can open it again while theirs is closing.
    await profile.adelete()
    await services.close(None, pk)
    await arecord(request, Action.CONNECTION_DELETED, profile=profile)
    messages.success(request, f"Deleted “{name}”.")
    return redirect("connections:list")


@require_POST
@sensitive_post_parameters(*SECRETS)
async def connection_test(request, pk=None):
    """Try the values currently in the form (saved or not), via HTMX."""
    user = await request.auser()
    instance = None
    if pk is not None:
        # Only the owner: the form's address may differ from the saved one,
        # and this sends it the saved password.
        instance = await access.aget_owned(user, pk)
    data = request.POST.copy()
    # The button under an SSH fingerprint: test again, trusting that key.
    if trusted := data.get("trust_host_key", ""):
        data["ssh_host_key"] = trusted
    form = ConnectionProfileForm(data, instance=instance, owner=user)
    # Validation touches the database (unique name), so run it in a thread.
    valid = await sync_to_async(form.is_valid)()
    if not valid:
        fields = [f for f in FIELDS_TO_CONNECT if f in form.errors]
        if fields:
            return TemplateResponse(
                request,
                "connections/_test_result.html",
                {"result": services.TestResult(False, form.errors[fields[0]][0])},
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
    context = {"result": result, "trusted": profile.ssh_host_key if trusted else ""}
    return TemplateResponse(request, "connections/_test_result.html", context)


def _next_url(request, profile: ConnectionProfile) -> str:
    """Where to go afterwards: a page on this site, or the profile's own."""
    url = request.POST.get("next") or request.GET.get("next") or ""
    if url_has_allowed_host_and_scheme(
        url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return url
    return reverse("browser:home", args=[profile.pk])


def host_key_url(profile: ConnectionProfile, next_url: str) -> str:
    url = reverse("connections:host_key", args=[profile.pk])
    return f"{url}?{urlencode({'next': next_url})}"


@require_http_methods(["GET", "POST"])
async def connection_host_key(request, pk):
    """Show the SSH server's key and ask whether to trust it.

    The key that is saved is the one that was on the page, and it's compared
    with the server's again on the next connection.
    """
    user = await request.auser()
    profile = await access.aget_usable(user, pk)
    next_url = _next_url(request, profile)
    if not profile.use_ssh:
        return redirect(next_url)
    if request.method == "POST":
        if not profile.is_mine:
            raise Http404
        try:
            profile.ssh_host_key = clean_host_key(request.POST.get("host_key", ""))
        except ValueError:
            return HttpResponseBadRequest("That isn't an SSH public key.")
        await profile.asave(update_fields=["ssh_host_key", "updated_at"])
        await arecord(
            request,
            Action.HOST_KEY_TRUSTED,
            profile=profile,
            detail=f"{profile.ssh_host}, {fingerprint(profile.ssh_host_key)}",
        )
        return redirect(next_url)
    untrusted, error = None, ""
    try:
        async with temporary(profile.tunnel_spec()):
            return redirect(next_url)
    except HostKeyUntrusted as exc:
        untrusted = exc
    except TunnelError as exc:
        error = str(exc)
    return TemplateResponse(
        request,
        "connections/host_key.html",
        {"profile": profile, "untrusted": untrusted, "error": error, "next": next_url},
    )


@sensitive_post_parameters("password")
async def connection_unlock(request, pk):
    """Ask for the password of an "ask every time" profile."""
    user = await request.auser()
    profile = await access.aget_usable(user, pk)
    next_url = _next_url(request, profile)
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
        if result.untrusted:
            return redirect(host_key_url(profile, request.get_full_path()))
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
    profile = await access.aget_usable(user, pk)
    await services.disconnect(profile)
    messages.info(request, f"Disconnected from “{profile.name}”.")
    return redirect("connections:list")


def connection_share(request, pk):
    """Choose who else may use a connection."""
    profile = access.get_owned(request.user, pk)
    form = ShareForm(request.POST or None, profile=profile)
    if request.method == "POST" and form.is_valid():
        changed = access.set_shares(profile, form.wanted())
        for person in form.people:
            if person.pk not in changed:
                continue
            level = changed[person.pk]
            # What they have open was opened under the old rules.
            async_to_sync(services.close)(person.pk, profile.pk)
            how = ConnectionShare.Access(level).label.lower() if level else "no access"
            detail = f"{person.get_username()}: {how}"
            record(request, Action.CONNECTION_SHARED, profile=profile, detail=detail)
        messages.success(request, f"Sharing saved for “{profile.name}”.")
        return redirect("connections:list")
    return render(request, "connections/share.html", {"form": form, "profile": profile})


async def mark_used(profile: ConnectionProfile) -> None:
    now = timezone.now()
    if profile.last_used_at is None or (now - profile.last_used_at).total_seconds() > 60:
        # update() leaves updated_at alone, so the pool key doesn't change.
        await ConnectionProfile.objects.filter(pk=profile.pk).aupdate(last_used_at=now)
