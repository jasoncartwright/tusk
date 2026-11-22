from tusk import __version__


def tusk(request):
    return {"tusk_version": __version__}
