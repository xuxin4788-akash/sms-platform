"""Host maintenance. Only the verified backup service invokes expire."""
import argparse
import calendar
import fcntl
import hashlib
import os
from pathlib import Path
import re
import stat
import time

DAILY = Path('/opt/sms-platform-backup/daily')
DAY = 86400


def regular(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size > 0


def verify(path, checksum):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    if checksum.read_bytes() != f'{digest.hexdigest()}  {path}\n'.encode():
        raise ValueError(f'Checksum mismatch, retention stopped: {path}')


def retention(directory, now, apply=False):
    if directory.resolve(strict=True) != directory:
        raise ValueError('Unexpected backup directory link')
    with (directory / 'backup.lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pairs = []
        for path in directory.iterdir():
            if not re.fullmatch(r'[0-9]{8}T[0-9]{6}Z-[A-Za-z0-9]{8}\.dump', path.name):
                continue
            checksum = path.with_suffix('.dump.sha256')
            if not regular(path) or not regular(checksum):
                continue
            stamp = calendar.timegm(time.strptime(path.name[:16], '%Y%m%dT%H%M%SZ'))
            if stamp > now:
                raise ValueError('Future backup timestamp')
            pairs.append((stamp, path, checksum))
        pairs.sort(reverse=True)
        if not pairs or now - pairs[0][0] > DAY:
            raise ValueError('No recent verified backup, retention stopped')
        verify(*pairs[0][1:])
        # Keep at least two generations even after a prolonged outage.
        expired = [(p, c) for stamp, p, c in pairs[2:]
                   if max(stamp, p.stat().st_mtime, c.stat().st_mtime) < now - 14 * DAY
                   and not os.path.lexists(str(p) + '.keep')]
        for path, checksum in expired:
            verify(path, checksum)
        print('Latest verified:', pairs[0][1].name, 'Expired:', len(expired))
        for path, checksum in expired:
            print('Expire' if apply else 'Would expire', path.name)
            if apply:
                path.unlink()
                checksum.unlink()
        return len(expired)


def level(percent):
    return 2 if percent >= 90 else 4 if percent >= 75 else 6


def disk():
    worst = 6
    for path in ('/', DAILY):
        fs = os.statvfs(path)
        used = fs.f_blocks - fs.f_bfree
        percent = 100 * used / (used + fs.f_bavail)
        priority = level(percent)
        worst = min(worst, priority)
        label = {2: 'CRITICAL', 4: 'WARNING', 6: 'OK'}[priority]
        print(f'<{priority}>SMS disk {label} {path} {percent:.2f}%', flush=True)
    return worst


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['preview', 'expire', 'disk'])
    action = parser.parse_args().action
    if action == 'disk':
        raise SystemExit(int(disk() == 2))
    retention(DAILY, time.time(), action == 'expire')
