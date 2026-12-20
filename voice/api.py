"""Register voice handlers directly so Flask security sees the original endpoint names."""
from types import SimpleNamespace

from . import callbacks, extensions, infinity, routes


def install(app, deps):
    provider = infinity.install(app, deps)
    pool = extensions.install(app, deps, provider)
    events = callbacks.install(app, deps, provider)
    views = routes.install(app, deps, events, pool, provider)
    return SimpleNamespace(**vars(provider), **vars(pool), **vars(events), **vars(views))
