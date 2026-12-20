"""Register the original Flask endpoints and expose the same worker entry points."""
from types import SimpleNamespace

from . import dispatch, dr, records, routes, shortlinks


def install(app, deps):
    links = shortlinks.install(app, deps)
    delivery = dispatch.install(app, deps, links)
    receipts = dr.install(app, deps, delivery)
    history = records.install(app, deps)
    views = routes.install(app, deps, delivery, receipts)
    return SimpleNamespace(**vars(links), **vars(delivery), **vars(receipts),
                           **vars(history), **vars(views))
