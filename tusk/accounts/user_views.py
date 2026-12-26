"""The Users pages, for administrators.

An administrator never sees or sets anyone's password: a new user gets a link
to choose their own, and so does someone who forgot theirs.
"""

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from tusk.audit.services import Action, record

from . import services
from .decorators import admin_required
from .forms import NewUserForm, UserForm


@require_GET
@admin_required
def user_list(request):
    users = get_user_model().objects.order_by("username")
    return render(request, "accounts/user_list.html", {"users": users})


@require_http_methods(["GET", "POST"])
@admin_required
def user_create(request):
    form = NewUserForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        with services.as_admin(request.user):
            person = form.save()
        detail = f"{person.get_username()}, {_role(person)}"
        record(request, Action.USER_ADDED, detail=detail)
        return _show_link(request, person, new=True)
    return render(request, "accounts/user_form.html", {"form": form, "person": None})


def _someone_else(request, pk: int):
    """Another user. Nobody changes their own account here, so there is always
    an administrator left."""
    if pk == request.user.pk:
        raise Http404
    return get_object_or_404(get_user_model(), pk=pk)


@require_http_methods(["GET", "POST"])
@admin_required
def user_edit(request, pk):
    person = _someone_else(request, pk)
    form = UserForm(request.POST or None, instance=person)
    if request.method == "POST" and form.is_valid():
        if form.has_changed():
            with services.as_admin(request.user):
                person = form.save()
            if not person.is_active:
                services.shut_out(person.pk)
            state = _role(person) if person.is_active else f"{_role(person)}, can't sign in"
            record(request, Action.USER_CHANGED, detail=f"{person.get_username()}: {state}")
        messages.success(request, f"Saved {person.get_username()}.")
        return redirect("users:list")
    context = {
        "form": form,
        "person": person,
        "shared": person.connections.filter(shares__isnull=False).distinct().count(),
    }
    return render(request, "accounts/user_form.html", context)


@require_POST
@admin_required
def user_link(request, pk):
    person = _someone_else(request, pk)
    if not person.is_active:
        raise Http404
    return _show_link(request, person)


def _show_link(request, person, *, new: bool = False):
    record(request, Action.USER_LINK, detail=person.get_username())
    context = {
        "person": person,
        "link": services.sign_in_link(request, person),
        "days": settings.PASSWORD_RESET_TIMEOUT // 86400,
        "new": new,
    }
    return render(request, "accounts/user_link.html", context)


@require_POST
@admin_required
def user_delete(request, pk):
    person = _someone_else(request, pk)
    name = person.get_username()
    moved = services.delete(request.user, person)
    detail = f"{name}. Took over: {', '.join(moved)}" if moved else name
    record(request, Action.USER_DELETED, detail=detail)
    text = f"Deleted {name}."
    if moved:
        text += f" You now own what they shared: {', '.join(moved)}."
    messages.success(request, text)
    return redirect("users:list")


def _role(person) -> str:
    return "administrator" if person.is_superuser else "member"
