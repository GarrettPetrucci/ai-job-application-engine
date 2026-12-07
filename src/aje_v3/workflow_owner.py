"""Exclusive interactive ownership shared by the desktop and local dashboard."""
from contextlib import contextmanager
import os


class WorkspaceBusy(ValueError):
    pass


@contextmanager
def workflow_owner(workspace):
    workspace.root.mkdir(parents=True, exist_ok=True)
    with workspace.path('interactive-owner.lock').open('a+b') as lock:
        lock.seek(0)
        if os.name == 'nt':
            import msvcrt
            acquire = lambda: msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            release = lambda: msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            acquire = lambda: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            release = lambda: fcntl.flock(lock, fcntl.LOCK_UN)
        try:
            acquire()
        except OSError:
            raise WorkspaceBusy('This workspace is already open in Job Engine. Continue in its owning window.') from None
        try:
            yield
        finally:
            release()
