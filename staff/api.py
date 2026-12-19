"""Register staff services without importing the Flask application or starting workers."""


def install(app, get_db, login_required, admin_required, lock, permissions):
    from . import documents, routes
    routes.install(app, get_db, login_required, lock, permissions)
    documents.install(app, get_db, admin_required, lock)
