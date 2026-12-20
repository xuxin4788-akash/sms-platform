"""Register settings endpoints without a blueprint prefix."""
from . import routes


def install(app, deps):
    return routes.install(app, deps)
