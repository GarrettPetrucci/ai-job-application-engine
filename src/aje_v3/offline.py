"""Offline-only adapters for document verification and retained browser ownership."""
from contextlib import contextmanager
from hashlib import sha256
from threading import local
import json
import sys

from docx import Document


class ChatGPTUnavailable(ValueError):
    """A writer is unavailable at the synthetic service boundary."""


def fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def verify_fixture_documents(engine, app_id, owner, run_id):
    paths = engine.document_paths(app_id, owner, readable=False, run_id=run_id)
    required = {"resume", "cover_letter"}
    return required.issubset(paths) and all(
        any(paragraph.text.strip() for paragraph in Document(paths[kind]).paragraphs)
        for kind in required
    )


class FixtureReview:
    def __init__(self, engine):
        self.engine = engine

    def _owner(self, owner):
        selected = getattr(self.engine, "_retained_browser_selection", None)
        controller = getattr(selected, "controller", None) or getattr(self.engine, "_employer", None)
        if not controller or not controller.session_id or not controller.browser:
            raise ValueError("No retained fixture form is available.")
        session = self.engine.db.employer_session(controller.session_id, owner)
        return session, controller.browser, json.loads(session["details_json"])

    def _install_ack_recorder(self, browser, attempt, phase):
        # The local button emits the only completion signal. Receipt matching
        # still takes place through the original email reconciliation path.
        return None


_runtime = local()


@contextmanager
def playwright_startup():
    # Windows asyncio creates its internal wakeup socketpair on an ephemeral
    # loopback listener before starting the Playwright driver.
    _runtime.starting = True
    try:
        yield
    finally:
        _runtime.starting = False


class OfflineNetwork:
    """Process-level Python TCP guard for the CLI's explicitly bound servers."""
    def __init__(self):
        self.ports = set()
        sys.addaudithook(self._audit)

    def _audit(self, event, args):
        if event == "socket.connect":
            address = args[1]
            if (not isinstance(address, tuple) or address[0] != "127.0.0.1"
                    or (address[1] not in self.ports and not getattr(_runtime, 'starting', False))):
                raise PermissionError("Offline portfolio blocked an outbound socket connection.")
        elif event in {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"}:
            if args[0] not in ("127.0.0.1", None):
                raise PermissionError("Offline portfolio blocked external name resolution.")
        elif event in {"socket.sendto", "socket.getnameinfo"}:
            raise PermissionError("Offline portfolio blocked datagrams and socket name queries.")


def disabled_transport(*args, **kwargs):
    raise PermissionError("No live HTTP transport is available in the portfolio.")
