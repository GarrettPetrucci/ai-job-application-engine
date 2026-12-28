"""Exclusive interactive ownership shared by the desktop and local dashboard."""
from contextlib import contextmanager
import os
import re


class WorkspaceBusy(ValueError):
    pass


def legacy_gui_running():
    """Recognize the old engine launch command, never unrelated Python processes."""
    from .browser_recovery import windows_process_info
    from .existing_window import process_ancestors, windows_processes
    processes = windows_processes() or {}
    ancestors = process_ancestors(os.getpid(), processes)
    for pid, (_, exe) in processes.items():
        if pid in ancestors or exe not in {'python.exe', 'pythonw.exe', 'ai-job-engine.exe'}:
            continue
        _, command = windows_process_info(pid, command=True)
        if command and re.search(r'(?:-m\s+ai_job_engine|ai-job-engine\.exe)\b.*\s+gui(?:\s|$)', command, re.I):
            return True
    return False


@contextmanager
def workflow_owner(workspace, *, check_legacy=False):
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
            if check_legacy and legacy_gui_running():
                raise ValueError('An existing Job Engine desktop GUI is open. Finish its browser work and exit it before starting the dashboard.')
            yield
        finally:
            release()
