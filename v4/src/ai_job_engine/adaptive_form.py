"""Bounded preparation of rendered application surfaces without submitting."""
import hashlib,json,re,time
from pathlib import Path
from urllib.parse import urlsplit,parse_qs
from .form_completion import FIELD_DESCRIPTION, ashby_application_route

class UnsupportedForm(ValueError):pass
class HumanBoundary(UnsupportedForm):pass
class NoApplicationSurface(UnsupportedForm):pass
class NativeMethodUnsupported(UnsupportedForm):
    def __init__(self, fields):
        super().__init__('The custom fallback requires a native POST form.')
        self.fields=fields

OBSERVE=r"""() => {
 const visible=e=>!!e&&!!e.getClientRects().length&&getComputedStyle(e).visibility!=='hidden'&&!e.closest('[hidden],[aria-hidden="true"]');
""" + FIELD_DESCRIPTION + r"""
 const exposed=e=>visible(e)||(['radio','checkbox'].includes(e.type)&&[...(e.labels||[])].some(visible));
 const labelText=e=>(e.innerText||e.getAttribute('aria-label')||e.value||'').replace(/\s+/g,' ').trim();
 const explicitNext=e=>e.type==='button'&&!e.hasAttribute('formaction')&&!e.hasAttribute('formmethod')&&
     /^(?:next|continue|next step|save and continue)$/i.test(labelText(e));
 const choices='input:not([type=hidden]),textarea,select,[role=combobox],[role=checkbox],[role=radiogroup]';
 const ashby=location.origin==='https://jobs.ashbyhq.com'&&/^\/[\w-]+\/[a-f0-9-]{36}\/application\/?$/.test(location.pathname);
 const selector=ashby?'form,[role=form],#form[role=tabpanel]:has(.ashby-application-form-container)':'form,[role=form]';
 const forms=[...document.querySelectorAll(selector)].filter(f=>visible(f)&&f.querySelector(choices)&&
  (f.querySelector('input[type=file]')||/applic|candidate|apply/i.test([f.id,f.name,f.getAttribute('aria-label')].join(' '))||
   (f.querySelector('input[type=email],input[autocomplete=email]')&&[...f.querySelectorAll('button,input[type=submit]')].some(b=>visible(b)&&
    (/^(?:submit(?: (?:my |your )?application)?|apply(?: now)?|send application)$/i.test(labelText(b))||explicitNext(b))))));
 const roots=forms.filter(f=>!forms.some(other=>other!==f&&other.contains(f)));
 if(roots.length!==1)return {fields:[],buttons:[],formCount:roots.length};
 const form=roots[0];form.dataset.aijeForm=form.dataset.aijeForm||crypto.randomUUID();
 const reference=(e,a)=>(e?.getAttribute(a)||'').split(/\s+/).map(id=>document.getElementById(id)?.textContent||'').join(' ').trim();
 const clean=s=>s.replace(/\s+/g,' ').replace(/\*\s*$/,'').trim();
 const semantics={'given-name':'First name','family-name':'Last name',name:'Full name',email:'Email address',tel:'Phone number'};
 const semanticLabel=e=>clean(e.getAttribute('aria-label')||reference(e,'aria-labelledby')||[...(e.labels||[])].map(l=>{const copy=l.cloneNode(true);copy.querySelectorAll('input,textarea,select,button,[role=listbox],[role=option]').forEach(x=>x.remove());return copy.textContent}).join(' ')||semantics[e.autocomplete]||e.placeholder||'');
 const label=e=>semanticLabel(e)||e.name||'';
 const controls=[...form.querySelectorAll('input,textarea,select')].filter(e=>!e.disabled&&!e.readOnly&&!['hidden','submit','button','reset','password'].includes(e.type)&&
   !(ashby&&e.closest('.ashby-application-form-autofill-input-root'))&&(exposed(e)||(e.type==='file'&&visible(e.closest('label')||e.parentElement))));
 const seen=new Set();const fields=[];
 for(const e of controls){
  e.dataset.aijeField=e.dataset.aijeField||crypto.randomUUID();
  const group=e.closest('fieldset,[role=group],[role=radiogroup]');const title=group?.querySelector('legend')?.textContent||reference(group,'aria-labelledby')||group?.getAttribute('aria-label')||'';
  if(e.type==='radio'&&seen.has(e.name))continue;if(e.type==='radio')seen.add(e.name);
  const radios=e.type==='radio'?controls.filter(x=>x.type==='radio'&&x.name===e.name):[];
  fields.push({key:e.dataset.aijeField,label:radios.length?title||e.name:label(e),native_name:e.name||e.id,
   type:e.getAttribute('role')==='combobox'?'combobox':radios.length?'select-one':e.type||e.tagName.toLowerCase(),adaptive:true,native_type:e.getAttribute('role')==='combobox'?'combobox':e.type,
   required:e.required||e.getAttribute('aria-required')==='true'||group?.getAttribute('aria-required')==='true'||radios.some(x=>x.required),
   present:e.type==='file'?!!e.files.length:e.type==='checkbox'?e.checked:radios.length?radios.some(x=>x.checked):!!e.value,
   accept:e.accept||'',maxlength:e.maxLength>0?e.maxLength:null,description:fieldDescription(e),
   visual_candidate:!radios.length&&!semanticLabel(e)&&e.type==='text'&&!e.value&&!(e.name||'').match(/^(?:email|name|phone)$/i),
   invalid:e.getAttribute('aria-invalid')==='true',
   options:radios.length?radios.map(x=>({label:label(x),value:x.value})):e.tagName==='SELECT'?[...e.options].filter(o=>!o.disabled).map(o=>({label:o.text,value:o.value})):[],
   group_label:'',context_label:title});
 }
 const buttons=[...form.querySelectorAll('button[type=button],input[type=button]')].filter(visible).filter(explicitNext).map(b=>{b.dataset.aijeNext=b.dataset.aijeNext||crypto.randomUUID();return b.dataset.aijeNext});
 const custom=[...form.querySelectorAll('[role=combobox],[role=checkbox],[role=listbox],[role=radiogroup],[aria-required=true],[required]')]
   .filter(e=>visible(e)&&(e.tagName!=='FIELDSET'||e.getAttribute('role')==='radiogroup')&&!controls.includes(e)&&!e.querySelector('input,select,textarea'));
 for(const e of custom){e.dataset.aijeField=e.dataset.aijeField||crypto.randomUUID();
   const role=e.getAttribute('role'), labelled=semanticLabel(e)||e.getAttribute('data-label');
   const safeButton=e=>!e.matches('a,[formaction],[formmethod]')&&(!e.matches('button,input')||e.type==='button');
   const radios=role==='radiogroup'?[...e.querySelectorAll('[role=radio]')].filter(visible):[];
   const options=radios.map(r=>({label:semanticLabel(r)||labelText(r),value:semanticLabel(r)||labelText(r)}));
   const boolean=role==='checkbox'&&['true','false'].includes(e.getAttribute('aria-checked'));
   const combo=role==='combobox'&&e.hasAttribute('aria-controls')&&e.hasAttribute('aria-expanded');
   const group=radios.length>1&&radios.every(safeButton)&&options.every(o=>o.value)&&new Set(options.map(o=>o.value)).size===options.length;
   const kind=labelled&&safeButton(e)&&!e.matches('[aria-disabled=true]')?(combo?'aria-combobox':boolean?'aria-checkbox':group?'aria-radio':'custom'):'custom';
   fields.push({key:e.dataset.aijeField,label:labelled||'Custom application control',
    native_name:e.getAttribute('name')||e.id,type:kind==='aria-combobox'?'combobox':kind==='aria-radio'?'select-one':kind,
    native_type:kind,adaptive:true,invalid:e.getAttribute('aria-invalid')==='true',
    required:e.hasAttribute('required')||e.getAttribute('aria-required')==='true',present:false,options,accept:''});}
 const scripted=(!form.matches('form')||(!form.hasAttribute('method')&&!form.hasAttribute('action')))&&
     [...form.querySelectorAll('button,[role=button]')].some(b=>visible(b)&&(explicitNext(b)||/^(?:submit(?: application)?|send application|apply now)$/i.test(labelText(b))));
 const body=document.body.innerText;return {fields,buttons,formCount:1,formKey:form.dataset.aijeForm,
  text:body,blocked:!!document.querySelector('input[type=password]')||/sign in to apply|create (?:an? |your )?account|verification code|verify your email|access denied|verify you are human/i.test(body),
  method:scripted?'scripted':form.method,action:scripted?'':form.action};
}"""

def normalized(value):return ' '.join(re.sub(r'[^a-z0-9]+',' ',value.casefold()).split())

def observe(browser,job,*,human_review=False):
    """Observe application controls only after stored employer/job identity binds."""
    from .employer import origin,SNAPSHOT
    from .preparation_review import browser_read
    ashby=ashby_application_route(browser.url)
    if ashby and (ashby!=ashby_application_route(job.get('apply_url') or job.get('job_url',''))):
        raise UnsupportedForm('Ashby employer or requisition changed; no data entered.')
    root=browser_read(browser,browser.page,SNAPSHOT)
    if root.get('access_control',{}).get('active_challenge') and not human_review:raise HumanBoundary('Employer verification requires the applicant.')
    security_prefixes=('Account, sign-in or verification required.','Access control or CAPTCHA detected.')
    if any(not (human_review and b.startswith(security_prefixes)) for b in root.get('blockers',[])):
        raise UnsupportedForm('Employer security/account or ambiguous-form boundary requires review.')
    text=browser.page.title()+' '+browser.page.locator('body').inner_text(timeout=3000)
    text+=' '+' '.join(browser.page.locator('img[alt]').evaluate_all('(images)=>images.map(e=>e.alt)'))
    if any(normalized(value) not in normalized(text) for value in (job['company'],job['title'])):
        raise UnsupportedForm('Visible employer/job identity is not established; no data entered.')
    found=[]
    for frame in browser.page.frames:
        if frame!=browser.page.main_frame:
            element=frame.frame_element()
            if not element.is_visible():continue
            p=urlsplit(frame.url);query=parse_qs(p.query)
            same=origin(frame.url)==origin(browser.url)
            req=str(job.get('source_id',''))
            official=(p.scheme=='https' and p.hostname in {'boards.greenhouse.io','job-boards.greenhouse.io','jobs.lever.co','jobs.eu.lever.co'}
                and req and (req in p.path.split('/') or req in query.get('token',[])))
            board=job.get('board','')
            if not same and not (official and board and (board in p.path.split('/') or board in query.get('for',[]))):continue
        if not human_review and not getattr(browser,'manual_control',False):
            guard_id=frame.evaluate(browser._preparation_controls)
            if guard_id:browser._guarded_frames[frame]=guard_id
        security=browser_read(browser,frame,SNAPSHOT)
        if security.get('access_control',{}).get('active_challenge') and not human_review:raise HumanBoundary('Employer verification requires the applicant.')
        state=browser_read(browser,frame,OBSERVE)
        if state.get('blocked') and not human_review:raise HumanBoundary('Account/authentication boundary in application; no automatic action.')
        if state['formCount']>1:raise UnsupportedForm('Ambiguous application forms; automatic selection unsupported.')
        if state['fields']:found.append((frame,state))
    if not found:raise NoApplicationSurface('No accessible application frame with native controls.')
    if len(found)!=1:raise UnsupportedForm('No unique accessible application frame with native controls.')
    frame,state=found[0]
    if state.get('method')!='scripted' and origin(state.get('action') or '')!=origin(frame.url):
        raise UnsupportedForm('Custom form destination/method is not bound to the verified application origin.')
    if (state.get('method') or '').lower() not in {'post','scripted'}:
        raise NativeMethodUnsupported(state['fields'])
    browser._adaptive_frame=frame;browser._adaptive_state=state
    from .visual_form import apply_visual_labels
    apply_visual_labels(browser,state['fields'],allow_capture=not human_review)
    return {'fields':state['fields'],'blockers':[],'controls':[],'links':[],'adapter':'Adaptive HTML',
        'review_items':[],'ai_policy_restricted':root.get('ai_policy_restricted',False),
        'access_control':root.get('access_control',{})}


APPLY_ENTRY_CONTROL=r"""allowed => {
 const labels=/^apply(?: now| for (?:this )?(?:job|position))?$/i;
 const samePage=new URL(location.href);samePage.hash='';
 const visible=e=>e.getClientRects().length&&getComputedStyle(e).visibility==='visible'&&!e.closest('[hidden],[aria-hidden=true],[inert]');
 if ([...document.querySelectorAll('input[type=email],input[type=file],textarea,input[required]:not([type=search]):not([type=hidden])')].some(visible)) return null;
 const candidates=[...document.querySelectorAll('a[href],button,input[type=button]')].filter(e=>{
  if (!visible(e) || e.closest('form,[role=form],dialog,[role=dialog]') ||
      e.form || e.matches(':disabled,[aria-disabled=true],[formaction],[formmethod],[formtarget]')) return false;
  const ref=(e.getAttribute('aria-labelledby')||'').split(/\s+/).map(id=>document.getElementById(id)?.innerText||'').join(' ').trim();
  if (!labels.test((ref||e.getAttribute('aria-label')||e.innerText||e.value||'').replace(/\s+/g,' ').trim())) return false;
  if (e.tagName!=='A') return !e.hasAttribute('type') || e.type==='button';
  if (e.hasAttribute('download') || (e.target && e.target!=='_self')) return false;
  const destination=new URL(e.href);const hasFragment=!!destination.hash;destination.hash='';
  return destination.href===samePage.href ? hasFragment : allowed.includes(destination.href) && !hasFragment;
 });
 if (candidates.length===1) return candidates[0];
 if (candidates.length>1 && candidates.every(e=>e.tagName==='A' && e.href===candidates[0].href && allowed.includes(e.href)))
  return candidates[0];
 return null;
}"""


def open_application_entry(browser,job,*,deadline,inspection_only=False,progress=lambda _:None):
    """Make one guarded Apply gesture on a verified listing with no visible form."""
    from .employer import safe_url,security_endpoint_only
    from .preparation_review import form_progress
    def blocked():
        return browser.blocking_requests and not (inspection_only and security_endpoint_only(browser))
    def visible_identity():
        headings=browser.page.locator('h1:visible,h2:visible').all_inner_texts()
        identity=normalized(' '.join([browser.page.title(),*headings]))
        return all(job.get(key) and normalized(job[key]) in identity for key in ('company','title'))
    if (not hasattr(browser,'application_entry_used') or browser.application_entry_used or browser.manual_control
        or browser.pending_submission or blocked() or browser.human_challenge()['kind']!='NONE'):
        return None
    listed=safe_url(job.get('apply_url') or job['job_url'],local=browser.local)
    visible=safe_url(browser.url,local=browser.local)
    listing=urlsplit(listed)
    if visible!=listed or listing.query or time.monotonic()>=deadline:
        return None
    if not visible_identity():
        return None
    path=listing.path.rstrip('/')
    destinations={listed,listing._replace(path=path+'/').geturl()}
    for ending in ('apply','application'):
        child=path+'/'+ending
        destinations.update(listing._replace(path=value).geturl() for value in (child,child+'/'))
    control=browser.page.evaluate_handle(APPLY_ENTRY_CONTROL,sorted(destinations))
    try:
        element=control.as_element()
        if element is None:return None
        target=element.evaluate("e=>e.tagName==='A'?e.href:''")
        browser.application_entry_used=True
        browser.application_entry_navigation=destinations
        try:
            timeout=max(1,min(2500,(deadline-time.monotonic())*1000))
            form_progress(progress,'navigation','Navigating to the application')
            if target in destinations and target!=listed:
                # Follow a published URL with a bounded GET. Client-side
                # click handlers can leave the listing open despite its href.
                browser.navigate(target,timeout=timeout)
            else:
                element.click(timeout=timeout)
            while time.monotonic()<deadline:
                if blocked() or safe_url(browser.url,local=browser.local) not in destinations:
                    raise UnsupportedForm('Apply requested an unverified navigation or write. No applicant data entered.')
                if browser.human_challenge()['kind']!='NONE':
                    raise HumanBoundary('Employer verification requires the applicant.')
                try:
                    snapshot=observe(browser,job)
                except NoApplicationSurface:
                    browser.page.wait_for_timeout(min(150,max(1,(deadline-time.monotonic())*1000)))
                    continue
                if not visible_identity():
                    raise UnsupportedForm('Apply did not produce the verified employer and job identity. No applicant data entered.')
                if not blocked() and safe_url(browser.url,local=browser.local) in destinations:
                    return snapshot
                raise UnsupportedForm('Apply requested an unverified navigation or write. No applicant data entered.')
            raise UnsupportedForm('Apply did not expose a verified employer form within the inspection budget.')
        finally:
            browser.application_entry_navigation=None
    finally:
        control.dispose()


def classify(field,profile,answers,app_id,job):
    from .employer import classify_field
    f=dict(field)
    if f.get('native_type') in {'checkbox','aria-checkbox'}:
        # Only an explicitly supported Answer Bank question can drive consent.
        f.update(type='select-one',options=[{'label':'Yes','value':'Yes'},{'label':'No','value':'No'}])
        result=classify_field(f,profile,answers,app_id,job=job)
        if result.get('classification')=='Verified':
            value=result.get('value')
            if not result.get('answer_id') or value not in ('Yes','No',True,False):
                return {'classification':'Needs Attention','reason':'No explicit Boolean answer.'}
            result['value']=value is True or value=='Yes'
        return result
    result=classify_field(f,profile,answers,app_id,job=job)
    from .answer_bank import question_meaning,review_only
    label=(field.get('context_label','')+' '+field['label']).strip()
    if result.get('classification')=='Verified' and not result.get('answer_id') and (
        review_only(label) or (question_meaning(field['label']) or '').startswith('demographic_')):
        return {'classification':'Needs Attention','reason':'Sensitive choice requires an explicitly approved answer.'}
    return result

def locator(browser,field):
    target=browser._adaptive_frame.locator('[data-aije-field="'+field['key']+'"]')
    if target.count()!=1:raise UnsupportedForm('Application control changed; reinspection required.')
    return target


def _aria_combobox(browser, element, field, value, verify):
    """Use a unique named option and independently check the closed trigger."""
    from .employer import field_value_equivalent
    value=str(value)
    menu_id=element.get_attribute('aria-controls')
    if not menu_id or not re.fullmatch(r'[\w:.-]+',menu_id):
        raise UnsupportedForm('Dropdown has no single associated option list.')
    menu=browser._adaptive_frame.locator('[role=listbox][id='+json.dumps(menu_id)+']')
    option=menu.get_by_role('option',name=value,exact=True,include_hidden=True)
    def matches_trigger():
        return (element.get_attribute('aria-expanded')=='false' and
                field_value_equivalent(element.inner_text(timeout=1500).strip(),value,field))
    if matches_trigger():
        return True
    if verify:
        return False
    current=normalized(element.inner_text(timeout=1500))
    if current and not re.fullmatch(r'(?:select|choose)(?: an? | )?(?:country|state|option|value)?',current):
        raise UnsupportedForm('Existing dropdown choice differs; preserve it.')
    if element.get_attribute('aria-expanded')!='true':
        element.click(timeout=2000)
    option.wait_for(state='visible',timeout=2000)
    if menu.count()!=1 or option.count()!=1 or not option.evaluate(
            "e=>!e.matches('a,[formaction],[formmethod],[aria-disabled=true]')&&(!e.matches('button,input')||e.type==='button')"):
        raise UnsupportedForm('No unique safe approved dropdown option.')
    option.click(timeout=2000)
    return matches_trigger() and (not option.count() or option.get_attribute('aria-selected')=='true')


def fill(browser,field,value,*,verify=False):
    from .employer import field_value_equivalent
    if not verify:browser._require_preparation_control()
    element=locator(browser,field);kind=field['native_type']
    if kind=='radio':
        options=[o for o in field['options'] if str(value).casefold() in {o['label'].casefold(),o['value'].casefold()}]
        if len(options)!=1:raise UnsupportedForm('No unique approved radio option.')
        group=browser._adaptive_frame.locator('[data-aije-form="'+browser._adaptive_state['formKey']+'"] input[type=radio]')
        choices=[r for r in group.all() if r.get_attribute('name')==field['native_name']]
        selected=[r for r in choices if r.is_checked()]
        if selected and selected[0].input_value()!=options[0]['value']:raise UnsupportedForm('Existing radio answer differs; preserve it.')
        target=[r for r in choices if r.input_value()==options[0]['value']]
        if len(target)!=1:raise UnsupportedForm('Radio options changed.')
        if not verify:target[0].check()
        valid=target[0].is_checked()
    elif kind=='aria-radio':
        choices=element.get_by_role('radio',name=str(value),exact=True)
        all_choices=element.get_by_role('radio')
        if choices.count()!=1 or all_choices.count()!=len(field['options']):
            raise UnsupportedForm('Radio options changed or the approved choice is ambiguous.')
        selected=element.locator('[role=radio][aria-checked=true]')
        if selected.count()>1 or (selected.count() and choices.get_attribute('aria-checked')!='true'):
            raise UnsupportedForm('Existing radio answer differs; preserve it.')
        if not verify and choices.get_attribute('aria-checked')!='true':choices.click(timeout=2000)
        valid=choices.get_attribute('aria-checked')=='true' and selected.count()==1
    elif kind=='aria-checkbox':
        if not isinstance(value,bool):raise UnsupportedForm('Explicit approved checkbox answer required.')
        current=element.get_attribute('aria-checked')
        if current not in {'true','false'} or current=='true' and not value:
            raise UnsupportedForm('Existing checkbox differs; preserve it.')
        if not verify and (current=='true')!=value:element.click(timeout=2000)
        valid=element.get_attribute('aria-checked')==str(value).lower()
    elif kind=='checkbox':
        if not isinstance(value,bool):raise UnsupportedForm('Explicit approved checkbox answer required.')
        if element.is_checked() and not value:raise UnsupportedForm('Existing checkbox differs; preserve it.')
        if not verify:element.set_checked(value)
        valid=element.is_checked()==value
    elif kind=='select-one':
        matches=[o for o in field['options'] if str(value).casefold() in {o['label'].casefold(),o['value'].casefold()}]
        if len(matches)!=1:raise UnsupportedForm('No unique approved select option.')
        current=element.evaluate('(e)=>e.selectedOptions[0]?.disabled?"":e.value')
        if current and current!=matches[0]['value']:raise UnsupportedForm('Existing selection differs; preserve it.')
        if not verify:element.select_option(value=matches[0]['value'])
        valid=element.input_value()==matches[0]['value']
    elif kind=='aria-combobox':
        valid=_aria_combobox(browser,element,field,value,verify)
    elif kind=='combobox':
        if element.evaluate('(e)=>e.tagName!=="INPUT"'):
            raise UnsupportedForm('Custom dropdown has no supported native input.')
        current=element.input_value()
        if current and not field_value_equivalent(current,str(value),field):
            raise UnsupportedForm('Existing dropdown choice differs; preserve it.')
        list_id=element.get_attribute('aria-controls')
        menus=browser._adaptive_frame.locator('[role=listbox][id='+json.dumps(list_id or '')+']')
        if not list_id or menus.count()>1:
            raise UnsupportedForm('Dropdown has no unique associated list of options.')
        option=menus.get_by_role('option',name=str(value),exact=True,include_hidden=True)
        if not current and not verify:
            element.fill(str(value))
            try:
                option.wait_for(state='visible',timeout=2000)
                if menus.count()!=1 or option.count()!=1:
                    raise UnsupportedForm('No unique exact approved dropdown option.')
                option.click(timeout=3000)
            except Exception:
                if element.input_value()==str(value):element.fill('')
                raise
        valid=(field_value_equivalent(element.input_value(),str(value),field) and element.get_attribute('aria-expanded')=='false'
               and option.count()==1 and option.get_attribute('aria-selected')=='true')
    elif kind in {'text','email','tel','url','number','textarea'}:
        current=element.input_value()
        if current and not field_value_equivalent(current,str(value),field):raise UnsupportedForm('Existing response differs; preserve it.')
        if not verify and not current:element.fill(str(value))
        valid=field_value_equivalent(element.input_value(),str(value),field)
    else:raise UnsupportedForm('Native interaction not supported by this fallback.')
    if not valid or not element.evaluate('(e)=>e.getAttribute("aria-invalid")!=="true"&&(!e.validity||e.validity.valid)'):
        raise UnsupportedForm('Approved value did not persist or employer reported a validation error.')

def attachment(browser,field,path,*,verify=False):
    from .form_completion import accepts_file, set_prepared_file
    if not verify:browser._require_preparation_control()
    element=locator(browser,field);path=Path(path)
    if not accepts_file(field,path):
        raise UnsupportedForm('Prepared document format is not accepted by this field.')
    if ashby_application_route(browser.url) and browser._adaptive_frame==browser.page.main_frame:
        from .ashby_attachment import attach
        if not verify:
            return attach(browser,field,path,element)
        return browser.verify_attachment(field,path)
    expected=hashlib.sha256(path.read_bytes()).hexdigest()
    if field.get('document_sha256',expected)!=expected:
        raise UnsupportedForm('Approved attachment changed before selection.')
    count=element.evaluate('(e)=>e.files.length')
    if count==0:
        if verify:raise UnsupportedForm('Previous file selection is no longer present; no repeat upload.')
        set_prepared_file(element, path)
    digest=element.evaluate("""async e=>{if(e.files.length!==1)return null;const f=e.files[0];return {name:f.name,sha256:[...new Uint8Array(await crypto.subtle.digest('SHA-256',await f.arrayBuffer()))].map(x=>x.toString(16).padStart(2,'0')).join('')}}""")
    if not digest or digest['name']!=path.name or digest['sha256']!=expected:raise UnsupportedForm('Selected file differs from approved document; no replacement attempted.')
    if not element.evaluate('(e)=>e.getAttribute("aria-invalid")!=="true"&&e.validity.valid'):
        raise UnsupportedForm('The form reported a validation error for this document.')
    return {'status':'Native file selection and bytes verified; employer storage acceptance not established','sha256':digest['sha256'],'remote_accepted':False}

def prepare(controller,owner,details,paths,job,*,progress=lambda _:None,structured_verified=False):
    """Bounded observe/act/verify, preserving independent progress and one session."""
    from .preparation_review import (VERIFICATION_SECONDS,blocked_draft_only,defer_optional_verification,
                                     form_progress,has_progress,record,remaining,stopped_field_questions,
                                     verification_time_left,verification_timed_out)
    from .employer import display_url
    from .form_completion import NarrativeAnswers, attachment_first, attachment_path, digest
    browser=controller.browser;db=controller.engine.db;session=db.employer_session(controller.session_id,owner)
    details.pop('automation_status',None);details.pop('form_completed',None)
    stages=details.setdefault('automation_stages',[])
    if 'adaptive' not in stages:stages.append('adaptive')
    profile=db.profile(owner);answers=db.answers(owner);started=time.monotonic();history=set();steps=0
    prior_step_actions=[]
    previous_deadline=getattr(browser,'_verification_deadline',None);optional_verification=False
    narrative=NarrativeAnswers(controller.engine,session,profile,enabled=not details.get('read_only'))
    def answer(field):
        if details.get('defer_document_uploads') and field['type'] == 'file':
            return {'classification': 'Needs Attention', 'reason': 'Attach this document during your review.'}
        return narrative.answer(field,classify(field,profile,answers,session['application_id'],job))
    filled={f['key']:f for f in details.get('fields',[])}
    def finish(status,message,**extra):
        details['fields']=list(filled.values())
        details['adaptive_history']=[*details.get('adaptive_history',[]),{'state':status,'stage':message}][-20:]
        details.update(extra)
        return db.update_employer_session(session['id'],owner,status,message,details)
    def review(message,*,complete=False):
        controller._documents(db.application(session['application_id'],owner),owner)
        details['fields']=list(filled.values());details['adaptive_steps']=steps
        details['form_completed']=complete
        # Custom layouts may be useful even before confirmation support exists.
        from .lever_submission import posting
        from .greenhouse_submission import route_posting
        known=bool(posting(browser.url,local=browser.local) or route_posting(browser.url,local=browser.local))
        record(details,session['id'],complete=complete,observation_supported=known)
        return finish('READY_FOR_REVIEW',message)
    try:
        for iteration in range(8):
            optional_verification=False;browser._verification_deadline=previous_deadline
            if time.monotonic()-started>60:raise UnsupportedForm('Bounded form-completion budget exhausted.')
            try:
                form_progress(progress,'recognition','Recognizing rendered form fields')
                try:
                    if not iteration and ashby_application_route(browser.url):
                        # The blank feasibility probe can finish hydration
                        # before this new managed window has rendered the form.
                        browser.page.locator('#form[role=tabpanel]:has(.ashby-application-form-container)').wait_for(
                            state='visible',timeout=8000)
                    snapshot=observe(browser,job)
                except NoApplicationSurface:
                    if iteration or structured_verified:raise
                    snapshot=open_application_entry(browser,job,deadline=min(started+60,time.monotonic()+4),
                                                    inspection_only=bool(details.get('read_only')),progress=progress)
                    if snapshot is None:raise
                    form_progress(progress,'recognition','Recognized the application form')
            except NativeMethodUnsupported as error:
                # A hosted client may submit through its own JavaScript. A
                # native-method mismatch before any adaptive action must not
                # erase the structured pass when that hosted contract binds.
                if not structured_verified or iteration or browser.blocking_requests:
                    raise
                from .preparation_review import passive_contract
                app=db.application(session['application_id'],owner)
                try:
                    passive_contract(browser,app,profile,job,hosted_only=True)
                except ValueError as contract_error:
                    raise UnsupportedForm(str(contract_error)) from contract_error
                browser.adaptive=False
                details['adaptive_fallback_reason']=str(error)
                represented={item['key'] for name in ('fields','questions','attachments')
                             for item in details[name] if 'key' in item}
                details['questions'].extend(remaining(field,'Finish this control in the employer form.')
                    for field in error.fields if field['key'] not in represented)
                return review('Verified structured preparation retained; finish the checklist in this same form.')
            details['adapter']='Adaptive HTML';unknown=[]
            details['current_url']=display_url(browser.url)
            if details.get('read_only'):
                details['form_fields']=[dict(label=f['label'],type=f['type'],required=f['required'],classification='Inspection only') for f in snapshot['fields']]
                return finish('NEEDS_ATTENTION','Read-only adaptive inspection complete; no values or files entered.')
            if getattr(browser,'blocking_requests',0):
                raise UnsupportedForm('Unverified background requests were blocked before applicant entry; reconcile before preparing.')
            if snapshot.get('ai_policy_restricted'):
                details['questions']=[remaining({'label':'Employer AI policy','required':True},'Applicant must review the employer policy.',kind='applicant')]
                return finish('NEEDS_ATTENTION','Employer AI policy needs applicant review.')
            db.update_employer_session(session['id'],owner,'FILLING','Filling independent approved controls',details)
            for field in attachment_first(snapshot['fields'],details):
                if browser.human_challenge()['kind']!='NONE':raise HumanBoundary('Employer verification requires the applicant; automatic filling paused.')
                if field.get('native_type')=='custom':
                    unknown.append(remaining(field,'Custom control requires manual completion.'));continue
                result=answer(field)
                if result['classification']!='Verified':
                    unknown.append(remaining(field,result.get('reason') or 'No approved answer is available.',kind=result.get('attention_kind','applicant')));continue
                # Recheck provenance before entry, not after a stale answer is entered.
                entry=db.answer(result['answer_id'],owner) if result.get('answer_id') else None
                if entry and (entry.status!='APPROVED' or entry.revision!=result['answer_revision']):
                    raise UnsupportedForm('Approved answer changed during preparation.')
                form_progress(progress,'attachment' if result.get('document') else 'filling','Preparing approved '+field['label'])
                try:
                    if result.get('document'):
                        kind=result['document'];controller._documents(db.application(session['application_id'],owner),owner)
                        path=attachment_path(controller.engine,session,details,field,kind,paths,render=True)
                        previous=next((a for a in details['attachments'] if a['kind']==kind),None)
                        if previous and (previous.get('receipt',{}).get('remote_accepted') or previous.get('receipt',{}).get('provider')=='Lever native multipart'):
                            browser.verify_attachment(field,path);previous['key']=field['key'];previous['verified_in_current_form']=True
                        else:
                            if previous and not locator(browser,field).evaluate('(e)=>e.files.length'):
                                raise UnsupportedForm('Previous file selection is missing; no automatic repeat upload.')
                            attempts=details.setdefault('upload_attempts',{})
                            attempted=kind in attempts
                            if not attempted:
                                variant=details.get('document_variants',{}).get(kind)
                                attempts[kind]={'sha256':variant['pdf_sha256'] if variant else digest(path),'receipt_verified':False}
                                db.update_employer_session(session['id'],owner,'FILLING','Selecting approved document once',details)
                            receipt=attachment(browser,{**field,'document_sha256':attempts[kind]['sha256']},path,verify=attempted)
                            attempts[kind]['receipt_verified']=True
                            item={'key':field['key'],'label':field['label'],'kind':kind,'filename':path.name,
                                'status':receipt['status'],'sha256':receipt['sha256'],'receipt':receipt,'verified_in_current_form':True}
                            if previous:previous.update(item)
                            else:details['attachments'].append(item)
                    else:
                        fill(browser,field,result['value'],verify=field['key'] in filled)
                        first=field['key'] not in filled
                        filled[field['key']]={'key':field['key'],'label':field['label'],'status':'Approved value read back',
                            'source':result.get('source','approved evidence'),'source_type':result.get('source_type','approved_fact'),
                            **({'fact_ids':result['fact_ids']} if result.get('fact_ids') else {}),
                            **({'answer_id':entry.id,'answer_revision':entry.revision} if entry else {})}
                        if entry and first:db.record_answer_use(owner,session['id'],field['key'],field['label'],entry.id,entry.revision)
                except (UnsupportedForm,ValueError) as error:
                    filled.pop(field['key'],None)
                    if result.get('document'):
                        for item in details['attachments']:
                            if item['kind']==result['document']:item['verified_in_current_form']=False
                    unknown.append(remaining(field,str(error) if isinstance(error,UnsupportedForm) else 'Approved value or attachment could not be verified; finish manually.'))
                except Exception:
                    filled.pop(field['key'],None)
                    unknown.append(remaining(field,'Control interaction did not verify; no action replayed.'))
                details['fields']=list(filled.values());details['questions']=unknown
                if getattr(browser,'blocking_requests',0):
                    if not blocked_draft_only(browser,details):
                        raise UnsupportedForm('A remote save/upload request was blocked; review the retained browser without retrying.')
                    break
                db.update_employer_session(session['id'],owner,'FILLING','Verified independent form progress',details)
            details['questions']=[*prior_step_actions,*unknown]
            form_progress(progress,'verification','Verifying completed fields and attachments')
            optional_verification=True
            browser._verification_deadline=time.monotonic()+VERIFICATION_SECONDS
            browser.page.wait_for_timeout(250)
            current=observe(browser,job)
            draft_stopped=blocked_draft_only(browser,details)
            if getattr(browser,'blocking_requests',0) and not draft_stopped:
                raise UnsupportedForm('Remote write blocked; review the retained browser without retrying.')
            # Final readback, including fields populated in earlier structured passes.
            current_by_key={f['key']:f for f in current['fields']}
            for key in list(filled):
                verification_time_left(browser)
                field=current_by_key.get(key)
                if draft_stopped and (not field or field.get('native_name') in browser.blocked_draft_paths):
                    filled.pop(key)
                    continue
                if not field:continue  # Prior completed step remains historical evidence.
                result=answer(field)
                try:
                    if 'value' not in result:raise UnsupportedForm('Approved support changed; review this response.')
                    fill(browser,field,result['value'],verify=True)
                except Exception as error:
                    if verification_timed_out(error):raise
                    filled.pop(key,None);unknown.append(remaining(field,'Final readback did not verify; review this field.'))
            for item in details['attachments']:
                verification_time_left(browser)
                field=next((f for f in current['fields'] if f['type']=='file' and classify(f,profile,answers,session['application_id'],job).get('document')==item['kind']),None)
                field=field or {'key':item['key'],'label':item.get('label',item['kind']),'type':'file','required':True,'accept':''}
                try:
                    path=attachment_path(controller.engine,session,details,field,item['kind'],paths)
                    if item.get('receipt',{}).get('provider') or item.get('receipt',{}).get('remote_accepted'):
                        browser.verify_attachment(field,path)
                    else:attachment(browser,{**field,'document_sha256':item['sha256']},path,verify=True)
                    item['verified_in_current_form']=True
                except Exception as error:
                    if verification_timed_out(error):raise
                    item['verified_in_current_form']=False
                    unknown.append(remaining(field,'Attachment no longer verifies in this form; no repeat upload.'))
            if draft_stopped:
                details['fields']=list(filled.values())
                if (not has_progress(details) or not blocked_draft_only(browser,details)
                        or display_url(browser.url)!=details['current_url']
                        or browser.human_challenge()['kind']!='NONE'):
                    raise UnsupportedForm('Draft save was stopped. No verified preparation can be handed over.')
                stopped_field_questions(browser,current['fields'],details)
                details['draft_save_stopped']=True
                details['blocked_requests']=browser.blocked_request_details
                return review('Automatic draft saving stopped. Review verified work in the same form.')
            if {f['key'] for f in current['fields']}!={f['key'] for f in snapshot['fields']}:continue
            required=[q for q in unknown if q['required']]
            buttons=browser._adaptive_state['buttons']
            if buttons and not required:
                optional_verification=False;browser._verification_deadline=previous_deadline
                if len(buttons)!=1 or steps>=4:
                    unknown.append(remaining({'label':'Continue to the next step','required':True},'Choose the next step in the existing browser.'))
                    details['questions']=[*prior_step_actions,*unknown]
                    return review('Verified partial preparation retained for human review.')
                marker=(browser._adaptive_frame.url,tuple(f['key'] for f in current['fields']))
                if marker in history:
                    unknown.append(remaining({'label':'Continue to the next step','required':True},'The preceding control did not advance. Continue manually.'))
                    details['questions']=[*prior_step_actions,*unknown]
                    return review('Verified partial preparation retained for human review.')
                history.add(marker);steps+=1
                prior_step_actions.extend(item for item in unknown if item not in prior_step_actions)
                form_progress(progress,'navigation','Opening the next application step')
                browser._adaptive_frame.locator('[data-aije-next="'+buttons[0]+'"]').click(timeout=3000)
                browser.page.wait_for_timeout(250)
                if getattr(browser,'blocking_requests',0):raise UnsupportedForm('Multi-step action requested unsupported remote writes; no retry.')
                continue
            if has_progress({**details,'fields':list(filled.values())}):
                details['questions']=[*prior_step_actions,*unknown]
                return review('Prepared for your review; finish the remaining actions in this same form.',complete=not required and not buttons)
            return finish('INTERRUPTED','No independent form progress could be verified.',automation_status='Deferred')
        if has_progress({**details,'fields':list(filled.values())}):
            details['questions'].append(remaining({'label':'Remaining dynamic form controls','required':True},'Bounded inspection ended; continue manually.'))
            return review('Verified partial preparation retained for human review.')
        raise UnsupportedForm('Dynamic form did not stabilize within bounded inspections.')
    except Exception as error:
        if optional_verification and verification_timed_out(error):
            details['fields']=list(filled.values())
            recovered=defer_optional_verification(controller.engine,session,browser,details)
            if recovered:return recovered
        if isinstance(error,HumanBoundary):
            details['questions']=[*details.get('questions',[]),remaining({'label':'Employer verification or authentication','required':True},'Complete the employer security step yourself.',kind='applicant')]
            details['human_handoff']={'challenge_type':browser.human_challenge()['kind'],'observer_active':False}
            if has_progress({**details,'fields':list(filled.values())}):
                details['fields']=list(filled.values())
                record(details,session['id'],observation_supported=False)
            return finish('NEEDS_ATTENTION','Employer human verification required.')
        details['technical_error_type']=type(error).__name__
        details['blockers']=[str(error) if isinstance(error,UnsupportedForm) else 'Native interaction failed; no action replayed.']
        details['blocked_requests']=getattr(browser,'blocked_request_details',[])
        return finish('INTERRUPTED','Automatic completion deferred; saved form preserved.',automation_status='Deferred')
    finally:browser._verification_deadline=previous_deadline
