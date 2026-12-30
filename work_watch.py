"""Legacy watch entry points. The web gate can run without the scanner."""
import os
import time
from watch import core, events
from watch.api import install
from watch.core import (TRANSITIONS, LUNCH_MS, VERIFY_MS, REMINDER_MS, WARNING_MS,
                        INBOX_ROLE, HOUR, DAY, init, now_ms, shift_window, enabled,
                        session_user, guard, record_mark, touch, shift, epoch, current,
                        cache_dir, latest, remember, pulse, stop, stop_many)
from watch.events import inbox_allowed, audiences, emit

# Preserve the frozen clock used by offline audits and the configurable inbox role.
core.clock = lambda: now_ms()
events.recipient_role = lambda: INBOX_ROLE


def inactivity_level(elapsed, covered):
    from watch import scanner
    return scanner.inactivity_level(elapsed, covered)


def calls(db, active, routes, now, parse_time):
    from watch import scanner
    return scanner.calls(db, active, routes, now, parse_time)


def scan(db, routes, parse_time):
    from watch import scanner
    return scanner.scan(db, routes, parse_time, read_calls=calls)


def statistics(db, people, lo, hi, *, routes=None, parse_time=None):
    from watch import scanner
    return scanner.statistics(db, people, lo, hi, routes=routes, parse_time=parse_time)


def busy(db):
    from watch import scanner
    return scanner.busy(db)


def serve(app, get_db, routes, parse_time, *, enforce=None):
    from watch import scanner
    def periodic(db):
        from staff import handover, rechecks
        rechecks.scan(db)
        handover.scan_expired_requests(db)
        if enforce:
            enforce(db)
    return scanner.serve(app, get_db, routes, parse_time, is_busy=busy, tick=scan,
                         enforce=periodic)
