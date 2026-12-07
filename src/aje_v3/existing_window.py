"""Best-effort foreground of a managed browser descended from this worker owner.

Only called for an explicit Continue Application action. No launches, global
input, cross-process browser adoption, security changes or focus polling.
"""
import os


def windows_processes():
    if os.name!='nt':return None
    import ctypes
    from ctypes import wintypes as W
    class PROCESSENTRY32(ctypes.Structure):
        _fields_=[('dwSize',W.DWORD),('cntUsage',W.DWORD),('pid',W.DWORD),('heap',ctypes.c_size_t),
          ('module',W.DWORD),('threads',W.DWORD),('parent',W.DWORD),('priority',W.LONG),('flags',W.DWORD),('exe',W.WCHAR*260)]
    k=ctypes.WinDLL('kernel32',use_last_error=True)
    k.CreateToolhelp32Snapshot.argtypes=[W.DWORD,W.DWORD];k.CreateToolhelp32Snapshot.restype=W.HANDLE
    k.Process32FirstW.argtypes=[W.HANDLE,ctypes.POINTER(PROCESSENTRY32)]
    k.Process32NextW.argtypes=[W.HANDLE,ctypes.POINTER(PROCESSENTRY32)];k.CloseHandle.argtypes=[W.HANDLE]
    processes={};handle=k.CreateToolhelp32Snapshot(2,0)
    if handle==ctypes.c_void_p(-1).value:return None
    try:
        entry=PROCESSENTRY32();entry.dwSize=ctypes.sizeof(entry)
        if not k.Process32FirstW(handle,ctypes.byref(entry)):return None
        while True:
            processes[entry.pid]=(entry.parent,entry.exe.casefold());ok=k.Process32NextW(handle,ctypes.byref(entry))
            if not ok:return processes if ctypes.get_last_error()==18 else None
    finally:k.CloseHandle(handle)


def process_ancestors(pid,processes):
    ancestors=set()
    while pid in processes and pid not in ancestors:
        ancestors.add(pid);pid=processes[pid][0]
    return ancestors


def foreground_edge(title,url,*,headless=False,browser_channel='msedge'):
    if browser_channel not in {'msedge','chrome'}:raise ValueError('Unsupported managed browser channel.')
    label,exe=('Chrome','chrome.exe') if browser_channel=='chrome' else ('Edge','msedge.exe')
    fallback={'focused':False,'guidance':'Select the existing '+label+' tab "'+title+'" at '+url+'. No page was reopened or reloaded.'}
    if os.name!='nt' or headless:return fallback
    processes=windows_processes()
    if processes is None:return fallback
    return foreground_window(lambda pid,text:processes.get(pid,(0,''))[1]==exe and
        os.getpid() in process_ancestors(pid,processes) and text.startswith(title+' - '),fallback,
        'Opened the existing completed '+label+' tab. No reload or upload.')


def foreground_window(matches_window,fallback,guidance):
    if os.name!='nt':return fallback
    import ctypes
    from ctypes import wintypes as W
    u=ctypes.WinDLL('user32',use_last_error=True)
    matches=[];callback_type=ctypes.WINFUNCTYPE(W.BOOL,W.HWND,W.LPARAM)
    u.GetWindowThreadProcessId.argtypes=[W.HWND,ctypes.POINTER(W.DWORD)];u.GetWindowTextW.argtypes=[W.HWND,W.LPWSTR,ctypes.c_int]
    def visit(hwnd,_):
        pid=W.DWORD();u.GetWindowThreadProcessId(hwnd,ctypes.byref(pid))
        text=ctypes.create_unicode_buffer(1024);u.GetWindowTextW(hwnd,text,len(text))
        if text.value and matches_window(pid.value,text.value):matches.append(hwnd)
        return True
    callback=callback_type(visit);u.EnumWindows.argtypes=[callback_type,W.LPARAM];u.EnumWindows(callback,0)
    if len(matches)!=1:return fallback
    u.SetForegroundWindow.argtypes=[W.HWND];u.SetForegroundWindow.restype=W.BOOL
    u.IsIconic.argtypes=[W.HWND];u.ShowWindow.argtypes=[W.HWND,ctypes.c_int]
    if u.IsIconic(matches[0]):u.ShowWindow(matches[0],9)
    if not u.SetForegroundWindow(matches[0]):return fallback
    return {'focused':True,'guidance':guidance}
