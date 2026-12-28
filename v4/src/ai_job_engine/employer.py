"""Not part of the public release: the retired Python form autofill (employer-specific browser logic).

The current workflow fills forms through the Claude agents described in docs/orchestration.md.
Only the small pure helpers that the rest of the engine imports are kept."""
import ipaddress
import os
import re
from urllib.parse import parse_qs, urlsplit, urlunsplit

SECURITY_ENDPOINT_BLOCKED = 'PREPARATION_SECURITY_ENDPOINT_BLOCKED'


def security_endpoint_only(browser):
    count=getattr(browser,'blocking_requests',0)
    return bool(count and count==sum(item.get('workflow_blocking',False) and item.get('reason_code')==SECURITY_ENDPOINT_BLOCKED
                                    for item in getattr(browser,'blocked_request_details',[])))


def safe_url(value, *, local=False):
    parsed=urlsplit(value)
    if parsed.username or parsed.password or not parsed.hostname:raise ValueError('Use a public employer application URL without credentials.')
    if parsed.scheme!='https' and not (local and parsed.scheme=='http' and parsed.hostname in {'127.0.0.1','localhost'}):
        raise ValueError('Employer pages require HTTPS; HTTP is restricted to controlled local tests.')
    try:private=not ipaddress.ip_address(parsed.hostname).is_global
    except ValueError:private=parsed.hostname=='localhost' or parsed.hostname.endswith('.local')
    if private and not local:raise ValueError('Private/local destinations are restricted to controlled tests.')
    if re.search(r'(?i)(?:submit|finalize|complete-application|one.?click|send-application|confirm-application)',parsed.path+'?'+parsed.query):
        raise ValueError('This destination may finalize an application; open a verified application entry page instead.')
    if re.search(r'(?i)(?:token|password|secret|session|authorization|code)=',parsed.query):
        raise ValueError('Authentication links cannot be saved as application destinations.')
    return urlunsplit((parsed.scheme,parsed.netloc,parsed.path,parsed.query,''))


def display_url(value):
    p=urlsplit(value)
    return urlunsplit((p.scheme,p.netloc,p.path,'',''))


def origin(value):
    parsed = urlsplit(value)
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80)


def process_alive(pid):
    if os.name=='nt':
        import ctypes
        from ctypes import wintypes
        api=ctypes.WinDLL('kernel32',use_last_error=True)
        api.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD];api.OpenProcess.restype=wintypes.HANDLE
        api.GetExitCodeProcess.argtypes=[wintypes.HANDLE,ctypes.POINTER(wintypes.DWORD)]
        api.CloseHandle.argtypes=[wintypes.HANDLE]
        handle=api.OpenProcess(0x1000,False,int(pid))
        if not handle:return ctypes.get_last_error()!=87
        try:
            status=wintypes.DWORD()
            return not api.GetExitCodeProcess(handle,ctypes.byref(status)) or status.value==259
        finally:api.CloseHandle(handle)
    try:os.kill(pid,0)
    except ProcessLookupError:return False
    except PermissionError:return True
    return True


def contact_location_key(value):
    text=re.sub(r'[^a-z0-9]+',' ',value.casefold()).strip()
    text=re.sub(r'\b(?:united states(?: of america)?|usa|u s a)\b',' ',text)
    for full,short in [tuple(pair.rsplit(' ',1)) for pair in (
        'alabama al,alaska ak,arizona az,arkansas ar,california ca,colorado co,connecticut ct,delaware de,dis'
        'trict of columbia dc,florida fl,georgia ga,hawaii hi,idaho id,illinois il,indiana in,iowa ia,kansas '
        'ks,kentucky ky,louisiana la,maine me,maryland md,massachusetts ma,michigan mi,minnesota mn,mississip'
        'pi ms,missouri mo,montana mt,nebraska ne,nevada nv,new hampshire nh,new jersey nj,new mexico nm,new '
        'york ny,north carolina nc,north dakota nd,ohio oh,oklahoma ok,oregon or,pennsylvania pa,rhode island'
        ' ri,south carolina sc,south dakota sd,tennessee tn,texas tx,utah ut,vermont vt,virginia va,washingto'
        'n wa,west virginia wv,wisconsin wi,wyoming wy').split(',')]:
        text=re.sub(r'\b'+full+r'\b',short,text)
    return ' '.join(text.split())


def dropdown_equivalent(label,wanted,field):
    if label.strip()==wanted:return True
    key=re.sub(r'[^a-z0-9]+',' ',field['label'].casefold()).strip()
    from .semantic_answers import SCIENCE_DEGREES,normalized,profile_field_meaning,school_identity
    meaning=profile_field_meaning(field)
    if meaning=='education_school':return school_identity(label)==school_identity(wanted)
    if meaning=='education_degree':return normalized(label) in SCIENCE_DEGREES and normalized(wanted) in SCIENCE_DEGREES
    if key=='location city':return contact_location_key(label)==contact_location_key(wanted)
    if key=='country' and wanted=='United States':
        normalized=re.sub(r'[^a-z0-9]+',' ',label.casefold()).strip()
        words=set(normalized.split())
        return (words<={'united','states','1'} and {'united','states'}<=words) or normalized in {'us','us 1','1 us'} or ('\U0001f1fa\U0001f1f8' in label and words<={'1'})
    return False


def field_value_equivalent(actual, wanted, field):
    if actual == wanted:return True
    # Lever's resume parser can omit HTTPS/www or append a trailing slash to
    # the same public profile link. Accept only that narrow presentation change
    # for its two known profile controls; never accept another profile or host.
    profile_host={'urls[LinkedIn]':'linkedin.com','urls[GitHub]':'github.com'}.get(field.get('native_name')) if field.get('lever') else None
    if profile_host:
        def profile_key(value):
            parsed=urlsplit(value if '://' in value else 'https://'+value)
            if (parsed.scheme!='https' or parsed.username or parsed.password or parsed.port
                or parsed.query or parsed.fragment or parsed.hostname not in {profile_host,'www.'+profile_host}):return None
            return parsed.path.rstrip('/') or None
        try:
            left,right=profile_key(actual),profile_key(wanted)
            return left is not None and left==right
        except (ValueError,TypeError):return False
    # Formatting is allowed only for telephone controls, with every approved
    # digit retained. Never add/remove a country code or accept extensions.
    if field['type']=='tel' and all(re.fullmatch(r'[0-9 ()+.\-]+', v or '') for v in (actual,wanted)):
        return re.sub(r'[^0-9]','',actual)==re.sub(r'[^0-9]','',wanted)
    return False


SNAPSHOT = ''


class NeedsAnswer(ValueError):
    pass


def classify_field(*args, **kwargs):
    raise RuntimeError('Not part of the public release: form field classification.')


class PlaywrightEmployerBrowser:
    def __init__(self, *args, **kwargs):
        raise RuntimeError('Not part of the public release: the Python employer browser.')


class EmployerPreparation:
    def __init__(self, *args, **kwargs):
        raise RuntimeError('Not part of the public release: the Python employer browser.')
