"""One read-only, disposable form check. No applicant data, files or permits.

The parent owns a single wall-clock deadline and a dedicated process group/job.
Its timeout cannot restart per navigation or leave an unowned Chrome process.
"""
from datetime import datetime, timezone
import json, os, re, subprocess, sys, time
from urllib.parse import urlsplit, urljoin, parse_qs

BUDGET_SECONDS=60
FEASIBILITY_VERSION='form-feasibility-v8-attachment-first'


def failure(reason, category='Website Issue', **extra):
    return dict(usable=False, category=category, reason=reason, **extra)


PUBLIC_FORM=r"""() => {
 const canonical=value=>{try{const u=new URL(value,location.href);
   if(u.protocol!=='https:')return '';
   if(['job-boards.greenhouse.io','boards.greenhouse.io'].includes(u.hostname)){
     if(/^\/[\w-]+\/jobs\/\d+$/.test(u.pathname))return 'https://job-boards.greenhouse.io'+u.pathname;
     const board=u.searchParams.get('for')||'',id=u.searchParams.get('token')||u.searchParams.get('gh_jid')||'';
     if(u.pathname==='/embed/job_app'&&/^[\w-]+$/.test(board)&&/^\d+$/.test(id))
       return 'https://job-boards.greenhouse.io/'+board+'/jobs/'+id;
   }
   if(['jobs.lever.co','jobs.eu.lever.co'].includes(u.hostname)&&/^\/[\w-]+\/[a-f0-9-]{36}(?:\/apply)?$/.test(u.pathname))
     return u.origin+u.pathname.replace(/\/$/,'').replace(/(?:\/apply)?$/,'/apply');
 }catch{}return ''};
 const visible=e=>!!e.getClientRects().length&&getComputedStyle(e).visibility!=='hidden';
 const forms=[...document.querySelectorAll('form')].filter(visible);
 const app=document.getElementById('application-form');
 return {title:document.title,headings:[...document.querySelectorAll('h1,h2')].filter(visible).map(e=>e.innerText.replace(/\s+/g,' ').trim()),
   forms:forms.length,embedded:[...document.querySelectorAll('iframe')].some(e=>/greenhouse|lever/i.test(e.src)),
   hosted:[...new Set([...document.querySelectorAll('a[href],iframe[src]')].map(e=>canonical(e.href||e.src)).filter(Boolean))],
   nativeForm:!!app,submitCount:app?app.querySelectorAll('button[type=submit],input[type=submit]').length:0,
   closed:/job (?:is |has been )?(?:closed|no longer available)|position (?:is )?no longer available|this job (?:has|is) (?:been )?filled/i.test(document.body?.innerText||'')};
}"""


def _hosted(value,job,local=False):
    """Canonical public posting URL only; never preserve auth/embed query values."""
    from .lever_submission import posting as lever
    from .greenhouse_submission import supported_posting
    p=urlsplit(value)
    if p.username or p.password:return None
    if any(not (name in {'gh_jid','gh_src','source','ref','referrer','lever-source','lever-origin'} or name.startswith('utm_')) for name in parse_qs(p.query)):return None
    if not local and (p.scheme!='https' or p.netloc not in {'job-boards.greenhouse.io','boards.greenhouse.io','jobs.lever.co','jobs.eu.lever.co'}):return None
    clean=p._replace(query='',fragment='')
    if clean.netloc=='boards.greenhouse.io':clean=clean._replace(netloc='job-boards.greenhouse.io')
    value=clean.geturl()
    found=lever(value,local=local)
    if found:return 'Lever',found,value
    found=supported_posting(value,job['company'],job['title'],local=local)
    return ('Greenhouse',found,value) if found else None


def _job_id(job,entry):
    p=urlsplit(entry);query=parse_qs(p.query)
    found=re.search(r'/jobs/(\d+)|/([a-f0-9-]{36})(?:/apply)?$',p.path)
    return (found[1] or found[2]) if found else (query.get('gh_jid') or [str(job.get('source_id') or '')])[0]


def _page_structure(browser):
    try:
        data=browser.page.evaluate(PUBLIC_FORM)
        return data if isinstance(data,dict) else {}
    except Exception:return {}


def inspect_form(browser, job, *, clock=time.monotonic, budget=BUDGET_SECONDS):
    started=clock();deadline=started+budget
    entry=job['apply_url'] or job['job_url']
    from .employer import SECURITY_ENDPOINT_BLOCKED, origin, safe_url, security_endpoint_only
    stage='navigation';attempts=0;followed=False
    def adaptive_result(*,allow_entry=False):
        # Only a verified listing's initial Apply may be activated. No form
        # values, files, step buttons or submission controls are touched.
        from .adaptive_form import observe,open_application_entry,HumanBoundary,NoApplicationSurface,UnsupportedForm
        try:
            try:state=observe(browser,job)
            except NoApplicationSurface:
                if not allow_entry:raise
                state=open_application_entry(browser,job,deadline=time.monotonic()+max(0,min(4,deadline-clock())),inspection_only=True)
                if state is None:raise
            else:
                if allow_entry:return None  # Existing surfaces keep the ordinary loading checks.
            entry_activated=bool(getattr(browser,'application_entry_used',False))
            if not any(f['type'] in {'email','file'} or f['label'].casefold()=='email address'
                       for f in state['fields']):return None
            fields=[{k:v for k,v in f.items() if k not in {'present'}} for f in state['fields']]
            direct=safe_url(browser.url,local=browser.local)
            if getattr(browser,'blocking_requests',0):
                security_only=security_endpoint_only(browser)
                reason=('The form is visible, but its browser-security exchange could not complete under automated preparation. Open the official form manually.' if security_only else
                        'A form is visible, but preparation blocked unverified background requests. Resolve the access or request boundary before entering applicant data.')
                return failure(reason,
                    'Browser Issue',fields=fields,adaptive=True,form_recognized=True,direct_url=direct,application_entry_activated=entry_activated,
                    blocked_requests=getattr(browser,'blocked_request_details',[]),
                    reason_code=SECURITY_ENDPOINT_BLOCKED if security_only else 'PREPARATION_REQUEST_BLOCKED',
                    stage='security',feasibility_version=FEASIBILITY_VERSION)
            return dict(usable=True,adaptive=True,platform='Adaptive HTML',direct_url=direct,fields=fields,application_entry_activated=entry_activated,
                category='',reason='Accessible form supports best-effort preparation and human review; custom confirmation requires reconciliation.',
                best_effort=True,review_supported=True,submission_ready=False,confirmation_supported=False,
                reason_code=('ADAPTIVE_SCRIPTED_FORM' if browser._adaptive_state['method']=='scripted' else 'ADAPTIVE_NATIVE_FORM'),
                stage='fields',feasibility_version=FEASIBILITY_VERSION)
        except HumanBoundary:return failure('Employer verification requires human action.','Human Verification',reason_code='VERIFICATION_REQUIRED',stage='security')
        except UnsupportedForm as error:
            browser.adaptive_reason=str(error)
            if getattr(browser,'application_entry_used',False):
                return failure(str(error),'Browser Issue',reason_code='APPLICATION_ENTRY_UNVERIFIED',stage='navigation',application_entry_activated=True)
            return None
        except Exception as error:browser.adaptive_reason='Structural inspection failed: '+type(error).__name__;return None
    def reject(reason,category='Website Issue',code='INSPECTION_FAILED',**extra):
        if getattr(browser,'adaptive_reason',None):extra['adaptive_reason']=browser.adaptive_reason
        return failure(reason,category,reason_code=code,stage=stage,inspection_attempts=attempts,feasibility_version=FEASIBILITY_VERSION,**extra)
    try:
        try:browser.open(entry)
        except Exception as error:
            # A load event can time out after the application DOM is usable.
            if 'Timeout' not in type(error).__name__ or not getattr(browser,'page',None):raise
        expected=_job_id(job,entry);initial=_hosted(entry,job,browser.local)
        stage='recognition';previous=None
        for attempts in range(1,10):
            if clock()>=deadline:return reject('Application inspection timed out after its total budget.','Website Issue','FORM_TIMEOUT')
            state=browser.inspect();public=_page_structure(browser)
            challenge=browser.human_challenge()
            if challenge['kind']!='NONE':return reject('Employer verification or sign-in requires human action.','Human Verification','VERIFICATION_REQUIRED')
            if public.get('closed'):return reject('The page explicitly reports that this posting is closed.','Posting Closed','POSTING_CLOSED')
            current=_hosted(browser.url,job,browser.local)
            if current and expected and current[1]['requisition']!=expected:
                return reject('The page belongs to a different job requisition.','Unsupported Application','JOB_ID_MISMATCH')
            if current and job.get('board') and current[1]['board']!=job['board']:
                return reject('The page belongs to a different employer board.','Unsupported Application','EMPLOYER_BOARD_MISMATCH')
            if origin(browser.url)!=origin(entry) and not current:
                return reject('The posting redirected to a site this adapter does not support.','Unsupported Application','REDIRECT_UNSUPPORTED')
            # Employer-hosted embeds and legacy Greenhouse URLs can resolve to
            # the exact public hosted posting. No iframe token is copied or sent.
            choices=public.get('hosted',[])+[x.get('url','') for x in state.get('links',[])]
            targets=[r for r in (_hosted(x,job,browser.local) for x in choices) if r and expected and r[1]['requisition']==expected]
            if not current and len({r[2] for r in targets})==1 and not followed:
                browser.navigate(targets[0][2]);followed=True;previous=None;continue
            if not current and followed and public.get('embedded'):
                fallback=adaptive_result()
                if fallback:return fallback
                return reject('An embedded application is present, but its hosted route returns to an unsupported custom renderer.','Unsupported Application','EMBEDDED_FORM_UNSUPPORTED',form_recognized=True)
            if state.get('blockers'):return reject('The loaded application reports an access or browser restriction.','Human Verification','ACCESS_RESTRICTED')
            if not current and not followed:
                fallback=adaptive_result(allow_entry=True)
                if fallback:return fallback
            signature=tuple((f.get('native_name'),f['label'],f['type'],f['required']) for f in state['fields'])
            waiter=getattr(browser.page,'wait_for_timeout',None)
            if state['fields'] and (not callable(waiter) or signature==previous):break
            if not state['fields'] and public.get('forms') and not current:
                fallback=adaptive_result()
                if fallback:return fallback
                return reject('The employer form is visible, but this custom renderer is not supported by automation.','Unsupported Application','CUSTOM_FORM_UNSUPPORTED',form_recognized=True)
            if not callable(waiter):break
            previous=signature;waiter(min(750,max(1,(deadline-clock())*1000)))
        if not state['fields']:
            if public.get('forms') or public.get('embedded'):
                fallback=adaptive_result()
                if fallback:return fallback
                return reject('The page contains a form or embed that this adapter could not recognize.','Unsupported Application','FORM_NOT_RECOGNIZED',form_recognized=True)
            fallback=adaptive_result()
            if fallback:return fallback
            return reject('No application controls were recognized after bounded loading checks; the posting is not proven closed.','Website Issue','NO_FORM_RECOGNIZED')
        from .lever_submission import posting as lever,READ_IDENTITY,identity_matches
        from .greenhouse_submission import supported_posting,READ_FORM
        current=_hosted(browser.url,job,browser.local)
        if not current:
            fallback=adaptive_result()
            if fallback:return fallback
            return reject('The visible custom employer form has no supported hosted application contract.','Unsupported Application','CUSTOM_FORM_UNSUPPORTED',form_recognized=True)
        platform,route,direct=current
        if initial and any(initial[1][key]!=route[key] for key in ('board','requisition')):
            return reject('The hosted employer or job changed during navigation.','Unsupported Application','JOB_ID_MISMATCH')
        stage='identity'
        if platform=='Lever':
            page_identity=browser.page.evaluate(READ_IDENTITY)
            verified_tenant = (job.get('provenance',{}).get('official_verification') == 'Exact posting found' and initial and
                               initial[1]['board']==route['board'] and initial[1]['requisition']==route['requisition'])
            label, _, _ = page_identity.get('title','').partition(' - ')
            from .job_search import _company_key
            tenant_match = (verified_tenant and _company_key(label)==_company_key(route['board'])
                            and identity_matches(page_identity,label,job['title']))
            if not identity_matches(page_identity,job['company'],job['title']) and not tenant_match:
                return reject('Employer or job identity could not be verified.','Unsupported Application','IDENTITY_MISMATCH')
            stage='mechanism'
            form=browser.page.evaluate("""()=>{const f=document.getElementById('application-form');return f?{action:f.action,method:f.method,enctype:f.enctype,submitCount:f.querySelectorAll('#btn-submit').length}:null}""")
            if not form or form['action']!=route['post_url'] or form['method'].lower()!='post' or form['enctype']!='multipart/form-data' or form['submitCount']!=1:
                if fallback := adaptive_result():
                    return fallback
                return reject('The form loaded, but its mechanism differs from supported Lever automation.','Unsupported Application','CONTRACT_UNSUPPORTED',form_recognized=True)
        else:
            try:data=browser.page.evaluate(READ_FORM,browser.local)
            except Exception:
                if fallback := adaptive_result():
                    return fallback
                return reject('Application fields loaded, but the Greenhouse public contract is not recognized.','Unsupported Application','PUBLIC_CONTRACT_UNAVAILABLE',form_recognized=True)
            info=data.get('data') or {};post=info.get('jobPost') or {}
            if (str(info.get('jobPostId'))!=route['requisition'] or info.get('urlToken')!=route['board']
                or ' '.join(str(post.get('company_name','')).casefold().split())!=' '.join(job['company'].casefold().split())
                or ' '.join(str(post.get('title','')).casefold().split())!=' '.join(job['title'].casefold().split())
                or info.get('submitPath')!=route['post'] or urljoin(browser.url,info.get('confirmationPath',''))!=route['confirmation']
                or data.get('formCount')!=1 or data.get('submitCount')!=1):
                return reject('The Greenhouse form loaded, but its job identity or public mechanism is unsupported.','Unsupported Application','CONTRACT_UNSUPPORTED',form_recognized=True)
        if clock()>=deadline:return reject('Application inspection timed out after its total budget.','Website Issue','FORM_TIMEOUT')
        stage='fields'
        if any(field.get('security_code') for field in state['fields']):
            return reject('Employer verification requires human action.','Human Verification','VERIFICATION_REQUIRED')
        if not any(field['type'] in {'file','text','email','tel','url','number','textarea','checkbox','radio','select-one','combobox'}
                   for field in state['fields']):
            return reject('No supported controls were found on the verified application form.',
                          'Unsupported Application','NO_SUPPORTED_CONTROLS',form_recognized=True)
        # Retain public question definitions only. No input values, tokens,
        # message content or upload locations cross the worker boundary.
        keys={'key','label','type','required','options','native_name','group_label','accept'}
        fields=[{k:v for k,v in f.items() if k in keys} for f in state['fields']]
        return dict(usable=True,category='',reason='Supported blank form verified; final submission remains untested.',
                    platform=platform,direct_url=direct,fields=fields,reason_code='SUPPORTED_FORM',stage='recognized',inspection_attempts=attempts,feasibility_version=FEASIBILITY_VERSION)
    except Exception as error:
        if 'Timeout' in type(error).__name__:return reject('Application page timed out; hiring status is not established.','Website Issue','PAGE_TIMEOUT')
        if not getattr(browser,'page',None):return reject('Managed application browser could not start.','System Issue','BROWSER_START_FAILED')
        if 'denied access or rate-limited' in str(error):return reject('Employer access was denied or rate-limited; no bypass attempted.','Human Verification','ACCESS_RESTRICTED')
        return reject('Browser inspection failed; website availability and hiring status are not established.','Browser Issue','BROWSER_INSPECTION_FAILED',error_type=type(error).__name__)
    finally:
        browser.close()


class _ProcessScope:
    """OS-owned cleanup for only this disposable worker and its children."""
    def __init__(self, process):
        self.process=process;self.job=None
        if os.name=='nt':
            import ctypes
            from ctypes import wintypes as W
            self.k=ctypes.WinDLL('kernel32',use_last_error=True)
            self.k.CreateJobObjectW.argtypes=[W.LPVOID,W.LPCWSTR];self.k.CreateJobObjectW.restype=W.HANDLE
            self.k.AssignProcessToJobObject.argtypes=[W.HANDLE,W.HANDLE];self.k.AssignProcessToJobObject.restype=W.BOOL
            self.k.TerminateJobObject.argtypes=[W.HANDLE,W.UINT];self.k.CloseHandle.argtypes=[W.HANDLE]
            self.job=self.k.CreateJobObjectW(None,None)
            if not self.job or not self.k.AssignProcessToJobObject(self.job,int(process._handle)):
                if self.job:self.k.CloseHandle(self.job)
                process.terminate();process.wait(timeout=5)
                raise RuntimeError('Safe feasibility-worker ownership is unavailable.')
    def close(self):
        if self.job:
            self.k.TerminateJobObject(self.job,0);self.k.CloseHandle(self.job);self.job=None
        elif os.name!='nt':
            import signal
            try:os.killpg(self.process.pid,signal.SIGTERM)
            except ProcessLookupError:pass
        if self.process.poll() is None:
            self.process.terminate();self.process.wait(timeout=5)


def check(job, *, budget=BUDGET_SECONDS, runner=None):
    """One deadline, including worker launch/navigation/inspection/cleanup."""
    started=time.monotonic();budget=min(BUDGET_SECONDS,max(0.1,budget))
    if runner is not None:
        result=runner(job,budget)
    else:
        # Windows venv launchers spawn a second Python process. Start the real
        # interpreter so its job assignment precedes every browser descendant.
        executable=getattr(sys,'_base_executable',sys.executable) if os.name=='nt' else sys.executable
        env=os.environ.copy()
        from pathlib import Path
        env['PYTHONPATH']=os.pathsep.join([str(Path(__file__).resolve().parents[1]),*[p for p in sys.path if p]])
        process=subprocess.Popen([executable,'-m','ai_job_engine.form_feasibility'],stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,encoding='utf-8',
            creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0,start_new_session=os.name!='nt',env=env)
        scope=None
        try:
            scope=_ProcessScope(process)
            payload={k:job.get(k,'') for k in ('company','title','job_url','apply_url','source','source_id','board')}
            stdout,_=process.communicate(json.dumps({'job':payload,'budget':max(.1,budget-(time.monotonic()-started))}),
                timeout=max(.1,budget-(time.monotonic()-started)))
            result=json.loads(stdout) if process.returncode==0 else failure('Application inspection worker could not finish.')
        except subprocess.TimeoutExpired:
            result=failure('Application page timed out after the 60-second feasibility budget.')
        except (ValueError,RuntimeError):
            result=failure('Safe application inspection is unavailable.','System Issue')
        finally:
            if scope:scope.close()
            elif process.poll() is None:
                process.terminate();process.wait(timeout=5)
            for pipe in (process.stdin,process.stdout):
                if pipe and not pipe.closed:pipe.close()
    if time.monotonic()-started>budget and result.get('usable'):
        result=failure('Application page timed out after the feasibility budget.')
    result.update(feasibility_version=FEASIBILITY_VERSION,elapsed_seconds=round(time.monotonic()-started,3),checked_at=datetime.now(timezone.utc).isoformat(),
                  budget_seconds=budget,documents_generated=False,form_prepared=False,submission_attempt=False)
    return result


if __name__=='__main__':
    # Wait for input: the parent assigns process ownership before Chrome starts.
    message=json.loads(sys.stdin.read())
    from .employer import PlaywrightEmployerBrowser
    print(json.dumps(inspect_form(PlaywrightEmployerBrowser(headless=True,browser_channel='chrome'),
                                 message['job'],budget=message['budget'])),flush=True)
