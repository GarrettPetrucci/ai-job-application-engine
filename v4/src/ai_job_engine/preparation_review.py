"""Best-effort review outcomes over existing sessions, never submission permits.

The session CHECK/schema stays unchanged. preparation_status is durable JSON,
and runtime ownership (not that JSON) determines whether its form is available.
"""
import hashlib
import json
import re
import time
from urllib.parse import urlsplit, urljoin,parse_qs

PARTIAL = 'PARTIALLY_PREPARED_FOR_REVIEW'
COMPLETE = 'FULLY_PREPARED_FOR_REVIEW'
VERIFICATION_SECONDS = 15


def form_progress(progress, step, message):
    from .workflow import WorkerProgress

    progress(WorkerProgress(message, step=step))


def verification_timed_out(error):
    from playwright.sync_api import TimeoutError as BrowserTimeout
    return isinstance(error,(TimeoutError,BrowserTimeout))


def verification_time_left(browser):
    deadline=getattr(browser,'_verification_deadline',None)
    if deadline is None:return None
    remaining=int((deadline-time.monotonic())*1000)
    if remaining<=0:raise TimeoutError('Browser verification deadline expired.')
    return remaining


def browser_read(browser,target,expression,arg=None):
    timeout=verification_time_left(browser)
    if timeout is None:return target.evaluate(expression) if arg is None else target.evaluate(expression,arg)
    # A Playwright wait has a driver deadline. Evaluate once per document and
    # wrap false/empty values so they are returned immediately, not polled.
    handle=target.wait_for_function('async arg => ({value: await ('+expression+')(arg)})',arg=arg,timeout=timeout)
    try:return handle.json_value()['value']
    finally:handle.dispose()


def remaining(field, reason, *, kind='engineering'):
    return {'key':field.get('key',''), 'label':field.get('label','Application control'),
        'required':bool(field.get('required')), 'field_type':field.get('type',''),
        'classification':'Needs Attention', 'attention_kind':kind, 'reason':reason}


def record(details, session_id, *, complete=False, observation_supported=True):
    """Summarize verified progress without claiming employer acceptance."""
    actions=list(details.get('questions',[]))
    derived_documents=bool(details.get('document_variants'))
    narrative=any(field.get('source_type')=='grounded_narrative' for field in details.get('fields',[]))
    if derived_documents or narrative:
        actions.append(remaining({'label':'Review prepared application materials'},
            'Review the selected PDF and any narrative responses in the actual form before submitting.',kind='applicant'))
    if not observation_supported:
        actions.append(remaining({'label':'Other custom or conditional questions'},
            'Review the employer form for additional controls that structural inspection could not identify.'))
        actions.append(remaining({'label':'Submission result tracking'},
            'Custom confirmation is not verified. Original responses can be observed; success requires reconciliation.'))
    unique={ (a.get('key',''),a['label']):a for a in actions }
    details['remaining_actions']=list(unique.values())
    profile_history=any(field.get('source') in {'approved profile education','approved profile employment'} for field in details.get('fields',[]))
    partial=not complete or not observation_supported or derived_documents or narrative or profile_history
    details['preparation_status']=PARTIAL if partial else COMPLETE
    details['submission_ready']=False  # A fresh submission review is always separate.
    details['required_fields_complete']=bool(complete)
    details['preparation_summary']={'original_session_id':session_id,
        'verified_fields':len(details.get('fields',[])),
        'verified_attachments':sum(a.get('verified_in_current_form',True) for a in details.get('attachments',[])),
        'remote_accepted_attachments':sum(bool(a.get('verified_in_current_form',True) and a.get('receipt',{}).get('remote_accepted'))
                                          for a in details.get('attachments',[])),
        'cover_letter_requested':details.get('cover_letter_requested'),
        'remaining_required':sum(a.get('required',False) for a in unique.values()),
        'observation_supported':observation_supported}
    if partial:
        details.pop('automation_status',None)
    return details


def has_progress(details):
    return bool(details.get('fields') or any(item.get('verified_in_current_form',True)
                                            for item in details.get('attachments',[])))


def blocked_draft_only(browser, details):
    """All stopped writes were verified draft saves that never left Chrome."""
    blocked = getattr(browser,'blocking_requests',0)
    return bool(blocked and blocked == getattr(browser,'blocked_draft_requests',0)
        and not getattr(browser,'pending_upload',None) and not getattr(browser,'pending_submission',None)
        and all(attempt.get('receipt_verified') for attempt in details.get('upload_attempts',{}).values()))


def stopped_field_questions(browser, fields, details):
    """Leave failed and unattempted controls in the applicant's checklist."""
    blocked_paths = browser.blocked_draft_paths
    failed = {field['key'] for field in fields if field.get('native_name') in blocked_paths}
    details['fields'] = [item for item in details['fields'] if item['key'] not in failed]
    completed = {item['key'] for item in details['fields']}
    completed.update(item['key'] for item in details['attachments'] if item.get('verified_in_current_form',True))
    questions = {q.get('key'):q for q in details['questions']}
    for field in fields:
        key = field['key']
        if key not in completed and (key not in questions or key in failed):
            reason = ('The automatic draft save was blocked. Review and enter this answer yourself.' if key in failed
                      else 'Automation stopped. Finish this control in the existing form.')
            questions[key] = remaining(field,reason,kind='applicant')
    details['questions'] = list(questions.values())


def defer_optional_verification(engine,session,browser,details):
    """Keep verified work and require the normal essential handoff proof."""
    from .employer import origin,display_url
    if (not has_progress(details) or details.get('read_only') or details.get('blockers')
        or not getattr(browser,'live_session_available',False) or getattr(browser,'blocking_requests',0)
        or origin(browser.url)!=origin(session['destination_url'])
        or display_url(browser.url)!=details.get('current_url')):
        return None
    owner=session['applicant_id'];app_id=session['application_id']
    from .application_queue import duplicate_reason
    if duplicate_reason(engine,owner,engine.db.application(app_id,owner)['job_id']):return None
    reason='Final verification reached its time limit. Review the saved fields and attachments in the original form.'
    details['questions']=[*details.get('questions',[]),remaining({'key':'optional-verification','label':'Final form verification'},reason)]
    record(details,session['id'],complete=False)
    return engine.db.update_employer_session(session['id'],owner,'READY_FOR_REVIEW',reason,details)


def manual_snapshot(engine, owner):
    """Essential review safety only. Missing fields are a checklist, not a gate.

    Never used by automated submission. Known ATS confirmations keep their
    existing verifiers; unknown custom acknowledgments can only become UNKNOWN.
    """
    from .models import Profile
    from .employer import origin,display_url
    from .submission import fingerprint
    workflow=engine._supervised_submission()
    session,browser,details=workflow._owner(owner)
    db=engine.db;app=db.application(session['application_id'],owner)
    if details.get('preparation_status')!=PARTIAL or details.get('read_only'):
        raise ValueError('A non-read-only partial review is required.')
    if not browser.page or browser.page.is_closed():raise ValueError('Original browser unavailable; recovery required.')
    if display_url(browser.url)!=details.get('current_url',display_url(session['destination_url'])):
        raise ValueError('The selected employer page changed; revalidate before review.')
    if origin(browser.url)!=origin(session['destination_url']):raise ValueError('Employer origin changed.')
    if db.submission_attempt(app['id'],owner):raise ValueError('Prior attempt: reconciliation only, never retry.')
    with db.connect() as conn:
        if conn.execute('SELECT 1 FROM confirmed_submissions WHERE application_id=?',(app['id'],)).fetchone():
            raise ValueError('Already submitted; no new handoff.')
        raw=conn.execute('SELECT id,payload_json FROM job_observations WHERE job_id=? ORDER BY observed_at DESC,rowid DESC LIMIT 1',(app['job_id'],)).fetchone()
    if not raw:raise ValueError('Verified job observation is unavailable.')
    job=json.loads(raw['payload_json']);profile=db.profile(owner);run=db.run(app['latest_run_id'],owner)
    current_query=parse_qs(urlsplit(browser.url).query);saved_query=parse_qs(urlsplit(session['destination_url']).query)
    for key in ('gh_jid','job','job_id','requisition','requisition_id','requisitionId'):
        if key in saved_query and current_query.get(key)!=saved_query[key]:raise ValueError('Job identity query changed.')
        if key=='gh_jid' and key in current_query and current_query[key]!=[str(job['source_id'])]:raise ValueError('Wrong job requisition.')
    metadata=lambda p:p.model_dump(exclude={'writing_voice','search_preferences'})
    if (app['status']!='READY' or app['latest_run_id']!=session['document_run_id'] or not run['reviewed_by']
        or json.loads(run['validation_json'])['outcome']=='HARD_FAIL'
        or db.active_evidence(owner)['id']!=run['revision_id']
        or metadata(profile)!=metadata(Profile.model_validate_json(run['profile_json']))):
        raise ValueError('Pinned applicant, evidence or validated document package changed.')
    eligibility=details.get('eligibility',{})
    config=json.loads(run['configuration_json'])
    approved_scope=(eligibility.get('manual_career_scope_observation')==raw['id']==config.get('source_observation_id'))
    from .models import DiscoveredJob
    from .qualification import document_preparation_hold
    from .manual_opportunity import official_review_destination
    observed=DiscoveredJob.model_validate(job)
    v3_scope=False
    if config.get('preparation_context',{}).get('documents_first') and official_review_destination(observed):
        from .application_queue import same_preparation_posting
        with db.connect() as conn:
            bound=conn.execute('SELECT payload_json FROM job_observations WHERE id=? AND job_id=?',
                               (config.get('source_observation_id'),app['job_id'])).fetchone()
        v3_scope=bool(bound and same_preparation_posting(DiscoveredJob.model_validate_json(bound[0]),observed)
                      and not document_preparation_hold(observed,None,profile.search_preferences))
    if not v3_scope and (eligibility.get('geography')!='Eligible' or not (approved_scope or (
        eligibility.get('career')==eligibility.get('status')=='Eligible'
        and eligibility.get('outcome')!='Rejected' and not eligibility.get('issues')))):
        raise ValueError('Eligibility needs review; partial preparation cannot override it.')
    reconciled_draft = details.get('draft_save_stopped') and blocked_draft_only(browser,details)
    if details.get('blockers') or (getattr(browser,'blocking_requests',0) and not reconciled_draft):
        raise ValueError('Access, destination or remote-write safety issue remains unresolved.')
    if reconciled_draft and browser.human_challenge()['kind']!='NONE':
        raise ValueError('Employer verification changed after preparation. Review the existing browser.')
    paths=engine.document_paths(app['id'],owner,readable=False)
    contract,body=passive_contract(browser,app,profile,job)
    if reconciled_draft:
        if not blocked_draft_only(browser,details):
            raise ValueError('New browser activity needs review before control can be handed over.')
        for item in details.get('attachments',[]):
            if not item.get('verified_in_current_form',True):
                continue
            from .form_completion import attachment_path
            field={'key':item['key'],'label':item['label'],'type':'file','accept':''}
            path=attachment_path(engine,session,details,field,item['kind'],paths)
            if browser.adaptive and not item.get('receipt',{}).get('provider'):
                from .adaptive_form import attachment
                attachment(browser,{**field,'document_sha256':item['sha256']},path,verify=True)
            else:
                browser.verify_attachment(field,path)
    proof=fingerprint({'session':session['id'],'run':app['latest_run_id'],'contract':contract,
        'profile':metadata(profile),'documents':[(k,hashlib.sha256(p.read_bytes()).hexdigest()) for k,p in sorted(paths.items())]})
    return session,browser,app,contract,body,proof,[],False,browser.human_challenge()


def passive_contract(browser,app,profile,job,*,hosted_only=False):
    """Read public identity/destination only; never serialize answers or codes."""
    from .employer import origin
    from .lever_submission import posting,READ_FORM as LEVER,identity_matches
    from .greenhouse_submission import supported_posting,READ_FORM as GREENHOUSE
    target=posting(browser.url,local=browser.local)
    identity={'first_name':profile.name.split()[0],'last_name':profile.name.split()[-1],'email':profile.email}
    if target:
        expected=posting(app['url'].rstrip('/').removesuffix('/apply')+'/apply')
        data=browser_read(browser,browser.page,LEVER)
        if (not expected or any(target[k]!=expected[k] for k in ('board','requisition')) or not data
            or not identity_matches(data,app['company'],app['title']) or data['action']!=target['post_url']
            or data['method'].lower()!='post' or data['submitCount']!=1):raise ValueError('Lever identity/destination changed.')
        values=dict(data['values'])
        if any(values.get(k) and values[k]!=v for k,v in {'name':profile.name,'email':profile.email}.items()):
            raise ValueError('Applicant identity differs from the pinned profile.')
        return dict(provider='lever',company=app['company'],title=app['title'],**target),json.dumps({'fields':{'name':[profile.name],'email':[profile.email]}})
    target=supported_posting(browser.url,app['company'],app['title'],local=browser.local)
    if target:
        public=browser_read(browser,browser.page,GREENHOUSE,browser.local);data=public['data'];posted=data['jobPost']
        if (public.get('formCount')!=1 or public.get('submitCount')!=1
            or str(data.get('jobPostId'))!=target['requisition'] or data.get('urlToken')!=target['board']
            or ' '.join(posted['company_name'].casefold().split())!=' '.join(app['company'].casefold().split())
            or ' '.join(posted['title'].casefold().split())!=' '.join(app['title'].casefold().split())
            or data['submitPath']!=target['post'] or urljoin(browser.url,data['confirmationPath'])!=target['confirmation']):
            raise ValueError('Greenhouse job identity or submission destination changed.')
        # Check identity already present without requiring unanswered fields.
        for name,value in identity.items():
            nodes=browser.page.locator('input[name="'+name+'"],input[id="'+name+'"]')
            if nodes.count()==1 and nodes.input_value() and nodes.input_value()!=value:
                raise ValueError('Applicant identity differs from the pinned profile.')
        return {'provider':'greenhouse','post_url':target['post'],'confirmation_url':target['confirmation'],
            'board':target['board'],'requisition':target['requisition'],'company':app['company'],'title':app['title']},json.dumps({'job_application':identity})
    if hosted_only:
        raise ValueError('No supported hosted submission contract for this form.')
    from .adaptive_form import observe
    observe(browser,job,human_review=True)  # Inspection only; never act on the challenge.
    state=browser._adaptive_state;action=urlsplit(state['action'])
    if action.query or action.fragment or action.username or action.password:
        raise ValueError('Custom form action contains unsupported private or ambiguous routing.')
    frame_origin=origin(browser._adaptive_frame.url)
    scripted=state['method']=='scripted'
    if not scripted and origin(state['action'])!=frame_origin:raise ValueError('Custom destination changed.')
    for f in state['fields']:
        if f.get('native_name') in identity or re.fullmatch(r'(?:legal )?(?:first name|last name|full name|name|email(?: address)?|email confirmation|confirm email)',f['label'].strip(),re.I):
            from .employer import classify_field
            approved=classify_field(f,profile,(),app['id'],job=job)
            node=browser._adaptive_frame.locator('[data-aije-field="'+f['key']+'"]')
            if node.input_value() and (approved.get('classification')!='Verified' or node.input_value()!=approved.get('value')):
                raise ValueError('Applicant identity differs from the pinned profile.')
    browser._manual_application_frame=browser._adaptive_frame
    return {'provider':'custom','post_url':state['action'],'confirmation_url':'','requisition':str(job['source_id']),
        'company':app['company'],'title':app['title'],'observation_only':True,
        **({'frame_origin':frame_origin} if scripted else {})},'{}'
