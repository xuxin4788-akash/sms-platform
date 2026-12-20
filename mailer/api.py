"""Bind the mail services once per Flask app and keep the original endpoints."""
from types import SimpleNamespace

from . import config, feedback, queue, routes


def install(app, deps):
    settings = config.install(app, deps)
    replies = feedback.install(app, deps, settings)
    delivery = queue.install(app, deps, settings, replies)
    routes.install(app, deps, settings, replies, delivery)
    return SimpleNamespace(**vars(settings), **vars(replies), **vars(delivery))
