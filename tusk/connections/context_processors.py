from django.utils.functional import SimpleLazyObject


def connections(request):
    """The connections the signed-in user can use, for the default sidebar.

    Lazy: it only hits the database on pages that list them.
    """
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return {}
    from .access import usable

    return {"saved_connections": SimpleLazyObject(lambda: usable(user))}
