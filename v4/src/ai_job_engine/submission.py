"""Single-attempt supervised submission. Live provider contracts are fail-closed.

The controlled loopback and narrowly reviewed job-bound Greenhouse contracts use
the same expiring authorization, durable attempt ledger and confirmed export.
"""
import hashlib
import json
import os
import re
import time
from uuid import uuid4
from urllib.parse import urlsplit

from .database import now
from .documents import export_excel
from .employer import classify_field, display_url
from .models import Profile


def fingerprint(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()


class SupervisedSubmission:
    def __init__(self,engine):self.engine=engine;self.reviews={}

    def _owner(self,owner):
        selection=getattr(self.engine,'_retained_browser_selection',None)
        controller=getattr(selection,'controller',None)
        if controller:
            session=self.engine.db.employer_session(controller.session_id,owner)
            if session['state']=='CLOSED' or not json.loads(session['details_json']).get('retained_form'):
                raise ValueError('The selected retained form is no longer available.')
        else:
            session=self.engine.employer_status(owner)
            controller=getattr(self.engine,'_employer',None)
        if not session or not controller or controller.session_id!=session['id'] or not controller.browser:
            raise ValueError('Use the existing owning browser GUI; no session adoption or reopening is supported.')
        details=json.loads(session['details_json'])
        if details['owner_pid']!=os.getpid() or details['owner_instance']!=controller.instance_id:
            raise ValueError('Submission must run inside the owning GUI worker.')
        return session,controller.browser,details

    def _snapshot(self,owner,*,verification=False,manual=False):
        session,browser,details=self._owner(owner)
        db=self.engine.db;app=db.application(session['application_id'],owner)
        if getattr(browser,'manual_control',False) and not manual:
            # No DOM inspection, preparation or automated submission after the
            # context belongs to the human (including on a confirmation page).
            return session,browser,app,None,'','',['Human controls this browser; automated submission is disabled.']
        paths=self.engine.document_paths(app['id'],owner,readable=False)
        run=db.run(app['latest_run_id'],owner)
        snapshot=browser.inspect();blockers=list(snapshot['blockers'])
        from .preparation_review import PARTIAL
        if details.get('preparation_status')==PARTIAL and not manual:
            blockers.append('Partial preparation is for human review only; it cannot authorize automatic submission.')
        if details.get('eligibility',{}).get('manual_career_scope_observation') and not manual:
            blockers.append('The applicant selected this career scope for Human Handoff only.')
        pending=getattr(browser,'pending_submission',None) or {}
        if pending.get('manual_handoff') and not pending.get('consumed') and not manual:
            blockers.append('Manual completion is reserved for this browser; do not automate another submission.')
        if verification:
            security=browser.email_verification_state()
            if security['present'] and not security['other_login']:
                blockers=[b for b in blockers if b!='Account, sign-in or verification required. No account or credentials will be entered.']
        if details.get('read_only'):blockers.append('Read-only preparation cannot authorize final submission.')
        if app['status']!='READY' or app['latest_run_id']!=session['document_run_id'] or not run['reviewed_by']:
            blockers.append('The current document package needs personal review approval.')
        if browser.url!=session['destination_url']:blockers.append('The current destination changed.')
        if getattr(browser,'blocking_requests',0):blockers.append('Unexpected state-changing requests were blocked; review before submission.')
        if db.submission_attempt(app['id'],owner) and not verification:blockers.append('An attempt already exists; reconciliation only, never resubmit.')
        with db.connect() as conn:
            if conn.execute('SELECT 1 FROM confirmed_submissions WHERE application_id=?',(app['id'],)).fetchone():blockers.append('Already recorded as submitted.')
        profile=db.profile(owner);answers=db.answers(owner);job=db.application_job(app['id'],owner)
        metadata=lambda item:item.model_dump(exclude={'writing_voice','search_preferences'})
        if metadata(profile)!=metadata(Profile.model_validate_json(run['profile_json'])):
            blockers.append('Applicant metadata changed after the reviewed documents were prepared.')
        if db.active_evidence(owner)['id']!=run['revision_id']:
            blockers.append('Career Bank changed after the reviewed documents were prepared.')
        if json.loads(run['validation_json'])['outcome']=='HARD_FAIL':blockers.append('The document package failed factual validation.')
        state=[]
        for field in snapshot['fields']:
            # Codes are human security input, never applicant answers, reusable
            # values, review fingerprints or logged form state.
            if field['type']=='file':
                if field['required'] and classify_field(field,profile,answers,app['id']).get('document') not in {'resume','cover_letter'}:
                    blockers.append('Required attachment needs review: '+field['label'])
                continue
            if field.get('security_code'):continue
            answer=classify_field(field,profile,answers,app['id'],ai_restricted=snapshot.get('ai_policy_restricted',False),job=job)
            unchecked_approved_option=field['type']=='checkbox' and answer.get('value') is False and answer.get('source')=='approved application-scoped referral source'
            if field['required'] and ((not field['present'] and not unchecked_approved_option) or 'value' not in answer):blockers.append('Required question needs review: '+field['label'])
            if 'value' in answer and (field['present'] or field['required'] or unchecked_approved_option):
                try:browser.verify_field({**field,**{k:answer[k] for k in ('location_county',) if k in answer}},answer['value'])
                except ValueError:blockers.append('Current approved value cannot be verified: '+field['label'])
            elif field['present']:blockers.append('A populated unapproved response needs review: '+field['label'])
            state.append((field['key'],field['present'],answer.get('value') if field['present'] else None))
        for kind in ('resume','cover_letter'):
            receipt=next((a.get('receipt',{}) for a in details['attachments'] if a['kind']==kind),{})
            required=any(f['type']=='file' and f['required'] and classify_field(f,profile,answers,app['id']).get('document')==kind for f in snapshot['fields'])
            if not receipt and not required:continue
            from .lever_submission import posting as lever_posting
            native_file=bool(lever_posting(browser.url,local=browser.local) and receipt.get('provider')=='Lever native multipart' and receipt.get('selected_and_verified'))
            if kind not in paths or not (receipt.get('remote_accepted') or native_file) or receipt.get('sha256')!=hashlib.sha256(paths[kind].read_bytes()).hexdigest():
                blockers.append('Accepted approved attachment needs verification: '+kind)
            else:
                if native_file:
                    item=next(a for a in details['attachments'] if a['kind']==kind)
                    try:browser.verify_attachment({'key':item['key']},paths[kind])
                    except ValueError:blockers.append('Pinned native attachment changed: '+kind)
                else:
                    from playwright.sync_api import TimeoutError as BrowserTimeout
                    try:browser.page.get_by_text(paths[kind].name,exact=True).wait_for(state='visible',timeout=2000)
                    except BrowserTimeout:blockers.append('Accepted approved attachment is no longer visible: '+kind)
        form=browser.page.locator('form[data-aije-controlled-submission="v1"]')
        parsed=urlsplit(browser.url)
        fixture=(browser.local and parsed.scheme=='http' and parsed.hostname in {'127.0.0.1','localhost'} and form.count()==1)
        contract=None;body=''
        if fixture:
            base=parsed.scheme+'://'+parsed.netloc
            contract={'post_url':base+'/submit','confirmation_url':base+'/confirmation',
                      'form_selector':'form[data-aije-controlled-submission="v1"]','button_selector':'button[type=submit]',
                      'requisition':form.get_attribute('data-requisition')}
            if form.get_attribute('action')!='/submit' or form.get_attribute('method').lower()!='post':blockers.append('Controlled submission form contract changed.')
            if form.locator(contract['button_selector']).count()!=1:blockers.append('No unique reviewed submit control.')
            if not form.evaluate('f=>f.checkValidity()'):blockers.append('Native form validation reports an error.')
            body=form.evaluate('f=>new URLSearchParams(new FormData(f)).toString()')
        else:
            from .greenhouse_submission import contract_for
            try:
                from .lever_submission import contract_for as lever_contract
                greenhouse=lever_contract(browser,app,profile,answers,fields=snapshot['fields']) or contract_for(browser,app,profile,answers,fields=snapshot['fields'],job=job)
                if greenhouse:contract,body=greenhouse
                else:blockers.append('No reviewed live request/confirmation contract is enabled. Live submission remains unavailable.')
            except (ValueError,KeyError,TypeError) as error:blockers.append('Greenhouse contract needs review: '+str(error))
            except Exception:blockers.append('Greenhouse form metadata unavailable; inspect the owning GUI without submitting.')
        package=[(k,hashlib.sha256(p.read_bytes()).hexdigest()) for k,p in sorted(paths.items())]
        proof=fingerprint({'session':session['id'],'run':app['latest_run_id'],'url':browser.url,
            'fields':None if contract and contract.get('validation_mode')=='material-v1' else state,
            'documents':package,'contract':contract,'body_sha256':hashlib.sha256(body.encode()).hexdigest()})
        return session,browser,app,contract,body,proof,list(dict.fromkeys(blockers))

    def _remember_verification(self,owner,browser,attempt):
        evidence=browser.email_verification_evidence(attempt['id']) if hasattr(browser,'email_verification_evidence') else None
        if evidence:self.engine.db.record_submission_verification(attempt['application_id'],owner,evidence)
        return evidence

    def _install_ack_recorder(self,browser,attempt,phase):
        """Durably preserve sanitized original response evidence before navigation.

        No email content, codes, request body, upload URLs or security tokens.
        A persistence failure leaves the consumed attempt uncertain, never retryable.
        """
        directory=self.engine.workspace.path('submission-receipts','acknowledgments');directory.mkdir(parents=True,exist_ok=True)
        path=directory/(attempt['id']+'.'+phase+'.json')
        if path.exists():raise ValueError('Acknowledgment already exists; reconcile without another POST.')
        def record(value):
            if value['attempt_id']!=attempt['id'] or value['phase']!=phase:
                raise ValueError('Acknowledgment correlation changed; reconcile only.')
            with path.open('x',encoding='utf8') as stream:
                stream.write(json.dumps(value,indent=2));stream.flush();os.fsync(stream.fileno())
        browser._submission_ack_recorder=record
        return record

    def _verification_snapshot(self,owner):
        session,browser,details=self._owner(owner)
        app=self.engine.db.application(session['application_id'],owner)
        attempt=self.engine.db.submission_attempt(app['id'],owner)
        if browser.url!=session['destination_url'] or (attempt and attempt['state']=='CONFIRMED'):
            return session,browser,app,None,'','',['The original form is no longer current or the application is confirmed; reconcile only.'],attempt,False
        session,browser,app,contract,body,proof,blockers=self._snapshot(owner,verification=True)
        attempt=self.engine.db.submission_attempt(app['id'],owner)
        state=browser.email_verification_state()
        evidence=self._remember_verification(owner,browser,attempt) if attempt else None
        saved=self.engine.db.submission_verification(app['id'],owner)
        if (not attempt or attempt['state']!='UNKNOWN' or attempt['session_id']!=session['id']
            or attempt['document_run_id']!=app['latest_run_id']):blockers.append('The original unconfirmed attempt must remain in its owning session.')
        if not evidence or not saved or json.loads(saved['evidence_json'])!=evidence:
            blockers.append('Previous acceptance cannot be ruled out by a correlated employer response. Obtain employer-side confirmation; no POST permitted.')
        if saved and saved['state']!='REQUIRED':blockers.append('Verification continuation already consumed or unavailable; never retry.')
        pending=getattr(browser,'pending_submission',None)
        if not contract or contract.get('provider')!='greenhouse' or not pending or pending.get('body')!=body:
            blockers.append('Original approved application payload and accepted attachments must match exactly.')
        if evidence and (evidence['body_sha256']!=hashlib.sha256(body.encode()).hexdigest() or not contract or evidence['post_url']!=contract['post_url']):
            blockers.append('Employer verification evidence does not match this request contract.')
        if not state['present'] or state['other_login'] or state['error']:blockers.append('A supported human email-verification form without errors is required.')
        safe=not blockers
        if not state['complete']:blockers.append('Enter the eight-character code privately in the employer page only after safe continuation is verified, then review again.')
        return session,browser,app,contract,body,proof,list(dict.fromkeys(blockers)),attempt,safe

    def review_verification(self,owner):
        session,browser,app,contract,body,proof,blockers,attempt,safe=self._verification_snapshot(owner)
        identifier=uuid4().hex
        phrase='VERIFY AND SUBMIT '+app['id']+' TO '+app['company']+' ATTEMPT '+(attempt['id'] if attempt else 'NONE')
        result={'review_id':identifier,'application_id':app['id'],'company':app['company'],'title':app['title'],
            'applicant':self.engine.db.profile(owner).name,'destination':session['destination_url'],
            'document_run_id':app['latest_run_id'],'attempt_id':attempt['id'] if attempt else None,
            'ready':not blockers,'safe_to_enter_code':safe,'blockers':blockers,'authorization_phrase':phrase,'expires_in_seconds':120}
        self.reviews[identifier]={'owner':owner,'fingerprint':proof,'expires':time.monotonic()+120,'result':result,'verification':True}
        return result

    def continue_verification(self,owner,review_id,authorization,reviewer):
        review=self.reviews.pop(review_id,None)
        if (not review or not review.get('verification') or review['owner']!=owner or review['expires']<time.monotonic()
            or authorization!=review['result']['authorization_phrase'] or not reviewer.strip()):
            raise ValueError('Fresh explicit authorization for this application verification POST is required.')
        session,browser,app,contract,body,proof,blockers,attempt,safe=self._verification_snapshot(owner)
        if not review['result']['ready'] or blockers or proof!=review['fingerprint'] or review['expires']<time.monotonic():
            raise ValueError('Verification readiness changed; no POST permitted. Review again.')
        self.engine.db.claim_verification_continuation(app['id'],owner,attempt['id'],reviewer)
        self._install_ack_recorder(browser,attempt,'email_verification')
        browser._verification_authorization={'attempt_id':attempt['id'],'body_sha256':hashlib.sha256(body.encode()).hexdigest(),'expires':review['expires']}
        try:browser.continue_email_verification(contract,body,attempt['id'])
        except Exception:pass  # Claim remains consumed even if dispatch is uncertain.
        return self.reconcile(owner)

    def review(self,owner):
        session,browser,app,contract,body,proof,blockers=self._snapshot(owner)
        details=json.loads(session['details_json'])
        if blockers and not self.engine.db.submission_attempt(app['id'],owner):
            details['readiness_attention']=blockers
            self.engine.db.update_employer_session(session['id'],owner,'NEEDS_ATTENTION',
                'Submission needs attention: '+'; '.join(blockers),details)
        elif not blockers and details.pop('readiness_attention',None):
            self.engine.db.update_employer_session(session['id'],owner,'READY_FOR_REVIEW',
                'Compatibility and form verified; final submission requires fresh authorization.',details)
        identifier=uuid4().hex
        phrase='SUBMIT '+app['id']+' TO '+app['company']
        result={'review_id':identifier,'application_id':app['id'],'company':app['company'],'title':app['title'],
                'applicant':self.engine.db.profile(owner).name,'destination':session['destination_url'],
                'document_run_id':app['latest_run_id'],'ready':not blockers,'blockers':blockers,
                'authorization_phrase':phrase,'expires_in_seconds':120,
                'compatibility':getattr(browser,'greenhouse_compatibility',None)}
        self.reviews[identifier]={'owner':owner,'fingerprint':proof,'expires':time.monotonic()+120,'result':result}
        return result

    def submit(self,owner,review_id,authorization,reviewer):
        # No generic approval, saved document review, or earlier conversation
        # can stand in for this expiring application-specific authorization.
        review=self.reviews.pop(review_id,None)
        if not review or review.get('verification') or review['owner']!=owner or review['expires']<time.monotonic() or authorization!=review['result']['authorization_phrase'] or not reviewer.strip():
            raise ValueError('Fresh explicit authorization for this specific application is required.')
        session,browser,app,contract,body,proof,blockers=self._snapshot(owner)
        if not review['result']['ready'] or blockers or proof!=review['fingerprint'] or review['expires']<time.monotonic():
            raise ValueError('Form, answers, documents or readiness changed. Review again; no submission attempted.')
        attempt=self.engine.db.claim_submission_attempt(app['id'],owner,session['id'],app['latest_run_id'],
            session['destination_url'],proof,reviewer)
        if contract.get('provider') in {'greenhouse','lever'}:contract['permit_seconds']=max(0,min(120,review['expires']-time.monotonic()))
        browser._submission_authorization={'attempt_id':attempt['id'],'body_sha256':hashlib.sha256(body.encode()).hexdigest(),'expires':review['expires']}
        try:
            if contract.get('provider') in {'greenhouse','lever'}:self._install_ack_recorder(browser,attempt,'original')
            browser.submit_once(contract,body,attempt['id'])
        except Exception:
            # Includes timeouts, rejected responses and dispatch uncertainty.
            # No automatic retries, browser refreshes, or second clicks.
            self.engine.db.mark_submission_unknown(app['id'],owner)
        result=self.reconcile(owner)
        if result['state']=='UNKNOWN':
            # Only this freshly claimed attempt is marked for attention here.
            # Read-only reconciliation of historical UNKNOWN attempts is unchanged.
            details=json.loads(session['details_json'])
            self.engine.db.update_employer_session(session['id'],owner,'NEEDS_ATTENTION',
                'Submission outcome UNKNOWN; preserve evidence and do not retry.',details)
        return result

    def reconcile(self,owner):
        session,browser,details=self._owner(owner)
        attempt=self.engine.db.submission_attempt(session['application_id'],owner)
        if not attempt:raise ValueError('No submission attempt to reconcile.')
        if attempt['state']!='CONFIRMED':
            receipt=browser.submission_confirmation(attempt['id'])
            if not receipt:
                self._remember_verification(owner,browser,attempt)
                verification=self.engine.db.submission_verification(attempt['application_id'],owner)
                if verification and verification['state']=='ATTEMPTING':
                    pending=getattr(browser,'pending_submission',None) or {}
                    code=pending.get('rejection_code') if pending.get('phase')=='email_verification' else None
                    rejected=pending.get('phase')=='email_verification' and (pending.get('rejection_status') or code)
                    outcome='EXPIRED' if code=='expired-security-code' else 'REJECTED' if rejected else 'UNKNOWN'
                    self.engine.db.finish_verification_continuation(attempt['application_id'],owner,outcome)
                return self.engine.db.mark_submission_unknown(attempt['application_id'],owner)
            receipt.update(application_id=attempt['application_id'],applicant_id=owner,session_id=attempt['session_id'],
                document_run_id=attempt['document_run_id'],destination=attempt['destination'],form_fingerprint=attempt['fingerprint'],
                authorized_by=attempt['authorized_by'],authorized_at=attempt['authorized_at'])
            verification=self.engine.db.submission_verification(attempt['application_id'],owner)
            if verification and verification['authorized_at']:
                receipt.update(verification_authorized_by=verification['authorized_by'],verification_authorized_at=verification['authorized_at'])
            # Preserve independent durable proof before any tracker transaction.
            directory=self.engine.workspace.path('submission-receipts');directory.mkdir(exist_ok=True)
            path=directory/(attempt['id']+'.json');temporary=path.with_suffix('.tmp')
            if path.exists():
                previous=json.loads(path.read_text(encoding='utf8'))
                without_time=lambda value:{k:v for k,v in value.items() if k!='confirmed_at'}
                if without_time(previous)!=without_time(receipt):raise ValueError('Preserved receipt conflicts with current confirmation; manual reconciliation required.')
                receipt=previous
            else:
                temporary.write_text(json.dumps(receipt,indent=2),encoding='utf8');temporary.replace(path)
            self.engine.db.confirm_supervised_submission(attempt['application_id'],owner,receipt)
        try:
            export_excel(self.engine.workspace,self.engine.db,owner)
            self.engine.db.submission_exported(attempt['application_id'],owner)
        except Exception:
            pass  # Confirmed SQLite receipt remains authoritative; export later.
        if session['step']=='Submission outcome UNKNOWN; preserve evidence and do not retry.':
            self.engine.db.update_employer_session(session['id'],owner,'READY_FOR_REVIEW',
                'Employer acknowledgment and confirmation verified; receipt recorded.',details)
        return self.engine.db.submission_attempt(attempt['application_id'],owner)
