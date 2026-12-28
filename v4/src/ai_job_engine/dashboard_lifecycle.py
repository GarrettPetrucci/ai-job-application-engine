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


class DashboardRendezvous:
    """Per-process proof stored under the same account and workspace lock."""
    def __init__(self, workspace, port, applicant):
        self.root = workspace.root
        self.record = workspace.path('dashboard-launch.bin')
        self.port = port
        self.applicant = applicant
        self.key = secrets.token_bytes(32)

    @contextmanager
    def publish(self):
        stamp = _process_stamp(os.getpid())
        data = json.dumps(dict(root=str(self.root), port=self.port, applicant=self.applicant,
                               pid=os.getpid(), stamp=stamp, key=self.key.hex())).encode('utf-8')
        if os.name == 'nt':
            from .chatgpt import dpapi
            data = dpapi(data)
        temporary = self.record.with_name('dashboard-launch-' + secrets.token_hex(8) + '.tmp')
        try:
            with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as handle:
                handle.write(data)
            os.replace(temporary, self.record)
            try:
                yield
            finally:
                self.record.unlink(missing_ok=True)
        finally:
            temporary.unlink(missing_ok=True)

    def respond(self, nonce, proof, issue_grant):
        if not isinstance(nonce, str) or not IDENTIFIER.fullmatch(nonce):
            return None
        if not isinstance(proof, str) or not re.fullmatch('[a-f0-9]{64}', proof):
            return None
        if not hmac.compare_digest(proof, _proof(self.key, 'open', nonce)):
            return None
        grant = issue_grant()
        return {'grant': grant, 'proof': _proof(self.key, 'granted', nonce, grant)}

    def existing_url(self):
        from .chatgpt import CredentialStorageError
        try:
            stat = self.record.stat()
            if stat.st_size > 65536 or os.name != 'nt' and (stat.st_uid != os.getuid() or stat.st_mode & 0o077):
                return None
            data = self.record.read_bytes()
            if os.name == 'nt':
                from .chatgpt import dpapi
                data = dpapi(data, decrypt=True)
            data = json.loads(data)
            if (data['root'] != str(self.root) or data['port'] != self.port
                    or self.applicant and data['applicant'] != self.applicant
                    or not data['stamp'] or data['stamp'] != _process_stamp(data['pid'])):
                return None
            key = bytes.fromhex(data['key'])
            nonce = secrets.token_urlsafe(32)
            connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=2)
            try:
                body = json.dumps({'nonce': nonce, 'proof': _proof(key, 'open', nonce)})
                connection.request('POST', '/internal/reopen', body, {'Content-Type': 'application/json'})
                response = connection.getresponse()
                if response.status != 200:
                    return None
                reply = json.loads(response.read(2048))
            finally:
                connection.close()
            grant, proof = reply['grant'], reply['proof']
            if IDENTIFIER.fullmatch(grant) and hmac.compare_digest(proof, _proof(key, 'granted', nonce, grant)):
                return f'http://127.0.0.1:{self.port}/#launch={grant}'
        except (OSError, ValueError, KeyError, TypeError, IndexError, http.client.HTTPException, CredentialStorageError):
            return None
        return None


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
