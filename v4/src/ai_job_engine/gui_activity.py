"""Small GUI-only progress mailbox and read model; no browser operations."""
from collections import deque
from queue import Empty
from threading import Lock
import json,time
from .models import DISCOVERY_BATCH_LIMIT,DiscoveredJob,Qualification
from .qualification_policy import employment_allowed,match_category
from .gui_presentation import match_summary


class ProgressMailbox:
    """Keep the newest progress, never lose a completion or control result."""
    def __init__(self):self._progress=deque(maxlen=10);self._results=deque();self._lock=Lock()
    def put(self,item):
        with self._lock:
            (self._progress if item[0]=='progress' else self._results).append(item)
    def get_nowait(self):
        with self._lock:
            if self._progress:return self._progress.popleft()
            if self._results:return self._results.popleft()
        raise Empty
    def qsize(self):
        with self._lock:return len(self._progress)+len(self._results)


class ActivityState:
    def __init__(self,clock=time.monotonic):
        self.clock=clock;self.stage='Idle';self.employer=self.title=self.source=''
        self.counts={k:0 for k in ('discovered','screened','potential','skipped_deferred','preparing','ready')}
        self.completed=self.total=None;self.started=self.progress_at=clock();self.last='';self.recent=deque(maxlen=8)
        self.batch_limit=DISCOVERY_BATCH_LIMIT;self.queue_length=0;self.active_workers=0;self.lanes={};self.skip_reasons={};self.discovery_complete=False
    def update(self,value):
        now=self.clock();message=str(value)
        data=value if isinstance(value,dict) else {k:(None if callable(getattr(value,k,None)) else getattr(value,k,None)) for k in ('stage','employer','title','source','counts','completed','total','batch_limit','queue_length','active_workers','lanes','skip_reasons','discovery_complete')}
        if isinstance(value,dict):message=value.get('message','')
        stage=data.get('stage') or ('Generating documents' if 'Generating' in message else
            'Verifying application forms' if 'Checking application form' in message else
            'Screening candidates' if message.startswith('Evaluating:') else
            'Discovering jobs' if message.startswith(('Searching public','Searching for')) else self.stage)
        identity=(stage,data.get('employer') or '',data.get('title') or '',data.get('source') or '')
        identity_changed=identity!=(self.stage,self.employer,self.title,self.source)
        if identity_changed:
            self.started=now;self.stage,self.employer,self.title,self.source=identity
        counts=data.get('counts') or {}
        changed=identity_changed or message!=self.last or any(self.counts.get(k)!=v for k,v in counts.items())
        self.counts.update({k:int(v) for k,v in counts.items() if k in self.counts and v is not None})
        for key in ('batch_limit','queue_length','active_workers'):
            if data.get(key) is not None:
                value=max(0,int(data[key]));changed=changed or value!=getattr(self,key);setattr(self,key,value)
        if data.get('skip_reasons') is not None:
            changed=changed or data['skip_reasons']!=self.skip_reasons;self.skip_reasons=dict(data['skip_reasons'])
        if data.get('discovery_complete') is not None:
            changed=changed or bool(data['discovery_complete'])!=self.discovery_complete;self.discovery_complete=bool(data['discovery_complete'])
        if data.get('lanes') is not None:
            current={}
            for lane in data['lanes'][:5]:
                key=str(lane.get('id') or lane.get('job_id') or '')
                if not key:continue
                previous=self.lanes.get(key,{})
                item=dict(lane)
                same_stage=item.get('stage')==previous.get('stage')
                item['stage_started']=item.get('stage_started',previous.get('stage_started',now) if same_stage else now)
                meaningful=any(item.get(k)!=previous.get(k) for k in ('job_id','stage','step','state','completed_steps','remaining_steps'))
                item['progress_at']=item.get('progress_at',now) if meaningful else previous.get('progress_at',now)
                current[key]=item
            changed=changed or current!=self.lanes
            self.lanes=current
        changed=changed or (self.completed,self.total)!=(data.get('completed'),data.get('total'))
        self.completed=data.get('completed');self.total=data.get('total')
        if changed:self.progress_at=now
        if message and (not self.recent or self.recent[-1]!=message):self.recent.append(message)
        self.last=message
        return changed
    def lane_lines(self,active):
        """Bounded presentation of actual workers; never fabricate five lanes."""
        now=self.clock();lines=[]
        for lane in self.lanes.values():
            elapsed=max(0,int(now-lane['stage_started']));quiet=max(0,int(now-lane['progress_at']))
            state=lane.get('state','active')
            if active and state=='active' and quiet>=90:state='stalled'
            completed=lane.get('completed_steps',[]);remaining=lane.get('remaining_steps',[])
            done=len(completed) if isinstance(completed,(list,tuple)) else completed
            todo=len(remaining) if isinstance(remaining,(list,tuple)) else remaining
            steps=f'{done} done / {todo} left'
            if isinstance(completed,(list,tuple)) or isinstance(remaining,(list,tuple)):
                finished=', '.join(map(str,completed)) if isinstance(completed,(list,tuple)) else str(completed)
                upcoming=', '.join(map(str,remaining)) if isinstance(remaining,(list,tuple)) else str(remaining)
                steps+=' ('+(finished or 'none')+' → '+(upcoming or 'complete')+')'
            detail=' · '.join(str(v) for v in (lane.get('employer'),lane.get('title')) if v)
            lines.append(f"{detail} — {lane.get('stage','Waiting')} · {state} · {steps} · {elapsed}s · progress {quiet}s ago")
        return lines
    def text(self,active):
        now=self.clock();elapsed=max(0,int(now-self.started));idle=max(0,int(now-self.progress_at))
        detail=' · '.join(x for x in (self.employer,self.title,self.source) if x)
        return (self.stage+(' — '+detail if detail else ''),
            f'Stage: {elapsed}s · Last progress: {idle}s ago'+(' · Waiting — no recent progress' if active and idle>=90 else ''))


def queue_rows(engine,owner,job_rows,preparing,preparing_jobs=()):
    """All database/model work stays on the read worker, never Tk callbacks."""
    from .application_queue import discovery_candidate
    from .qualification import preparation_hold_reason
    from .application_queue import rejected_opportunity, resolved_linkedin_preparation, same_preparation_posting
    from .manual_opportunity import official_review_destination
    preferences=engine.db.profile(owner).search_preferences
    rows=list(engine.handoff_queue(owner))
    with engine.db.connect() as c:
        applications={r['id']:dict(r) for r in c.execute('SELECT * FROM applications WHERE applicant_id=?',(owner,))}
        automatic_packages={r['id']:dict(r) for r in c.execute('''SELECT a.id,r.configuration_json,
            o.id AS observation_id,o.payload_json,bound.payload_json AS prepared_payload FROM applications a JOIN runs r ON r.id=a.latest_run_id
            LEFT JOIN job_observations o ON o.id=(SELECT x.id FROM job_observations x WHERE x.job_id=a.job_id ORDER BY x.observed_at DESC,x.rowid DESC LIMIT 1)
            LEFT JOIN job_observations bound ON bound.id=json_extract(r.configuration_json,'$.source_observation_id') AND bound.job_id=a.job_id
            WHERE a.applicant_id=? AND a.status='READY' AND (json_extract(r.configuration_json,'$.preparation_context.mode')='automatic_preparation'
            OR (json_extract(r.configuration_json,'$.preparation_context.mode')='manual_completion'
                AND json_extract(r.configuration_json,'$.preparation_context.documents_first')=1)) ''',(owner,))}
        confirmed={r['application_id']:dict(r) for r in c.execute('SELECT s.* FROM confirmed_submissions s JOIN applications a ON a.id=s.application_id WHERE a.applicant_id=?',(owner,))}
        resubmitted={r[0] for r in c.execute("SELECT application_id FROM submission_receipts WHERE relation<>'same_attempt'")}
    jobs={r['job_id'] for r in applications.values()}
    for row in rows:
        saved=confirmed.get(row['application_id'])
        if saved and (row['status']!='UNKNOWN' or row['application_id'] in resubmitted):row.update(status='Submitted — Confirmed',receipt=row.get('receipt') or {
            'receipt_id':saved['confirmation_reference'],'document_run_id':saved['document_run_id']},
            confirmed_at=row.get('confirmed_at') or saved['submitted_at'],can_reprepare=False,pending_form=False)
        app=applications.get(row['application_id'])
        if not app:row['session_available']=False;continue
        if row['status']=='Preparing' and not row.get('session_available'):
            row['preparation_active']=app['job_id'] in preparing_jobs or (preparing and not preparing_jobs)
            if preparing and not preparing_jobs:preparing=False
        row['app_status']=app['status'];row['job_id']=app['job_id'];row['application_created_at']=app['created_at']
        source=job_rows.get(app['job_id']);q=json.loads(source['qualification_json']) if source and source['qualification_json'] else None
        row['match']=row.get('match_explanation') or match_summary(q)
        if 'match_category' not in row:row['match_category']=match_category(q)
    for jid,source in job_rows.items():
        if jid in jobs or not source['qualification_json']:continue
        q=json.loads(source['qualification_json'])
        if q.get('career_status')!='Eligible' or q.get('outcome')=='Rejected':continue
        row=discovery_candidate(dict(source,job_id=jid));row['match']=match_summary(q);rows.append(row)
    decorated=engine.decorate_application_queue(owner,rows)
    settings=engine.workspace.settings()
    since=engine.workspace.operational_since()
    for row in decorated:
        note=row.get('queue_note',{})
        if row.get('receipt') and row['application_id'] in confirmed:
            row['receipt']['confirmation_source']=confirmed.get(row['application_id'],{}).get('confirmed_by')
        review_scope = (note.get('confirmation_review') or {}).get('prepared_scope') or {}
        pending_email = bool(review_scope and review_scope.get('document_run_id') == applications.get(row['application_id'],{}).get('latest_run_id'))
        if not row.get('receipt') and (pending_email or note.get('submission_report') and row['status']!='UNKNOWN'):
            row.update(status='Confirmation pending',session_available=False,pending_form=False,automatic_form_pending=False,can_reprepare=False)
            continue
        if note.get('confirmation_export_pending'):
            row['export_pending']=True
        parked_run=note.get('automatic_form_parked_run')
        app=applications.get(row['application_id'])
        package=automatic_packages.get(row['application_id'])
        if package and package['payload_json']:
            row['listing_id']=json.loads(package['payload_json']).get('provenance',{}).get('linkedin_job_id','')
        permitted=bool(package and not row.get('archived') and not row.get('receipt')
            and row.get('application_created_at','') >= since
            and not row.get('session_available') and not row.get('has_submission_attempt') and row['status']!='UNKNOWN'
            and row.get('session_state') in {'','CLOSED'} and not rejected_opportunity(note)
            and note.get('disposition') not in {'Keep for review','Complete manually'})
        row['automatic_form_pending']=False
        reason='Saved work is on hold outside automatic preparation.'
        if permitted:
            config=json.loads(package['configuration_json']);check=note.get('form_check',{})
            job=DiscoveredJob.model_validate_json(package['payload_json']) if package['payload_json'] else None
            qualification=config['preparation_context'].get('qualification')
            context=config['preparation_context']
            v3=context.get('documents_first')
            prepared=DiscoveredJob.model_validate_json(package['prepared_payload']) if package['prepared_payload'] else None
            promoted=bool(v3 and prepared and job and resolved_linkedin_preparation(prepared,job))
            same=bool(job and (config.get('source_observation_id')==package['observation_id'] or
                v3 and prepared and same_preparation_posting(prepared,job)))
            if (not same or context['mode']=='manual_completion' and not promoted
                    or note.get('manual_only') and not (promoted or parked_run==app['latest_run_id'])
                    or (v3 and not official_review_destination(job)) or (not v3 and
                    (not check.get('usable') or check.get('official_url')!=job.job_url or check.get('application_url')!=job.apply_url))):
                reason='Saved form feasibility or posting has changed. Documents are preserved.'
            elif not v3 and (not employment_allowed(job,preferences) or (qualification and
                preparation_hold_reason(job,Qualification.model_validate(qualification),preferences))):
                row['can_reprepare']=False
                reason='Current eligibility or preparation priorities exclude automatic preparation.'
            else:
                parked=parked_run==app['latest_run_id'] and check.get('application_url')==job.apply_url
                row['form_retry_eligible']=bool(v3 and row['can_reprepare'] and check.get('category')!='Posting Closed')
                row['automatic_form_pending']=bool((row.get('pending_form') or promoted and not row.get('session_state')) and not parked
                    and settings.preparation_enabled and settings.automatic_form_preparation
                    and row.get('automatic_document_preparation'))
                if row['automatic_form_pending']:
                    row['status']='Pending Form Preparation'
        if (row['status']=='UNKNOWN' and row.get('session_state')=='CLOSED' and not row.get('archived')
                and (not since or row.get('application_created_at','') < since)):
            row.update(archived=True,archive_reason='Historical uncertain submission with a closed browser. Duplicate protection remains active.')
        if (row.get('pending_form') and not row['automatic_form_pending'] and row['status']!='Manual Completion'
            or (row['status']=='Preparing' and not row.get('session_available') and not row.get('preparation_active'))
            or (row['status']=='Session Expired' and row.get('session_state') and not row.get('can_reprepare')
                and (row['session_state']=='CLOSED' or not row.get('session_owner_alive')))
            or (row['status']=='Needs Attention' and not row.get('session_available') and
                (row.get('app_status')=='FAILED' or row.get('app_status')=='NEEDS_REVIEW' and row.get('automatic_document_preparation')))):
            row.update(status='Deferred',pending_form=False)
            row['deferred_reason']=note.get('reason') or reason
    return decorated


def collect_snapshot(engine,owner,processing=False,preparing=False,preparing_jobs=(),*,include_history=True,source_totals=True,
                     display_jobs=True, check_pending=True, include_statistics=True,documents_first=False):
    batch=engine.db.latest_discovery_batch(owner, since=engine.workspace.operational_since())
    raw=(engine.db.processing_rows(owner) if processing else engine.db.discovery_rows(batch['id'],owner)) if batch else []
    jobs={r['job_id']:r for r in raw};display=[]
    for jid,row in jobs.items() if display_jobs else ():
        job=DiscoveredJob.model_validate_json(row['payload_json']);q=Qualification.model_validate_json(row['qualification_json']) if row['qualification_json'] else None
        if job.description_quality != 'full':
            q = None
        original=job.original_posted_at or (job.published_at if job.publication_basis=='First published' else None)
        outcome=match_category(q) if q and q.outcome in {'Confident','Target','Reach','Super Reach'} else q.outcome if q else 'Not Yet Assessed' if job.description_quality != 'full' else 'Pending'
        values={'company':job.company,'title':job.title,'location':job.location or 'Unknown',
            'source':job.source_attribution.split(' · ')[0] or job.source,'eligibility':q.eligibility_status if q else 'Pending',
            'outcome':outcome,'score':q.score if q and q.score is not None else -1,'published':original.strftime('%Y-%m-%d') if original else 'Date unknown',
            'queue':(row['queue_status'] or 'Pending') if row['selected'] else 'Not selected',
            'preparation':row['preparation_status'] or 'NOT_STARTED','submission':row['submission_status'] or 'NOT_ATTEMPTED'}
        display.append((jid,values,q.career_status if q else 'Pending',bool(row['selected'])))
    profile=engine.db.profile(owner);saved_documents=False
    if check_pending and batch and profile.search_preferences.automatic_document_preparation and engine.workspace.settings().preparation_enabled:
        from .preparation_workers import pending_document_rows
        saved_documents=bool(pending_document_rows(engine,batch['id'],owner,profile.search_preferences,
                                                  documents_first=documents_first,batch_only=documents_first))
    browser=engine.employer_status(owner)
    active_application=engine.db.application(browser['application_id'],owner) if browser else None
    controller=getattr(engine,'_employer',None)
    handoff=json.loads(browser['details_json']).get('human_handoff',{}) if browser else {}
    released=bool(browser and controller and controller.session_id==browser['id'] and controller.browser
        and getattr(controller.browser,'live_session_available',True)
        and getattr(controller.browser,'manual_control',False)
        and getattr(controller.browser,'preparation_release_verified',False)
        and handoff.get('passive_observation'))
    summary=(engine.db.discovery_summary(batch['id'],owner) if source_totals else
             {'discovered':len(raw),'processed':sum(bool(row['qualification_json']) for row in raw)}) if batch else {}
    return {'owner':owner,'batch':batch,'summary':summary,
        'jobs':jobs,'display':display,'history':engine.db.history(owner) if include_history else [],'applications':queue_rows(engine,owner,jobs,preparing,preparing_jobs),
        'statistics':engine.application_statistics(owner) if include_statistics else {},'received_at':time.monotonic(),
        'saved_documents_pending':saved_documents,'browser_active':bool(browser),
        'preparation_worker_limit':profile.search_preferences.preparation_workers,
        'active_browser_released':released,
        'active_browser_attention':handoff.get('attention_reason',''),
        'active_browser_label':active_application['company']+' — '+active_application['title'] if active_application else ''}
