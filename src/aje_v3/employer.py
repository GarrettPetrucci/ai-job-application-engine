"""V3 generic preparation and document/session ownership."""
import ipaddress
import json
import os
import re
from uuid import uuid4
from urllib.parse import urlsplit, urlunsplit
from .models import DiscoveredJob, Draft, Profile
from .evidence import load_facts
from .form_completion import FIELD_DESCRIPTION
from .qualification import evaluate
from .validation import validate_draft
from .fixture_browser import PlaywrightEmployerBrowser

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


LINKEDIN_FIELD = re.compile(
    r'(?:(?:please )?(?:provide|enter|share|paste|add|include|submit) |what is )?'
    r'(?:(?:a |the )?(?:link|url)(?: to| for| of)? )?(?:your )?(?:public )?'
    r'linkedin(?: profile)?(?: (?:url|link|address))?(?: here)?(?: optional| required)?'
)


def linkedin_answer(field, key, profile):
    key = re.sub(r' (?:e g|for example) https?(?: www)? linkedin com in .+$', '', key)
    if not LINKEDIN_FIELD.fullmatch(key) and not (
            field.get('lever') and field.get('native_name') == 'urls[LinkedIn]'):
        return None
    if field['type'] not in {'text', 'url'} or field.get('security_code'):
        return {'classification':'Needs Attention','reason':'Review this unsupported LinkedIn control in the browser.'}
    value = profile.linkedin
    if re.fullmatch(r'(?:https://)?(?:www\.)?linkedin\.com/in/[\w-]+/?', value, re.I):
        # A saved scheme-less URL identifies the same profile. URL inputs require a scheme.
        return {'classification':'Verified','source':'approved profile',
                'value':value if '://' in value else 'https://'+value}
    return {'classification':'Needs Attention','reason':'No valid approved LinkedIn profile URL is available.'}


def classify_field(field, profile, answers=(), application_id='', *, ai_restricted=False, explicit_ids=(),job=None):
    """Exact profile data and approved answer equivalents; never infer consent."""
    label=field['label'];key=re.sub(r'[^a-z0-9]+',' ',label.casefold()).strip()
    if field.get('group_label'):
        from .semantic_answers import contextual_answer,profile_field_meaning
        meaning=profile_field_meaning(field)
        if meaning:return contextual_answer(field,profile,meaning,job)
        # This reviewed referral-source question is not consent. Only a single,
        # application-scoped approved choice can drive its checkbox group.
        from .answer_bank import exact_meaning,normalize_question
        question='How did you hear about us?'
        options=field.get('group_options',[])
        candidates=[a for a in answers if application_id and a.applicant_id==profile.id
                    and a.scope_application_id==application_id and a.meaning==exact_meaning(question)
                    and a.status=='APPROVED' and a.auto_reuse]
        if (field['type']=='checkbox' and normalize_question(field['group_label'])==normalize_question(question)
            and len(candidates)==1 and options and len(set(options))==len(options)
            and candidates[0].response in options and label in options):
            entry=candidates[0]
            return {'classification':'Verified','source':'approved application-scoped referral source',
                    'value':label==entry.response,'answer_id':entry.id,'answer_revision':entry.revision}
        return {'classification':'Needs Attention','reason':'Grouped question requires an explicit user answer or consent.'}
    if re.search(r'legal (?:address|residence)|residential (?:address|city|location)|actual residence|home address|street address|(?:state|province).*(?:reside|live)',field['label']+' '+field.get('context_label',''),re.I):
        return {'classification':'Needs Attention','reason':'Actual residential/legal address requires review; general resume location is not an approved substitute.'}
    linkedin = linkedin_answer(field, key, profile)
    if linkedin:
        return linkedin
    name=profile.name.split()
    mapping={'name':profile.name,'full name':profile.name,'your name':profile.name,
             'first name':name[0] if len(name)==2 else '', 'last name':name[-1] if len(name)==2 else '',
             'email':profile.email,'email address':profile.email,'phone':profile.phone,
             'phone number':profile.phone,'mobile phone':profile.phone,'github':profile.github,
             'github profile':profile.github,'github url':profile.github,'location':profile.location}
    if len(name)==2:
        mapping.update({'legal first name':name[0], 'legal last name':name[-1]})
    mapping.update({'email confirmation':profile.email, 'confirm email':profile.email,
                    'confirm email address':profile.email, 're enter email address':profile.email})
    if ',' in profile.location:
        city,state=profile.location.rsplit(',',1);mapping.update({'city':city.strip(),'state':state.strip(),'location city':profile.location})
        # Approved profile geography, never citizenship or a fabricated street address.
        if state.strip().casefold() in {part for pair in [tuple(pair.rsplit(' ',1)) for pair in (
        'alabama al,alaska ak,arizona az,arkansas ar,california ca,colorado co,connecticut ct,delaware de,dis'
        'trict of columbia dc,florida fl,georgia ga,hawaii hi,idaho id,illinois il,indiana in,iowa ia,kansas '
        'ks,kentucky ky,louisiana la,maine me,maryland md,massachusetts ma,michigan mi,minnesota mn,mississip'
        'pi ms,missouri mo,montana mt,nebraska ne,nevada nv,new hampshire nh,new jersey nj,new mexico nm,new '
        'york ny,north carolina nc,north dakota nd,ohio oh,oklahoma ok,oregon or,pennsylvania pa,rhode island'
        ' ri,south carolina sc,south dakota sd,tennessee tn,texas tx,utah ut,vermont vt,virginia va,washingto'
        'n wa,west virginia wv,wisconsin wi,wyoming wy').split(',')] for part in pair}:
            mapping.update({'country':'United States'})
    if field['type']=='file':
        from .form_completion import attachment_kind
        kind=attachment_kind(field)
        if kind:return {'classification':'Verified','source':'prepared '+kind.replace('_',' '),'document':kind}
        return {'classification':'Needs Attention','reason':'Select the requested document manually; attachment purpose is ambiguous.'}
    if field['type']=='checkbox':
        from .answer_bank import question_meaning,resolve_answer
        if question_meaning(label)=='recruiting_text_application':
            approved=resolve_answer(field,profile,answers,application_id)
            if approved:return approved
    if field['type'] not in {'text', 'email', 'tel', 'url', 'select-one', 'textarea', 'combobox','number'}:
        return {'classification':'Needs Attention','reason':'Requires an explicit user answer or consent; never inferred.'}
    if key=='location city':
        locations=[a for a in answers if a.applicant_id==profile.id and a.meaning=='application_display_location'
                   and a.scope_application_id in {'',application_id}]
        scoped=[a for a in locations if a.scope_application_id==application_id]
        locations=scoped or locations
        if len(locations)==1 and locations[0].status=='APPROVED' and locations[0].auto_reuse:
            entry=locations[0]
            parts=[p.strip() for p in entry.response.split(',')]
            counties=[p for p in parts if re.fullmatch(r'.+ County',p,re.I)]
            core=', '.join(p for p in parts if p not in counties)
            if len(counties)!=1 or contact_location_key(core)!=contact_location_key(profile.location):
                return {'classification':'Needs Attention','reason':'Approved display-location clarification conflicts with the profile or has no unique county. Review it; no residential address inferred.'}
            return {'classification':'Verified','source':'approved Answer Bank and profile location','value':profile.location,
                    'location_county':counties[0],'answer_id':entry.id,'answer_revision':entry.revision}
    if key in mapping and mapping[key]:
        return {'classification':'Verified','source':'approved profile','value':mapping[key]}
    from .answer_bank import resolve_answer
    approved=resolve_answer(field,profile,answers,application_id,ai_restricted=ai_restricted,explicit_ids=explicit_ids,job=job)
    if approved:return approved
    from .semantic_answers import contextual_answer,profile_field_meaning
    profile_answer=contextual_answer(field,profile,profile_field_meaning(field),job)
    if profile_answer:return profile_answer
    if any(re.search(r'\b'+re.escape(gap.lower())+r'\b',key) for gap in profile.confirmed_skill_gaps):
        return {'classification':'Unsupported','reason':'An approved confirmed skill gap prevents asserting this qualification. Answer manually and truthfully.'}
    return {'classification':'Needs Attention','reason':'No approved answer. Review this question in the browser; no response was invented.'}


SNAPSHOT = r"""() => {
const all = [...document.querySelectorAll('input,textarea,select')];
const visible=e=>!!(e.getClientRects().length && getComputedStyle(e).visibility!=='hidden');
""" + FIELD_DESCRIPTION + r"""
const referenced=(e,attr)=>(e?.getAttribute(attr)||'').split(/\s+/).map(id=>document.getElementById(id)?.textContent||'').join(' ').trim();
const labelled=e=>referenced(e,'aria-labelledby');
const forms=[...document.forms].filter(f=>f.querySelector('input[type=file]') || /application|applicant|candidate|apply/i.test([f.id,f.name,f.getAttribute('aria-label')||''].join(' ')));
const scope=forms.length===1?forms[0]:null;
const job=Object.values(window.__remixContext?.state?.loaderData||{}).find(x=>x?.jobPost)?.jobPost||window.__greenhouseFixture?.data?.jobPost;
const fields=(scope?[...scope.querySelectorAll('input,textarea,select')]:[]).filter(e=>!e.disabled && !e.readOnly && e.getAttribute('aria-hidden')!=='true' && !['hidden','submit','button','reset','image'].includes(e.type) && (visible(e)||e.type==='file')).map((e,i)=>{
 e.dataset.aijeField = e.dataset.aijeField || ('aije-'+crypto.randomUUID());
 const group=e.closest('[role=group],fieldset');
 const groupLabel=labelled(group)||group?.querySelector('legend')?.textContent||'';
 const label=(e.type==='file'?groupLabel:'') || labelled(e) || [...(e.labels||[])].map(x=>{const copy=x.cloneNode(true);copy.querySelectorAll('input,textarea,select,button').forEach(c=>c.remove());return copy.textContent}).join(' ').trim() || e.getAttribute('aria-label') || e.placeholder || e.name || '';
 const demographic=job?.demographic_questions?.questions?.find(q=>String(q.id)===e.id);
 return {key:e.dataset.aijeField,native_name:e.name||e.id||'',label:label.replace(/\s*\*\s*$/,'').trim(),type:e.getAttribute('role')==='combobox'?'combobox':e.type||e.tagName.toLowerCase(),
 security_code:(!!e.closest('#email-verification')&&/^security-input-[0-7]$/.test(e.id))||e.hasAttribute('data-email-code'),
 group_label:e.type==='checkbox'||e.type==='radio'?groupLabel:'',context_label:groupLabel||(e.closest('.education--form')?'Education':''),
 education_sections:e.closest('.education--form')?scope.querySelectorAll('.education--form').length:1,
 group_options:e.type==='checkbox'&&group?[...group.querySelectorAll('input[type=checkbox]')].map(c=>[...(c.labels||[])].map(l=>l.textContent.trim()).join(' ')):[],
 accept:e.type==='file'?e.accept:'',maxlength:e.maxLength>0?e.maxLength:null,description:fieldDescription(e),inputmode:e.getAttribute('inputmode')||'',pattern:e.pattern||'',
 required:e.required || e.getAttribute('aria-required')==='true' || group?.getAttribute('aria-required')==='true',present:e.type==='file'?e.files.length>0:e.type==='checkbox'?!!e.checked:!!(e.value||e.closest('.select')?.querySelector('.select__single-value,.select__multi-value__label')?.textContent),
 options:e.tagName==='SELECT'?[...e.options].map(o=>({label:o.text,value:o.value})):demographic?(demographic.answer_options||[]).filter(o=>!o.free_form).map(o=>({label:o.name.trim(),value:String(o.id)})):[]};
});
const body=(document.body?.innerText||'').slice(0,35000);
const reviewItems=[
 [/salary|base pay/i,'Review salary range and desired compensation.'],
 [/production.*(?:cloud|warehouse)|cloud data warehouse/i,'Verify production cloud warehouse experience.'],
 [/dbt|Dataform/i,'Verify production dbt, Dataform or comparable transformation experience.'],
 [/travel|6 times per year/i,'Confirm required travel and meeting attendance.'],
 [/authorized to work|legal right to work|sponsorship|work visas/i,'Confirm work authorization and sponsorship answers.'],
 [/AI tools|AI assistance/i,'Review employer AI-assistance disclosure requirements.']
].filter(([pattern])=>pattern.test(body)).map(([,message])=>message);
const blockers=[];
if(forms.length>1)blockers.push('Multiple possible application forms detected. Select the correct form manually; no data entered.');
if (all.some(e=>e.type==='password'&&visible(e)) || /sign in to apply|log in to (?:apply|continue)|create (?:an? |your )?account|verify your email|verification code/i.test(body)) blockers.push('Account, sign-in or verification required. No account or credentials will be entered.');
const captchaFrames=[...document.querySelectorAll('iframe')].filter(e=>visible(e)&&/captcha|challenge/i.test(e.src));
const passiveBadge=e=>{
 try {const u=new URL(e.src);return ['www.recaptcha.net','www.google.com','www.recaptcha.google.com'].includes(u.hostname)
  && u.protocol==='https:' && /^\/recaptcha\/(?:enterprise|api2)\/anchor$/.test(u.pathname)
  && u.searchParams.get('size')==='invisible'
  && !!e.closest('.grecaptcha-badge') && e.parentElement?.classList.contains('grecaptcha-logo');}catch{return false;}
};
const accessPrompt=/verify (?:that )?you are human|access denied|unusual traffic|checking your browser/i.test(body);
const activeChallenge=accessPrompt||captchaFrames.some(e=>!passiveBadge(e));
if (activeChallenge) blockers.push('Access control or CAPTCHA detected. Manual attention required; no bypass.');
const controls=[...document.querySelectorAll('button,input[type=submit],a[role=button]')].filter(visible).map(e=>(e.innerText||e.value||e.getAttribute('aria-label')||'').trim()).filter(Boolean).slice(0,50);
const links=[...document.querySelectorAll('a[href]')].filter(visible).filter(e=>/^apply(?: now| for (?:this )?(?:job|position))?$/i.test(e.innerText.trim())).map(e=>({label:e.innerText.trim(),url:e.href}));
const aiRestricted=/(?:do not|must not|not permitted|prohibit\w*|not allow\w*|without).{0,80}\b(?:AI|artificial intelligence|ChatGPT)\b|\b(?:AI|artificial intelligence|ChatGPT)\b.{0,80}(?:not permitted|prohibit\w*|not allowed)/i.test(body.replace(/\s+/g,' '));
return {fields,blockers,controls,links,title:document.title,review_items:reviewItems,ai_policy_restricted:aiRestricted,
 access_control:{passive_badge:captchaFrames.some(passiveBadge),active_challenge:activeChallenge},
 adapter:scope?.id==='application-form'&&scope?.classList.contains('application--form')?'Greenhouse':'HTML'};
}"""


class EmployerPreparation:
    def __init__(self,engine,browser=None):
        self.engine=engine;self.browser=browser;self.session_id=None;self.instance_id=str(uuid4())


    def _documents(self,app,owner):
        if app['latest_run_id']!=self.run_id:raise ValueError('Prepared document version changed. Close this session and review the new package.')
        paths=self.engine.document_paths(app['id'],owner,readable=False)
        if 'resume' not in paths:raise ValueError('A validated resume is required.')
        return paths


    def prepare(self,app_id,owner,destination,*,basis,read_only=False,manual_handoff=False,allow_attachments=True,progress=lambda _:None):
        if not isinstance(self.browser, PlaywrightEmployerBrowser):
            raise ValueError('A synthetic fixture browser must be supplied.')
        db=self.engine.db;app=db.application(app_id,owner)
        from .application_queue import duplicate_reason
        if duplicate_reason(self.engine,owner,app['job_id']):
            raise ValueError('A prior application attempt exists. Reconciliation only; no preparation or retry.')
        with db.connect() as conn:
            if conn.execute('SELECT 1 FROM confirmed_submissions WHERE application_id=?',(app_id,)).fetchone():
                raise ValueError('Already confirmed; no repeat preparation.')
        destination=safe_url(destination,local=bool(getattr(self.browser,'local',False)))
        if self.session_id:db.employer_session(self.session_id,owner)
        active=db.active_employer_session(owner)
        if active and (active['application_id']!=app_id or active['document_run_id']!=app['latest_run_id'] or active['destination_url']!=destination):
            raise ValueError('Close the active browser session before changing application, documents or destination.')
        if urlsplit(destination).hostname in {'himalayas.app','www.indeed.com','www.linkedin.com'}:raise ValueError('Use the verified canonical employer/ATS application destination, not a discovery listing.')
        if len(basis.strip())<12:raise ValueError('Record how the canonical employer page and selected requisition were matched.')
        self.run_id=app['latest_run_id'];paths=self._documents(app,owner);run=db.run(self.run_id,owner)
        profile=db.profile(owner);_,facts=load_facts(self.engine.workspace,db,owner)
        if profile.model_dump(exclude={'writing_voice','search_preferences'})!=Profile.model_validate_json(run['profile_json']).model_dump(exclude={'writing_voice','search_preferences'}):
            raise ValueError('Applicant metadata changed after document preparation. Review the package before entering employer data.')
        if run['status']!='COMPLETE' or validate_draft(Draft.model_validate_json(run['draft_json']),profile,facts).outcome=='HARD_FAIL':raise ValueError('Current factual validation must pass before employer preparation.')
        with db.connect() as conn:row=conn.execute('SELECT id,payload_json FROM job_observations WHERE job_id=? ORDER BY observed_at DESC,rowid DESC LIMIT 1',(app['job_id'],)).fetchone()
        if not row:raise ValueError('A stored observed job with verified eligibility is required.')
        job=DiscoveredJob.model_validate_json(row['payload_json']);q=evaluate(job,profile,facts,profile.search_preferences,eligibility_answers=db.answers(owner))
        configuration=json.loads(run['configuration_json'])
        review=configuration.get('preparation_context') or {}
        # Applicant selection can resolve career direction for this one observed
        # posting. It cannot resolve a missing qualification or authorize a POST.
        approved_scope=(manual_handoff and not read_only
            and review.get('mode')=='supervised_manual_review'
            and review.get('applicant_approved_career_scope') is True
            and configuration.get('source_observation_id')==row['id']
            and destination==job.apply_url
            and q.career_status==q.eligibility_status==q.outcome=='Needs Review'
            and len(q.unverified)==1 and q.unverified==q.eligibility_issues==q.career_evidence[:1]
            and q.score==100 and not any(item.missing for item in q.requirements if item.priority=='required'))
        from .qualification_policy import employment_allowed
        from .qualification import document_preparation_hold
        from .manual_opportunity import official_review_destination
        from .application_queue import note_for, resolved_linkedin_preparation, same_preparation_posting
        note = note_for(self.engine, owner, app['job_id'])
        check = (json.loads(note['details_json']).get('form_check') or {}) if note else {}
        prohibited_employment=not employment_allowed(job,profile.search_preferences)
        ordinary_eligibility=(q.career_status==q.eligibility_status=='Eligible' and not q.unverified and q.outcome!='Rejected')
        bound_id = configuration.get('source_observation_id')
        same_posting = bound_id == row['id']
        promoted = False
        if not same_posting and manual_handoff and review.get('documents_first'):
            with db.connect() as conn:
                bound = conn.execute('SELECT payload_json FROM job_observations WHERE id=? AND job_id=?',(bound_id,app['job_id'])).fetchone()
            prepared = DiscoveredJob.model_validate_json(bound[0]) if bound else None
            same_posting = bool(prepared and same_preparation_posting(prepared,job))
            promoted = bool(prepared and resolved_linkedin_preparation(prepared,job))
        mode = review.get('mode')
        automatic_scope = (manual_handoff and review.get('documents_first')
            and (mode=='automatic_preparation' or mode=='manual_completion' and promoted)
            and same_posting and official_review_destination(job)
            and check.get('usable') and check.get('official_url') == job.job_url and check.get('application_url') == job.apply_url
            and destination == (check.get('direct_url') or job.apply_url)
            and not document_preparation_hold(job,q,profile.search_preferences))
        if (prohibited_employment or mode=='manual_completion' and not automatic_scope
                or not (automatic_scope or q.geography_status=='Eligible' and (ordinary_eligibility or approved_scope))):
            raise ValueError('Job eligibility is not suitable for supervised employer preparation.')
        details={'employer':app['company'],'job':app['title'],'destination_basis':basis[:500],
                 'owner_pid':os.getpid(),'owner_instance':self.instance_id,
                 'eligibility':{'career':q.career_status,'geography':q.geography_status,'status':q.eligibility_status,'outcome':q.outcome,'issues':q.eligibility_issues},
                 'fields':[],'questions':[],'attachments':[],'blockers':[],'read_only':read_only,
                 'documents':[{'kind':r['kind'],'relative_path':r['relative_path'],'sha256':r['sha256']} for r in db.documents(self.run_id,owner) if r['kind'] in {'resume','cover_letter'}],
                 'submission':'Not submitted during preparation; finalization requires fresh authorization and a supported contract.'}
        if not allow_attachments or not self.engine.workspace.settings().automatic_document_attachment:
            details['defer_document_uploads'] = True
        if approved_scope:
            details['eligibility']['manual_career_scope_observation']=row['id']
        if self.browser is None or isinstance(self.browser,PlaywrightEmployerBrowser):
            from .browser_recovery import windows_process_info
            details.update(browser_tracking=True,owner_creation_stamp=windows_process_info(os.getpid())[0])
        session,created=db.start_employer_session(owner,app_id,self.run_id,destination,details)
        if not created:
            if bool(json.loads(session['details_json']).get('read_only')) != read_only:
                raise ValueError('Close the current session before changing between read-only inspection and authorized preparation.')
            if self.session_id==session['id'] and self.browser:return self.scan(owner,progress=progress)
            raise ValueError('A saved session already exists. Inspect or close it before starting again.')
        self.session_id=session['id'];self.browser=self.browser
        if isinstance(self.browser,PlaywrightEmployerBrowser):self.browser.session_marker=session['id']
        self.browser.adaptive=True
        from .preparation_review import form_progress
        try:
            form_progress(progress,'opening','Opening canonical employer page')
            self.browser.open(destination)
            return self.scan(owner,progress=progress)
        except Exception as error:
            details=json.loads(db.employer_session(session['id'],owner)['details_json'])
            details['blockers']=[str(error) if isinstance(error,ValueError) else 'Browser initialization failed; no success or submission assumed. Check the V3 optional dependencies and Chrome installation.']
            details['automation_status']='Blocked — Access' if 'denied access or rate-limited' in str(error) else 'Deferred'
            return db.update_employer_session(session['id'],owner,'BLOCKED','Browser could not prepare this application',details)


    def foreground(self,owner):
        self.engine.db.employer_session(self.session_id,owner)
        if not self.browser:raise ValueError('Browser unavailable. Close the interrupted session before starting fresh.')
        self.browser.foreground()


    def close(self,owner):
        session=self.engine.db.employer_session(self.session_id,owner)
        details=json.loads(session['details_json'])
        if details.get('owner_instance')!=self.instance_id and process_alive(details['owner_pid']):
            raise ValueError('Close this session from its owning engine window; that process is still running.')
        if self.browser:self.browser.close()
        self.browser=None
        result=self.engine.db.update_employer_session(session['id'],owner,'CLOSED','Browser session closed; no submission recorded',details)
        self.session_id=None
        return result

    def scan(self, owner, *, progress=lambda _: None, **_options):
        if self.browser.manual_control:
            raise ValueError("This fixture form belongs to the applicant.")
        from .adaptive_form import prepare
        db=self.engine.db
        session=db.employer_session(self.session_id,owner)
        app=db.application(session['application_id'],owner)
        job=db.application_job(app['id'],owner)
        details=json.loads(session['details_json'])
        details['current_url']=display_url(self.browser.url)
        return prepare(self,owner,details,self._documents(app,owner),job.model_dump(),progress=progress)
