"""One shared, one-session manual completion queue. Never clicks Submit.

The human owns final browser actions. A DB attempt is claimed by passive
request events, never an interception gate. Historical UNKNOWN attempts can
only be reviewed/reconciled. No automatic requests or retries are made.
"""
import json
import math
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

MANUAL_WINDOW_SECONDS = 30 * 60


def observation_countdown(handoff, *, clock=time.monotonic):
    """Local UI text only; no browser polling, DB writes or automatic renewal."""
    deadline = getattr(handoff, 'deadline', 0) if handoff else 0
    if not deadline:
        return 'Observation not armed. Continue Application begins manual completion.'
    remaining = max(0, math.ceil(deadline - clock()))
    if not handoff.active and getattr(handoff,'request_claimed',False):
        return 'Observation stopped. Check the recorded result; never retry an uncertain submission.'
    if not remaining:
        return 'Observation window expired; tracking inactive. Chrome remains under your control.'
    if not handoff.active:
        return 'Observation stopped. Check the application result before any further action.'
    return f'Passive observation: {remaining // 60:02d}:{remaining % 60:02d} remaining; you control Chrome.'

CHALLENGE_STATE=r"""() => {
 const visible=e=>!!(e&&e.getClientRects().length&&getComputedStyle(e).visibility!=='hidden');
 const text=document.body?.innerText||'';
 const login=[...document.querySelectorAll('input[type=password]')].some(visible)||
   /sign in to apply|log in to (?:apply|continue)|access denied|unusual traffic|checking your browser/i.test(text);
 const email=document.querySelector('#email-verification');
 const emailCode=visible(email)&&[...email.querySelectorAll('input')].some(visible);
 const genericCode=[...document.querySelectorAll('input[autocomplete="one-time-code"]')].some(visible)&&
   /email|verification|security code/i.test(text);
 const captcha=[...document.querySelectorAll('iframe')].some(e=>{
   if(!visible(e)||!/captcha|challenge/i.test(e.src))return false;
   const r=e.getBoundingClientRect();if(r.width<100||r.height<40)return false;
   try {const u=new URL(e.src),fragment=new URLSearchParams(u.hash.slice(1));
     if(u.protocol==='https:'&&(u.hostname==='hcaptcha.com'||u.hostname.endsWith('.hcaptcha.com'))&&
       fragment.get('frame')==='checkbox'&&fragment.get('size')==='invisible')return false;
     return !(u.protocol==='https:'&&['www.google.com','www.recaptcha.net','www.recaptcha.google.com'].includes(u.hostname)&&
       /^\/recaptcha\/(?:enterprise|api2)\/anchor$/.test(u.pathname)&&u.searchParams.get('size')==='invisible'&&e.closest('.grecaptcha-badge'));}
   catch{return true;}
 })||/verify (?:that )?you are human|complete the (?:captcha|security check)/i.test(text);
 return {kind:login?'AUTHENTICATION':emailCode||genericCode?'EMAIL_VERIFICATION':captcha?'CAPTCHA':'NONE',
   supported_email:!!emailCode};
}"""


def saved_challenge(details):
    kind=details.get('human_handoff',{}).get('challenge_type','NONE')
    if kind!='NONE':return kind
    if any(b.startswith('Access control or CAPTCHA detected.') for b in details.get('blockers',[])):return 'CAPTCHA'
    if any(f.get('security_code') for f in details.get('form_fields',[])):return 'EMAIL_VERIFICATION'
    return 'NONE'


def queue_state(session,attempt):
    details=json.loads(session['details_json']);handoff=details.get('human_handoff',{})
    if attempt:
        if attempt['state']=='CONFIRMED':return 'Submitted — Confirmed'
        if attempt['state']=='UNKNOWN':
            return 'Awaiting Verification' if session['state']!='CLOSED' and (handoff.get('verified_nonacceptance') or
                (handoff.get('passive_observation') and handoff.get('observer_active') and
                 handoff.get('challenge_type') not in {None,'NONE'})) else 'UNKNOWN'
        return 'Human Action in Progress'
    if session['state']=='CLOSED':return 'Session Expired'
    if details.get('automation_status') in {'Deferred','Unsupported Automation','Blocked — Access'}:return details['automation_status']
    if details.get('read_only'):return 'Needs Attention'
    expired=handoff.get('attention_reason','').startswith('Manual completion authorization expired.')
    if handoff.get('attention_reason') and not expired:return 'Needs Attention'
    if saved_challenge(details)!='NONE':return 'Awaiting Verification'
    if handoff.get('observer_active') and handoff.get('submission_permitted'):
        expiry=handoff.get('observation_expires_at_utc')
        if not expiry or datetime.fromisoformat(expiry)>datetime.now(timezone.utc):return 'Human Action in Progress'
    from .preparation_review import PARTIAL
    if session['state']=='READY_FOR_REVIEW' and details.get('preparation_status')==PARTIAL:return PARTIAL
    if session['state']=='READY_FOR_REVIEW' or expired:return 'Ready for Human Action'
    if session['state'] in {'OPENING','INSPECTING','FILLING'}:return 'Preparing'
    return 'Needs Attention'


class HumanHandoff:
    def __init__(self,engine):
        self.engine=engine;self.reviews={};self.active=False
        self.deadline=0;self.expires_at_utc='';self.request_claimed=False
        self.active_context=None

    def begin(self,owner,application_id,session_id,*,progress=lambda _:None,reveal=True):
        """A deliberate queue action: check, arm once, THEN foreground. No Submit.

        Call only from the selected application's existing owning browser worker.
        Repeated actions inside a valid window return to the same form; they do
        not extend the deadline, create another authorization or consume a POST.
        """
        session,browser,details=self.engine._supervised_submission()._owner(owner)
        if session['application_id']!=application_id or session['id']!=session_id:
            raise ValueError('The selected application does not own this browser session.')
        if self.engine.db.has_email_confirmation_hold(application_id,owner):
            raise ValueError('Review the saved email confirmation status before using this form.')
        if not browser.page or browser.page.is_closed():
            raise ValueError('Session Expired — Reprepare Required. Saved documents and answers are preserved.')
        pending=browser.pending_submission or {}
        context=(owner,application_id,session_id)
        if self.active and self.active_context==context and pending.get('passive') and time.monotonic()<self.deadline:
            self.observe(owner)
            return self.released_application(owner,reveal=reveal)  # No new permit or request.
        attempt=self.engine.db.submission_attempt(application_id,owner)
        if attempt:
            raise ValueError('A confirmed, pending or UNKNOWN attempt already exists. Reconcile only; no new handoff.')
        if pending.get('consumed'):
            raise ValueError('A previous request was observed. Reconcile only; no new handoff.')
        review=self.review(owner)
        if not review['ready']:raise ValueError('Needs Attention: '+'; '.join(review['blockers']))
        self.arm(owner,review['review_id'],review['authorization_phrase'],review['applicant'],progress=progress)
        if not self.active:raise ValueError('Observation could not be armed. Preserve this form and review its status.')
        return self.released_application(owner,reveal=reveal)

    def released_application(self,owner,*,reveal):
        if reveal:return self.continue_application(owner)
        session,browser,details=self.engine._supervised_submission()._owner(owner)
        return {'session':session,'foreground':{'focused':False,'guidance':'Open the existing browser when ready.'},
                'manual_control':bool(browser.preparation_release_verified and browser.manual_control
                    and details.get('human_handoff',{}).get('passive_observation'))}

    def _snapshot(self,owner):
        workflow=self.engine._supervised_submission()
        session,browser,details=workflow._owner(owner)
        attempt=self.engine.db.submission_attempt(session['application_id'],owner)
        continuation=bool(attempt)
        if continuation:
            app=self.engine.db.application(session['application_id'],owner)
            return session,browser,app,None,'','',['A prior attempt exists. Reconcile it; never authorize an automated retry.'],True,{'kind':'NONE'}
        from .preparation_review import (PARTIAL,VERIFICATION_SECONDS,defer_optional_verification,
                                         manual_snapshot,verification_timed_out)
        previous=getattr(browser,'_verification_deadline',None)
        browser._verification_deadline=time.monotonic()+VERIFICATION_SECONDS
        try:
            if details.get('preparation_status')==PARTIAL:
                return manual_snapshot(self.engine,owner)
            try:
                session,browser,app,contract,body,proof,blockers=workflow._snapshot(owner,manual=True)
            except Exception as error:
                if not verification_timed_out(error) or not defer_optional_verification(self.engine,session,browser,details):raise
                browser._verification_deadline=time.monotonic()+VERIFICATION_SECONDS
                return manual_snapshot(self.engine,owner)
            challenge=browser.human_challenge()
        except Exception as error:
            if verification_timed_out(error):raise ValueError('Browser verification timed out before safe handoff. Preserve the form and use Continue Application to recheck.') from error
            raise
        finally:browser._verification_deadline=previous
        if not continuation and contract and contract.get('provider') in {'lever','greenhouse'} and challenge['kind'] in {'CAPTCHA','NONE'}:
            blockers=[b for b in blockers if b!='Access control or CAPTCHA detected. Manual attention required; no bypass.']
        if challenge['kind']=='AUTHENTICATION':blockers.append('Authentication needs manual review; submission is not armed.')
        if not contract or contract.get('provider') not in {'lever','greenhouse'}:
            blockers.append('Manual submission observation is enabled only for reviewed Lever/Greenhouse adapters.')
        return session,browser,app,contract,body,proof,list(dict.fromkeys(blockers)),continuation,challenge

    def review(self,owner):
        session,browser,app,contract,body,proof,blockers,continuation,challenge=self._snapshot(owner)
        identifier=uuid4().hex;phrase='HANDOFF '+app['id']+' TO '+app['company']
        result={'ready':not blockers,'blockers':blockers,'review_id':identifier,'application_id':app['id'],
            'company':app['company'],'title':app['title'],'applicant':self.engine.db.profile(owner).name,
            'destination':session['destination_url'],'document_run_id':app['latest_run_id'],
            'authorization_phrase':phrase,'continuation':continuation,'expires_in_seconds':120,
            'challenge_type':challenge['kind'],'manual_handoff':True,
            'manual_window_seconds':MANUAL_WINDOW_SECONDS}
        from .preparation_review import PARTIAL
        details=json.loads(session['details_json'])
        result.update(partial_review=details.get('preparation_status')==PARTIAL,
            remaining_actions=details.get('remaining_actions',[]),
            submission_ready=not blockers and details.get('preparation_status')!=PARTIAL,
            observation_limited=bool(contract and contract.get('observation_only')))
        self.reviews[identifier]={'owner':owner,'proof':proof,'expires':time.monotonic()+120,'result':result}
        return result

    def arm(self,owner,review_id,phrase,reviewer,*,progress=lambda _:None):
        review=self.reviews.pop(review_id,None)
        if not review or review['owner']!=owner or review['expires']<time.monotonic() or not reviewer.strip() or phrase!=review['result']['authorization_phrase']:
            raise ValueError('Fresh application-specific manual completion authorization is required.')
        session,browser,app,contract,body,proof,blockers,continuation,challenge=self._snapshot(owner)
        if blockers or not review['result']['ready'] or proof!=review['proof']:
            raise ValueError('Manual completion readiness changed; no request permitted. Review again.')
        original=self.engine.db.submission_attempt(app['id'],owner)
        workflow=self.engine._supervised_submission()
        if original:raise ValueError('An attempt already exists. Reconciliation only; no new handoff.')
        # Persist before releasing interception. A crash before the first
        # observed request must not make this form eligible for a fresh run.
        details=json.loads(session['details_json'])
        details['manual_control_intent']=True
        self.engine.db.update_employer_session(session['id'],owner,session['state'],session['step'],details)
        recorded=None
        def claim(pending):
            # Notification only; it never permits or forwards a request. One
            # durable attempt covers the native stages performed by the human.
            nonlocal recorded
            if recorded is None:
                recorded=self.engine.db.claim_submission_attempt(app['id'],owner,session['id'],app['latest_run_id'],
                    session['destination_url'],proof,reviewer)
            self.request_claimed=True
            pending['attempt_id']=recorded['id']
            pending['ack_recorder']=workflow._install_ack_recorder(browser,recorded,pending['phase'])
            progress(('Possible application write / result unverified' if pending.get('unclassified_write') else 'Submitting / Awaiting Confirmation')+' — '+app['company']+' — '+app['title'])
        try:
            browser.arm_manual_handoff(contract,body,claim,continuation=continuation,
                                       attempt_id=original['id'] if original else '')
        except Exception as error:
            from .preparation_review import verification_timed_out
            if verification_timed_out(error):raise ValueError('Browser control release timed out. The form is preserved; use Continue Application to recheck.') from error
            raise
        self.deadline=browser.pending_submission['expires']
        self.expires_at_utc=(datetime.now(timezone.utc)+timedelta(
            seconds=max(0,self.deadline-time.monotonic()))).isoformat()
        self.active=True
        self.active_context=(owner,app['id'],session['id'])
        self.engine.db.event(app['id'],app['latest_run_id'],'human_handoff',
            f'Passive manual observation authorized for at most {MANUAL_WINDOW_SECONDS//60} minutes. '
            'Preparation interception released. Human controls requests; no automatic submission or retry.')
        return self.observe(owner)

    def observe(self,owner):
        workflow=self.engine._supervised_submission();session,browser,details=workflow._owner(owner)
        if self.engine.db.has_email_confirmation_hold(session['application_id'],owner):
            self.active=False
            return session
        if not (browser.pending_submission or {}).get('passive'):return session
        return self._observe_passive(owner,session,browser,details)

    def _observe_passive(self,owner,session,browser,details):
        pending=browser.pending_submission;attention='';challenge={'kind':'NONE'}
        try:
            # No network routes remain to stall when this worker stops pumping.
            browser.page.wait_for_timeout(50)
            challenge=browser.human_challenge()
        except Exception as error:
            if 'Execution context was destroyed' in str(error):return session
            self.active=False;attention='Passive tracking unavailable. Chrome remains under your control; preserve evidence.'
        attempt=self.engine.db.submission_attempt(session['application_id'],owner)
        if attempt and attempt['state']=='CONFIRMED':self.active=False
        if attempt and attempt['state']!='CONFIRMED':
            if not pending.get('observation_error') and browser.submission_confirmation(attempt['id']):
                attempt=self.engine._supervised_submission().reconcile(owner);self.active=False
            elif (pending.get('rejection_status') or pending.get('rejection_code') or pending.get('dispatch_uncertain')
                  or pending.get('observation_error') or pending.get('unverified_contract_response')
                  or time.monotonic()-pending.get('request_started',time.monotonic())>30):
                attempt=self.engine.db.mark_submission_unknown(session['application_id'],owner)
                # Keep observing this human-controlled attempt through challenge
                # stages and late responses. Never issue another request.
        if time.monotonic()>pending['expires']:
            self.active=False
            attention='Manual completion authorization expired. Tracking inactive; Chrome remains under your control. Reconcile before another automated attempt.'
            if attempt and attempt['state']=='ATTEMPTING':attempt=self.engine.db.mark_submission_unknown(session['application_id'],owner)
        if pending.get('observation_error'):
            attention='Passive evidence capture incomplete. Preserve UNKNOWN; do not retry automatically.'
        if not attempt and browser.url!=pending.get('handoff_page_url',session['destination_url']):
            self.active=False;attention='Tab changed without a recorded application request. No success inferred.'
        if not self.active:browser.stop_manual_observation()
        details['human_handoff']={'mode':'Human Handoff','passive_observation':True,'challenge_type':challenge['kind'],
            'observation_limited':bool(pending['contract'].get('observation_only')),
            'verified_nonacceptance':False,'observer_active':self.active,'observation_expires_at_utc':self.expires_at_utc,
            'observation_window_seconds':MANUAL_WINDOW_SECONDS,'human_action_required':not attempt or challenge['kind']!='NONE',
            'submission_permitted':self.active,'no_automatic_clicks':True,'attention_reason':attention,
            'application_stages_observed':len(pending['stages']),'traffic_counts':dict(pending['traffic_counts'])}
        status=queue_state({**session,'details_json':json.dumps(details)},attempt)
        from .preparation_review import PARTIAL
        state='READY_FOR_REVIEW' if status in {'Ready for Human Action','Human Action in Progress',PARTIAL} else 'NEEDS_ATTENTION'
        if session['state']==state and session['step']==status and json.loads(session['details_json'])==details:return session
        return self.engine.db.update_employer_session(session['id'],owner,state,status,details)

    def continue_application(self,owner):
        session,browser,details=self.engine._supervised_submission()._owner(owner)
        released=bool(getattr(browser,'preparation_release_verified',False) and getattr(browser,'manual_control',False)
            and details.get('human_handoff',{}).get('passive_observation'))
        try:focus=browser.foreground()  # SAME page/context; never open(), goto() or reload().
        except Exception:
            details['human_handoff']={'mode':'Human Handoff','challenge_type':'NONE','observer_active':False,
                'attention_reason':'Existing browser unavailable; no replacement opened.'}
            self.active=False
            session=self.engine.db.update_employer_session(session['id'],owner,'NEEDS_ATTENTION',
                'Existing browser unavailable; preserve records and review recovery.',details)
            focus={'focused':False,'guidance':'Existing browser unavailable. No new tab, reload or upload was performed.'}
            released=False
        return {'session':self.engine.db.employer_session(session['id'],owner),'foreground':focus,'manual_control':released}


def queue(engine,owner):
    profile=engine.db.profile(owner)
    with engine.db.connect() as c:
        sessions=[dict(r) for r in c.execute('''SELECT s.*,j.company,j.title FROM employer_sessions s
          JOIN applications a ON a.id=s.application_id JOIN jobs j ON j.id=a.job_id
          WHERE s.applicant_id=? AND s.created_at=(SELECT MAX(t.created_at) FROM employer_sessions t WHERE t.application_id=s.application_id)
          ORDER BY s.created_at DESC''',(owner,))]
        applications=[dict(r) for r in c.execute('''SELECT a.*,j.company,j.title,j.url,
          (SELECT payload_json FROM job_observations o WHERE o.job_id=a.job_id ORDER BY observed_at DESC LIMIT 1) AS job_json
          FROM applications a JOIN jobs j ON j.id=a.job_id WHERE a.applicant_id=? ORDER BY a.created_at DESC''',(owner,))]
    by_application={s['application_id']:s for s in sessions};rows=[]
    from .browser_recovery import may_requeue_closed
    for app in applications:
        session=by_application.get(app['id']);details=json.loads(session['details_json']) if session else {}
        attempt=engine.db.submission_attempt(app['id'],owner)
        status=queue_state(session or {'state':'CLOSED','details_json':'{}'},attempt) if session or attempt else ('Preparing' if app['status'] in {'DRAFT','PREPARING'} else 'Needs Attention')
        recovery=details.get('startup_recovery',{})
        uncertain=recovery.get('submission_uncertain',False) or bool(recovery and attempt and attempt['state']!='CONFIRMED')
        pending_form=(not session or may_requeue_closed(session)) and not attempt and not uncertain and app['status']=='READY'
        from .employer import process_alive
        owner_pid=details.get('owner_pid')
        owner_alive=bool(isinstance(owner_pid,int) and owner_pid>0 and process_alive(owner_pid))
        controller=getattr(engine,'_employer',None)
        if details.get('retained_form'):
            controller=getattr(engine,'_retained_employers',{}).get(session['id'])
        available=bool(session and session['state']!='CLOSED' and owner_alive and controller
            and controller.session_id==session['id'] and controller.browser
            and getattr(controller.browser,'live_session_available',True)
            and not getattr(controller.browser,'prepared_page_changed',False))
        if session and not available and status not in {'UNKNOWN','Submitted — Confirmed'}:
            status='UNKNOWN' if attempt and attempt['state']=='UNKNOWN' else 'Session Expired'
        if pending_form:status='Pending Form Preparation'
        if uncertain:status='UNKNOWN'
        challenge=saved_challenge(details)
        job=json.loads(app['job_json'] or '{}')
        actions={'Ready for Human Action':'Continue Application','Human Action in Progress':'Return to existing form',
          'Awaiting Verification':'Continue — complete verification yourself','UNKNOWN':'Review evidence — never retry',
          'Submitted — Confirmed':'View confirmation','Session Expired':'Reprepare Required',
          'Preparing':'Preparation in progress','Needs Attention':'Review missing information'}
        from .preparation_review import PARTIAL
        actions[PARTIAL]='Continue Application — finish remaining fields'
        next_action=actions.get(status,'Review details')
        missing=[q['label']+(': '+q.get('reason','') if q.get('reason') else '')
            for q in details.get('remaining_actions',details.get('questions',[])) if q.get('required') or details.get('preparation_status')==PARTIAL]
        attention=details.get('human_handoff',{}).get('attention_reason','')
        if attention and not attention.startswith('Manual completion authorization expired.'):missing.append(attention)
        if not session and app['status']=='NEEDS_REVIEW':missing.append('Approved document review is required before employer preparation.')
        rows.append({'application_id':app['id'],'session_id':session['id'] if session else '', 'company':app['company'],
            'title':app['title'],'location':job.get('location','Not specified'),'salary':job.get('salary') or 'Not specified',
            'applicant':profile.name,'platform':details.get('adapter') or job.get('source','HTML').title(),'status':status,
            'next_action':next_action,'human_action':challenge if challenge!='NONE' else next_action,
            'result':'Employer confirmed' if status=='Submitted — Confirmed' else 'Not confirmed',
            'session_available':available,'url':session['destination_url'] if session else app['url'],
            'missing':missing+details.get('blockers',[]),'receipt':json.loads(attempt['receipt_json']) if attempt and attempt['state']=='CONFIRMED' else None,
            'export_pending':bool(attempt and attempt['export_pending']),
            'confirmed_at':attempt['updated_at'] if attempt and attempt['state']=='CONFIRMED' else '',
            'pending_form':pending_form,'can_reprepare':not attempt and not uncertain and not available and not (owner_alive and session['state']!='CLOSED') and app['status']=='READY',
            'session_document_run_id':session['document_run_id'] if session else '',
            'preparation_status':details.get('preparation_status',''),
            'required_fields_complete':details.get('required_fields_complete',False),
            'preparation_summary':details.get('preparation_summary',{}),
            'remaining_actions':details.get('remaining_actions',[]),'session_owner_alive':owner_alive,
            'retained_form':bool(details.get('retained_form')),
            'completed_fields':[item['label'] for item in details.get('fields',[]) if item.get('label')] if available else [],
            'completed_attachments':[{'kind':item['kind'],'received':bool(item.get('receipt',{}).get('remote_accepted'))}
                for item in details.get('attachments',[]) if item.get('kind') and item.get('verified_in_current_form',True)] if available else [],
            'cover_letter_requested':details.get('cover_letter_requested') if available else None,
            'historical_preparation_summary':details.get('preparation_summary',{}) if not available else {},
            'session_state':session['state'] if session else '', 'has_submission_attempt':bool(attempt),
            'handoff_released':bool(available and details.get('human_handoff',{}).get('passive_observation')
                and getattr(controller.browser,'manual_control',False)
                and getattr(controller.browser,'preparation_release_verified',False))})
    priority={'Ready for Human Action':0,'Human Action in Progress':1,'Awaiting Verification':2,'Needs Attention':3,'UNKNOWN':4,'Preparing':5,'Session Expired':6,'Submitted — Confirmed':7}
    from .preparation_review import PARTIAL
    priority[PARTIAL]=0
    return sorted(rows,key=lambda row:priority.get(row['status'],8))
