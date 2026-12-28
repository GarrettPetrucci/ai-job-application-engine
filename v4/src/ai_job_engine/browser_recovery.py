"""Recover the saved browser slot without adopting, closing or loading a page."""
from datetime import datetime
import json
import os
import re

from .existing_window import foreground_window, process_ancestors, windows_processes


MARKER = '--ai-job-engine-session='
BROWSERS = {'chrome.exe', 'msedge.exe'}


def windows_process_info(pid, *, command=False):
    """Read a process creation stamp and, when requested, its command line."""
    if os.name!='nt':return None,None
    import ctypes as C
    from ctypes import wintypes as W
    kernel=C.WinDLL('kernel32',use_last_error=True)
    kernel.OpenProcess.argtypes=[W.DWORD,W.BOOL,W.DWORD];kernel.OpenProcess.restype=W.HANDLE
    kernel.CloseHandle.argtypes=[W.HANDLE]
    kernel.GetProcessTimes.argtypes=[W.HANDLE,*([C.POINTER(W.FILETIME)]*4)]
    handle=kernel.OpenProcess(0x1000,False,pid)
    if not handle:return None,None
    try:
        times=[W.FILETIME() for _ in range(4)]
        created=None
        if kernel.GetProcessTimes(handle,*(C.byref(t) for t in times)):
            created=(times[0].dwHighDateTime<<32)|times[0].dwLowDateTime
        if not command:return created,None
        class UnicodeString(C.Structure):
            _fields_=[('length',W.USHORT),('maximum',W.USHORT),('buffer',C.c_void_p)]
        query=C.WinDLL('ntdll').NtQueryInformationProcess
        query.argtypes=[W.HANDLE,W.ULONG,C.c_void_p,W.ULONG,C.POINTER(W.ULONG)]
        length=W.ULONG()
        query(handle,60,None,0,C.byref(length))
        if not C.sizeof(UnicodeString)<=length.value<=262144:return created,None
        data=C.create_string_buffer(length.value)
        if query(handle,60,data,len(data),C.byref(length))!=0:return created,None
        value=UnicodeString.from_buffer(data);start=C.addressof(data)
        if not value.buffer or value.length%2 or not start<=value.buffer<=start+len(data)-value.length:
            return created,None
        return created,C.string_at(value.buffer,value.length).decode('utf-16-le',errors='replace')
    finally:kernel.CloseHandle(handle)


def browser_presence(session):
    """Return gone/live/unknown. Unreadable or ambiguous evidence is kept."""
    details=json.loads(session['details_json']);owner=details.get('owner_pid')
    processes=windows_processes()
    if processes is None or not isinstance(owner,int) or owner<=0:return 'unknown',None
    owner_birth,_=windows_process_info(owner) if owner in processes else (None,None)
    started=int(datetime.fromisoformat(session['created_at']).timestamp()*10_000_000)+116444736000000000
    saved_birth=details.get('owner_creation_stamp')
    owner_matches=owner in processes and (owner_birth is None or
        (owner_birth==saved_birth if saved_birth else owner_birth<=started))
    if owner_matches and session['state'] in {'OPENING','INSPECTING','FILLING'}:
        return 'unknown',None
    if session['state']=='OPENING' and owner not in processes and (owner,'node.exe') in processes.values():
        return 'unknown',None  # A surviving Playwright driver may still be launching.
    potential=False; matches=[]
    for pid,(parent,exe) in processes.items():
        if exe not in BROWSERS or processes.get(parent,(0,''))[1]==exe:continue
        ancestors=process_ancestors(pid,processes)
        birth,args=windows_process_info(pid,command=True)
        if birth is not None and birth<started:continue
        owned=any(processes[ancestor][0]==owner for ancestor in ancestors) and (owner_matches or owner not in processes)
        if not args:
            potential=True
            continue
        tokens=re.findall(r'(?:^|\s)"?'+MARKER+r'([a-f0-9-]+)(?=["\s]|$)',args,re.I)
        if tokens:
            if session['id'] in tokens:matches.append(pid)
            continue
        if details.get('browser_tracking'):continue
        managed='--remote-debugging-pipe' in args and 'playwright_chromiumdev_profile-' in args.lower()
        if managed and owned:matches.append(pid)
        elif managed and not owner_matches and not any(processes[i][1] in {'python.exe','pythonw.exe'} for i in ancestors):
            potential=True
    if len(matches)==1:return 'live',matches[0]
    return ('unknown',None) if matches or potential else ('gone',None)


def open_existing_window(session):
    state,pid=browser_presence(session)
    fallback={'focused':False,'guidance':'Use the existing managed browser from the taskbar if visible. Close it there when finished, then recheck the browser.'}
    if state!='live':return fallback
    birth,_=windows_process_info(pid)
    if birth is None:return fallback
    return foreground_window(lambda candidate,_:candidate==pid and windows_process_info(pid)[0]==birth,fallback,
        'Opened the existing managed browser. Close it in Chrome or Edge when finished, then recheck the browser.')


def may_requeue_closed(session):
    """Only a recovered, upload-free preparation can proceed automatically."""
    return bool(session and session['state']=='CLOSED' and
        json.loads(session['details_json']).get('startup_recovery',{}).get('requeue'))


def saved_submission_evidence(workspace, session, app):
    """Bind independent receipts and acknowledgments to this session or exact posting."""
    from .employer_confirmation import confirmation_routes

    directory = workspace.path('submission-receipts')
    for path in directory.glob('*.json'):
        saved = json.loads(path.read_text(encoding='utf8'))
        if saved.get('application_id')==app['id'] or saved.get('session_id')==session['id']:
            return True
    route = confirmation_routes(session['destination_url'],app['company'],app['title'])
    if route:
        for path in (directory/'acknowledgments').glob('*.json'):
            saved = json.loads(path.read_text(encoding='utf8'))
            if (saved.get('provider'),saved.get('requisition'),saved.get('post_url'))==route[:3]:
                return True
    return False


def release_closed_form(db, session, owner, *, allow_requeue=True):
    """Record a known closure while preserving possible submission/upload evidence."""
    details=json.loads(session['details_json'])
    attempt=db.submission_attempt(session['application_id'],owner)
    handoff=details.get('human_handoff',{})
    uncertain=bool(not attempt and (handoff.get('passive_observation') or details.get('manual_control_intent')))
    return db.release_missing_employer_session(session,dict(requeue=allow_requeue and not attempt and not uncertain and
        not (details.get('attachments') or details.get('upload_attempts')),
        submission_uncertain=uncertain))


def reconcile(engine,owner):
    db=engine.db
    with engine._browser_preparation_lock:
        session=db.active_employer_session(owner)
        if not session:return None
        controller=getattr(engine,'_employer',None)
        if controller and controller.session_id==session['id'] and controller.browser:
            # Keep an in-process browser with a live page. Recovery never uses
            # Playwright objects from the GUI read worker.
            if getattr(controller.browser,'live_session_available',True):return session
        try:presence,_=browser_presence(session)
        except (OSError,TypeError,ValueError):return session
        if presence!='gone':return session
        release_closed_form(db,session,owner)
        return db.active_employer_session(owner)
