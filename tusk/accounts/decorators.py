import functools

from django.http import Http404


def admin_required(view):
    """Only for administrators. To anyone else the page doesn't exist.

    An administrator is a user with Django's ``is_superuser``, which is what
    ``ensure_user`` and ``createsuperuser`` have always made.
    """

    @functools.wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_superuser:
            raise Http404
        return view(request, *args, **kwargs)

    return wrapper
