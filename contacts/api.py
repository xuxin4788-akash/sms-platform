"""Register contacts endpoints directly to preserve Flask endpoint names."""
from types import SimpleNamespace

from . import routes, cleanup


def install(app, deps):
    return SimpleNamespace(**vars(routes.install(app, deps)), **vars(cleanup.install(app, deps)))
