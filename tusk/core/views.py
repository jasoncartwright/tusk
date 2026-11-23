from tusk.connections.views import connection_list


def home(request):
    """The start page is the list of saved connections."""
    return connection_list(request)
