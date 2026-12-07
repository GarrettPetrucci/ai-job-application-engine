"""Five bounded document lanes behind one serial form-feasibility worker.

No browser form filling or submission occurs here. Existing owning-GUI callbacks
receive validated package IDs only after the disposable form check has finished.
"""
from concurrent.futures import ThreadPoolExecutor,wait,FIRST_COMPLETED
from datetime import datetime,timezone
import json,threading,time
from .models import DiscoveredJob,Qualification


def pending_document_rows(engine,batch_id,owner,preferences,*,considered=(),reassess=None,protection=None,
                          documents_first=False,batch_only=False):
    from .application_queue import prepared_linkedin_jobs, protected_preparation_jobs, rejected_opportunity
    from .discovery import canonical_url
    from .qualification import document_preparation_hold, preparation_hold_reason,select_batch
    from .form_feasibility import FEASIBILITY_VERSION
    from .manual_opportunity import document_fallback
    from .posting_review import PostingReviews, posting_hold, reviewed_manual_job
    # The saved queue spans discovery batches. An existing application keeps
    # its own documents and is considered by the browser queue instead.
    # Use the most recent screened record for each job. An older selected row
    # must not override a changed posting that now fails qualification.
    since = engine.workspace.operational_since()
    if since and engine.db.discovery_batch(batch_id, owner)['created_at'] < since:
        return []
    rows=engine.db.pending_screened_rows(owner,since=since,**({'documents_first':True} if documents_first else {}))
    notes={note['job_id']:(note['archived'],json.loads(note['details_json'])) for note in engine.db.queue_notes(owner)}
    reviews=PostingReviews(engine.db,engine.workspace,owner)
    protected,historical=protection if protection is not None else protected_preparation_jobs(engine,owner)
    revision=engine.db.active_evidence(owner)['id']
    ranked=[]
    existing_packages = prepared_linkedin_jobs(engine.db,owner) if documents_first else {}
    hold_reason = document_preparation_hold if documents_first else preparation_hold_reason
    for row in rows:
        if batch_only and row['batch_id'] != batch_id:
            continue
        if (row['qualification_revision_id'] != revision or row['job_id'] in protected or row['job_id'] in considered
            or not row['qualification_json']):
            continue
        archived,info=notes.get(row['job_id'],(False,{}))
        retryable = documents_first and row['preparation_status']=='FAILED' and info.get('document_retry_run') == row.get('preparation_run_id')
        if row['preparation_status'] and not retryable:
            continue
        check=info.get('form_check') or {}
        job=DiscoveredJob.model_validate_json(row['payload_json'])
        if existing_packages.get(job.provenance.get('linkedin_job_id'),set()) - {row['job_id']}:
            continue
        original=job
        review=reviews.review(row,job)
        if posting_hold(job,review):continue
        job=reviewed_manual_job(job,review)
        if historical and canonical_url(job.job_url,allow_http=True) in historical:
            continue
        if (archived or rejected_opportunity(info) or info.get('manual_only') or info.get('disposition') in {'Keep for review','Complete manually'} or
            (not documents_first and job is original and not info.get('retry_requested') and check.get('feasibility_version')==FEASIBILITY_VERSION
             and check.get('official_url')==job.job_url and check.get('application_url')==job.apply_url
             and not document_fallback(job,check)
             and not check.get('usable') and check.get('category') not in {'Website Issue','System Issue','Browser Issue'})):
            continue
        result=Qualification.model_validate_json(row['qualification_json'])
        if reassess is not None:
            result=reassess(row,job)
        same_closed = (check.get('category')=='Posting Closed' and check.get('official_url')==job.job_url
                       and check.get('application_url')==job.apply_url)
        if not hold_reason(job,result,preferences) and not same_closed:
            ranked.append((row,result))
    indexed={row['job_id']:row for row,_ in ranked}
    return [indexed[job_id] for job_id in select_batch([(row['job_id'],result) for row,result in ranked],
        recent_days=preferences.recent_days,stale_days=preferences.stale_days,prescreened=documents_first)]


def process(engine,batch_id,owner,*,checker=None,writer=None,limit=None,progress=lambda _:None,
            checkpoint=lambda:True,stream_event=None,stream_done=None,documents_first=False,batch_only=False):
    from .application_queue import note_for,check_form,duplicate_reason,rejected_opportunity
    from .offline import ChatGPTUnavailable
    from .qualification import document_preparation_hold, preparation_hold_reason,evaluate
    from .manual_opportunity import document_fallback, manual_destination
    from .evidence import load_facts
    from .posting_review import PostingReviews, posting_hold, reviewed_manual_job
    from .workflow import WorkerProgress
    profile=engine.db.profile(owner);_,facts=load_facts(engine.workspace,engine.db,owner)
    answers=engine.db.answers(owner);workers=profile.search_preferences.preparation_workers
    summary=dict(reviewed=0,supported=0,website_issues=0,unsupported=0,verification=0,documents_prepared=0,
        missing_information=0,failed=0,deferred=0,prepared_application_ids=[])
    considered=set();futures={};lanes={};lock=threading.RLock();yield_browser=False;stopped=False
    writer_unavailable = threading.Event()
    assessments={}
    hold_reason = document_preparation_hold if documents_first else preparation_hold_reason
    def assess(row,job):
        key=row['observation_id']
        if key not in assessments:
            assessments[key]=evaluate(job,profile,facts,profile.search_preferences,eligibility_answers=answers)
        return assessments[key]
    def emit(message,*,lane=None,stage=None,prepared_id='',queue_length=None):
        with lock:
            active=sum(item['state'] in {'active','waiting','stalled'} for item in lanes.values())
            event=WorkerProgress(message,stage=stage or (lane['stage'] if lane else 'Preparing applications'),
                employer=lane['employer'] if lane else '',title=lane['title'] if lane else '',
                counts={'preparing':active},
                prepared_application_id=prepared_id,queue_length=queue_length,active_workers=active,
                lanes=[dict(x) for x in lanes.values()])
        progress(event)
    def lane_progress(lane,event):
        with lock:
            now=time.monotonic();stage=getattr(event,'stage','') or str(event)
            if callable(stage):stage=str(event)
            if stage!=lane['stage']:lane['stage_started']=now
            steps=['form feasibility','analysis','evidence selection','writing brief','document writing','factual validation','document assembly','document rendering','employer form']
            phase=getattr(event,'step',None)
            index={'analysis':1,'retrieval':2,'writing_brief':3,'writing':4,'validation':5,'documents':6,
                   'layout_wait':7,'layout':7,'complete':8}.get(phase,1)
            lane.update(stage=stage,step=phase,state='waiting' if phase=='layout_wait' else 'active',
                completed_steps=steps[:index],remaining_steps=steps[index:],progress_at=now)
        emit(str(event),lane=lane)
    def prepare(row,lane,verified_form):
        if writer_unavailable.is_set():
            return {'status':'SKIPPED','id':''}
        try:return engine.prepare_discovered(row['batch_id'],owner,row['job_id'],writer=writer,
            progress=lambda event:lane_progress(lane,event),verified_form=verified_form,documents_first=documents_first,
            expected_failed_run=lane.get('retry_run'))
        except ChatGPTUnavailable:
            writer_unavailable.set()
            raise
        except Exception as error:
            # Raw provider exceptions may contain applicant text. The existing
            # run holds validation evidence; queue diagnostics use stable codes.
            try:
                engine.db.save_queue_note(owner,'job:'+row['job_id'],job_id=row['job_id'],details={
                    'stage':'deferred','reason':'Automatic preparation failed; deferred while other jobs continue. See saved run diagnostics.',
                    'failure_code':'DOCUMENT_VALIDATION_FAILED' if isinstance(error,ValueError) else 'DOCUMENT_PREPARATION_FAILED',
                    'error_type':type(error).__name__,'retryable':False,'issue_category':'System Issue'})
            except Exception:
                emit('Failure diagnostics could not be saved; retain existing run for review.',lane=lane)
            return {'status':'FAILED','id':''}
    def eligible_rows():
        if documents_first and stream_done is not None and not stream_done.is_set():
            return []
        return pending_document_rows(engine,batch_id,owner,profile.search_preferences,considered=considered,reassess=assess,
                                     documents_first=documents_first,batch_only=batch_only)
    executor=ThreadPoolExecutor(max_workers=workers,thread_name_prefix='document-preparation')
    try:
        while True:
            # Drain completions before admitting another browser check. A Ready
            # milestone is never emitted while a disposable check is in flight.
            for future,(row,lane) in list(futures.items()):
                if not future.done():continue
                try:result=future.result()
                except ChatGPTUnavailable:raise
                except Exception:result={'status':'FAILED','id':''}
                del futures[future]
                with lock:
                    lane.update(state='completed' if result['status'] in {'READY','NEEDS_REVIEW'} else 'failed',
                        result=result['status'],
                        stage='Documents prepared' if result['status'] in {'READY','NEEDS_REVIEW'} else 'Deferred after failure',
                        completed_steps=['form feasibility','analysis','evidence selection','writing brief','document writing','factual validation','document assembly','document rendering'] if result['status'] in {'READY','NEEDS_REVIEW'} else lane['completed_steps'],
                        remaining_steps=['employer form'] if result['status']=='READY' else ['validated documents','employer form'],progress_at=time.monotonic())
                if result['status'] in {'READY','NEEDS_REVIEW'}:summary['documents_prepared']+=1
                else:summary['failed']+=1;summary['deferred']+=1
                if result['status']=='READY' and not lane.get('manual'):
                    summary['prepared_application_ids'].append(result['id'])
                    if not documents_first and profile.search_preferences.automatic_document_preparation:
                        yield_browser=True;summary['awaiting_form_handoff']=True
                if not checkpoint():stopped=True
                emit(lane['employer']+': '+lane['stage']+'.',lane=lane,
                    prepared_id=result['id'] if result['status']=='READY' and not stopped and not lane.get('manual') else '')
            if not stopped and not checkpoint():stopped=True
            rows=eligible_rows() if not stopped and not writer_unavailable.is_set() and not yield_browser and len(futures)<workers else []
            pending=len(rows)
            if rows and len(futures)<workers and (documents_first or not engine.db.active_employer_session(owner)) and (limit is None or summary['reviewed']<limit):
                row=rows[0];considered.add(row['job_id'])
                note=note_for(engine,owner,row['job_id']);info=json.loads(note['details_json']) if note else {}
                if note and (note['archived'] or rejected_opportunity(info) or info.get('manual_only') or info.get('disposition') in {'Keep for review','Complete manually'}):continue
                job=DiscoveredJob.model_validate_json(row['payload_json'])
                review=PostingReviews(engine.db,engine.workspace,owner).review(row,job)
                if posting_hold(job,review):continue
                job=reviewed_manual_job(job,review)
                q=assess(row,job)
                if hold_reason(job,q,profile.search_preferences) or duplicate_reason(engine,owner,row['job_id']):continue
                with engine.db.connect() as c:
                    old=c.execute('SELECT latest_run_id FROM applications WHERE applicant_id=? AND job_id=?',(owner,row['job_id'])).fetchone()
                retry_run = old['latest_run_id'] if (documents_first and old and old['latest_run_id']
                            and info.get('document_retry_run') == old['latest_run_id']) else None
                if old and old['latest_run_id'] and not retry_run:continue
                if not row['selected']:
                    engine.db.queue_screened_job(row['batch_id'],owner,row['job_id'],engine.workspace.settings().preparation_enabled,documents_first=documents_first)
                    row=dict(row,selected=1)
                summary['reviewed']+=1
                free=next(index for index in range(1,workers+1) if index not in {lane['id'] for _,lane in futures.values()})
                now=time.monotonic();lane=dict(id=free,job_id=row['job_id'],employer=job.company,title=job.title,
                    stage='Verifying application forms',task='feasibility',state='active',completed_steps=[],remaining_steps=['form feasibility','analysis','documents','employer form'],
                    stage_started=now,progress_at=now,retry_run=retry_run)
                lanes[free]=lane
                manual = bool(manual_destination(job))
                if documents_first or manual:
                    lane.update(manual=manual,task='documents',stage='Preparing documents for manual completion' if manual else 'Preparing documents',
                                remaining_steps=['analysis','documents'],stage_started=time.monotonic())
                    if engine.workspace.settings().preparation_enabled or writer is not None:
                        futures[executor.submit(prepare,row,lane,None)]=(row,lane)
                    else:
                        summary['missing_information']+=1
                        lane.update(state='failed',stage='Preparation disabled')
                    continue
                try:
                    with engine._browser_preparation_lock:
                        if engine.db.active_employer_session(owner):
                            considered.discard(row['job_id']);lane.update(state='waiting',stage='Browser in use');break
                        emit('Checking application form: '+job.company+' — '+job.title,lane=lane,queue_length=pending-1)
                        result=check_form(engine,owner,row['job_id'],checker=checker,observation_id=row['observation_id'])
                except Exception as error:
                    result={'usable':False,'category':'System Issue','reason':'Form-check worker unavailable; safely deferred.','reason_code':'FORM_CHECK_ERROR','error_type':type(error).__name__}
                if not result.get('usable'):
                    category=result.get('category','Website Issue');temporary=category in {'System Issue','Website Issue','Browser Issue'}
                    key={'Unsupported Application':'unsupported','Human Verification':'verification'}.get(category,'website_issues')
                    summary[key]+=1
                    if document_fallback(job,result):
                        if not checkpoint():
                            stopped=True;lane.update(state='failed',stage='Stopped before document preparation');continue
                        if engine.workspace.settings().preparation_enabled or writer is not None:
                            lane.update(manual=True,task='documents',stage='Preparing documents for applicant review',
                                        completed_steps=['form feasibility'],remaining_steps=['analysis','documents'],stage_started=time.monotonic())
                            futures[executor.submit(prepare,row,lane,result)]=(row,lane)
                            continue
                    if temporary:
                        summary['deferred']+=1
                        engine.db.save_queue_note(owner,'job:'+row['job_id'],job_id=row['job_id'],details={'stage':'deferred','retryable':True,
                            'reason':'Temporary form-check failure; deferred for a later bounded check.','issue_category':category})
                    lane.update(state='failed',stage='Deferred' if temporary else category,progress_at=time.monotonic())
                    emit(job.company+': '+lane['stage']+'; continuing other candidates.',lane=lane);continue
                summary['supported']+=1
                if not checkpoint():
                    stopped=True;lane.update(state='failed',stage='Stopped before document preparation');continue
                if not engine.workspace.settings().preparation_enabled and writer is None:
                    summary['missing_information']+=1;lane.update(state='failed',stage='Preparation disabled')
                    engine.db.save_queue_note(owner,'job:'+row['job_id'],job_id=row['job_id'],details={'stage':'preparation',
                        'reason':'Document preparation is disabled in Settings. Verify the connected writer before enabling.','issue_category':'Missing Information'})
                    emit(job.company+': preparation disabled.',lane=lane);continue
                lane.update(task='documents',stage='Preparing documents',completed_steps=['form feasibility'],remaining_steps=['analysis','documents','employer form'],stage_started=time.monotonic())
                futures[executor.submit(prepare,row,lane,result)]=(row,lane)
                # Give an immediately completed package the first opportunity to
                # yield its browser slot; real independent document tasks overlap.
                time.sleep(0);continue
            with lock:
                for _,lane in futures.values():
                    if time.monotonic()-lane['progress_at']>=90 and lane['state']!='stalled':
                        lane['state']='stalled';emit('Waiting for bounded external step: '+lane['employer'],lane=lane,queue_length=pending)
            if futures:wait(futures,timeout=.05,return_when=FIRST_COMPLETED);continue
            if stopped or yield_browser or (not documents_first and engine.db.active_employer_session(owner)) or (limit is not None and summary['reviewed']>=limit):break
            if stream_done is None:
                if not rows:break
            elif stream_done.is_set():
                # The collector can publish its final selected rows between
                # our empty read and observing completion. Re-read after that
                # signal before deciding there is nothing left to prepare.
                if not rows and not eligible_rows():break
                continue
            if stream_event is not None:stream_event.wait(.5);stream_event.clear()
            elif not rows:break
        backlog=len(eligible_rows())
        summary['pending_documents']=backlog
        summary['browser_busy']=bool(engine.db.active_employer_session(owner))
        emit('Preparation work chunk finished.',stage='Preparation complete',queue_length=backlog)
        return summary
    finally:
        # Existing request/render deadlines bound each task; never abandon a
        # writer and pretend it was cancelled while it may still create output.
        executor.shutdown(wait=True)
