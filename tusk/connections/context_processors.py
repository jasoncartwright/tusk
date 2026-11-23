def connections(request):
    """The signed-in user's saved connections, for the default sidebar.

    A lazy queryset: it only hits the database on pages that list it.
    """
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return {}
    from .models import ConnectionProfile

    return {"saved_connections": ConnectionProfile.objects.filter(owner=user)}
