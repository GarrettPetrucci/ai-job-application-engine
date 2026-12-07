"""Track authorized dashboard tabs and securely reopen a running workspace."""
from contextlib import contextmanager
import hmac
import http.client
import json
import os
import re
import secrets
from threading import Lock
from time import monotonic
from pathlib import Path


CLOSE_GRACE = 15
STARTUP_GRACE = 60
GRANT_LIFETIME = 45
IDENTIFIER = re.compile(r'[A-Za-z0-9_-]{43}')


class DashboardPresence:
    def __init__(self, *, clock=monotonic):
        self.clock = clock
        self.lock = Lock()
        self.tabs = set()
        self.grants = {}
        self.deadline = self.clock() + STARTUP_GRACE
        self.last_tick = self.clock()

    def grant(self):
        with self.lock:
            now = self.clock()
            self.grants = {key: end for key, end in self.grants.items() if end > now}
            grant = secrets.token_urlsafe(32)
            self.grants[grant] = now + GRANT_LIFETIME
            self.deadline = max(self.deadline, now + GRANT_LIFETIME)
            return grant

    def redeem(self, grant):
        with self.lock:
            now = self.clock()
            if self.grants.pop(grant, 0) <= now:
                return False
            self.deadline = max(self.deadline, now + CLOSE_GRACE)
            return True

    @contextmanager
    def tab(self):
        connection = object()
        with self.lock:
            self.tabs.add(connection)
        try:
            yield
        finally:
            with self.lock:
                self.tabs.remove(connection)
                if not self.tabs:
                    self.deadline = max(self.clock() + CLOSE_GRACE, max(self.grants.values(), default=0))

    def expired(self):
        with self.lock:
            now = self.clock()
            if now - self.last_tick >= CLOSE_GRACE:
                # Let Chrome reconnect after sleep or a suspended Python process.
                self.deadline = max(self.deadline, now + CLOSE_GRACE)
            self.last_tick = now
            return not self.tabs and now >= self.deadline


def _proof(key, *parts):
    return hmac.digest(key, '\n'.join(parts).encode('ascii'), 'sha256').hex()


def _process_stamp(pid):
    if not isinstance(pid, int) or not 0 < pid < 2**31:
        return None
    if os.name == 'nt':
        from .browser_recovery import windows_process_info
        return windows_process_info(pid)[0]
    try:
        return Path(f'/proc/{pid}/stat').read_text(encoding='ascii').rsplit(')', 1)[1].split()[19]
    except (OSError, IndexError):
        return None
