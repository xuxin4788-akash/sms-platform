"""Return opaque incident IDs and keep exception details in server logs."""
import secrets

from flask import jsonify


def log_error(cause, *, logger):
    error_id = secrets.token_hex(8)
    logger.error('Internal error id=%s', error_id, exc_info=(type(cause), cause, cause.__traceback__))
    return error_id


def internal_error(exc, *, logger):
    cause = getattr(exc, 'original_exception', None) or exc
    return jsonify(error='Error interno del servidor', error_id=log_error(cause, logger=logger)), 500
