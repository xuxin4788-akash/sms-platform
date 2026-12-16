"""One GetBill job per app container, shared by Gunicorn and docker compose exec."""
import fcntl
import json
import os
from pathlib import Path
import threading
import time

LOCK = Path('/tmp/sms-infinity-refresh.lock')
COOLDOWN = 60


def _claim(start):
    # Keep this descriptor open until the job ends. A killed worker releases
    # the kernel lock automatically, including on the CLI timeout path.
    fd = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    stream = os.fdopen(fd, 'r+')
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            stream.close()
            return None, {'state': 'running'}
        try:
            previous = json.loads(stream.read())
        except ValueError:
            previous = {}
        if not start or 0 <= time.time() - previous.get('finished', 0) < COOLDOWN:
            stream.close()
            return None, previous or {'state': 'unavailable'}
        # A worker exit before commit must not report an earlier success.
        stream.seek(0)
        stream.truncate()
        return stream, None
    except Exception:
        stream.close()
        raise


def _run(api, stream):
    import infinity_archive
    failed = []
    with stream:
        status = 'unavailable'
        try:
            with api.app.app_context():
                result = infinity_archive.sync(api, failed)
                status = 'partial' if result else 'complete'
                return result
        except Exception as exc:
            api.app.logger.error('Infinity archive refresh failed (%s)', type(exc).__name__)
            return 1
        finally:
            stream.seek(0)
            stream.truncate()
            json.dump(dict(state=status, finished=time.time(), failed=failed), stream)


def scheduled(api):
    stream, previous = _claim(True)
    if stream is None:
        print('Infinity shared refresh:', previous['state'], flush=True)
        return int(previous['state'] in ('partial', 'unavailable'))
    return _run(api, stream)


def request_update(api, start, country, began):
    stream, result = _claim(start)
    if stream is not None:
        try:
            threading.Thread(target=_run, args=(api, stream), daemon=True,
                             name='infinity-refresh').start()
        except Exception:
            stream.close()
            raise
        return 'running', None
    # If the archive changed during this read, fetch once more after commit.
    if result.get('finished', 0) >= began:
        return 'running', None
    if result['state'] == 'partial' and country and country not in result['failed']:
        return 'complete', result['finished']
    return result['state'], result.get('finished')
