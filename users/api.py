"""Register users endpoints directly to preserve Flask endpoint names."""
from types import SimpleNamespace

from . import permissions, routes, batch


def install(app, deps):
    menus = permissions.install(app, deps)
    accounts = routes.install(app, deps)
    bulk = batch.install(app, deps, accounts)
    return SimpleNamespace(**vars(menus), **vars(accounts), **vars(bulk))
