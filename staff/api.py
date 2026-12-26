"""Register staff services without importing the Flask application or starting workers."""


def install(app, get_db, login_required, admin_required, lock, permissions, write_ruling):
    from . import documents, routes, schedule
    schedule.install(app,get_db,login_required,permissions)
    routes.install(app, get_db, login_required, lock, permissions, write_ruling)
    documents.install(app, get_db, login_required, permissions)
    from . import onboarding, attachments
    attachments.install(app,get_db,login_required,permissions)
    from .risk import StaffError
    from flask import jsonify

    @app.errorhandler(StaffError)
    def staff_failure(error):
        get_db().rollback()
        return jsonify(error=error.message), error.status

    onboarding.install(app, get_db, login_required, admin_required, permissions)
