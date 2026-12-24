"""Single-host background runner. Importing this module has no startup effects."""
import fcntl
import importlib
import os
from pathlib import Path
import signal
import threading
from types import SimpleNamespace


def cleanup_cache(application):
    with application.app.app_context():
        db = application.get_db()
        deleted = db.execute('DELETE FROM stats_cache WHERE expires_at < ?',
                             (application._now_ts(),)).rowcount
        db.commit()
        return deleted


def serve(application, stop):
    threads = application.start_background_jobs(stop)
    from staff.retention import daily
    from staff.handover import daily as handovers
    last_handover = None
    last_sweep = None
    minute = 0
    try:
        while not stop.wait(60):
            if any(not t.is_alive() for t in threads if t.name != 'sms-billing-autorecompute'):
                raise RuntimeError('A recurring background job stopped')
            try:
                last_handover = handovers(application, last_handover)
            except Exception:
                application.app.logger.warning("Staff handover unavailable, retrying next minute")
            minute = (minute + 1) % 15
            if minute != 1:
                continue
            try:
                cleanup_cache(application)
            except Exception:
                application.app.logger.exception('Stats cache cleanup failed')
            try:
                last_sweep = daily(application,stop,last_sweep)
            except Exception:
                application.app.logger.warning('Staff retention unavailable')
    finally:
        stop.set()
        for thread in threads:
            thread.join()


def main():
    os.environ['ENABLE_IN_PROCESS_WORKERS'] = '0'
    if os.getenv('DATABASE_URL') and os.getenv('SMS_DB_MODE') != 'runtime':
        raise RuntimeError('Dedicated PostgreSQL worker requires SMS_DB_MODE=runtime')
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    # Same named volume as web, distinct from the work-watch scanner lease.
    directory = Path(os.getenv('WATCH_STATE_DIR') or 'instance')
    directory.mkdir(parents=True, exist_ok=True)
    with (directory/'background.lock').open('a') as lease:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        application = importlib.import_module('app')
        if not stop.is_set():
            serve(SimpleNamespace(app=application.app, get_db=application.get_db,
                                  _now_ts=application._now_ts,
                                  start_background_jobs=application.start_background_jobs), stop)


if __name__ == '__main__':
    main()
