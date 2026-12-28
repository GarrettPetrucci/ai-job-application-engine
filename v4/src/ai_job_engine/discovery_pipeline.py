"""Bounded collection and the existing preparation queue, sharing safe controls."""
from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta, timezone
from itertools import islice
import json,re,threading,time
from types import SimpleNamespace
from .models import DISCOVERY_EMPLOYER_LIMIT,MARKET_SEARCH_SOURCES,DiscoveredJob,Profile,SearchPreferences,Qualification
from .discovery import DiscoveryError,PublicJobSources,FetchResult,identity_aliases,canonical_url
from .qualification import evaluate,automatically_eligible,select_batch,preparation_hold_reason,document_preparation_hold
from .qualification_policy import (VERSION,match_category,career_direction,clearly_unrelated_title,data_delivery_duties,
    employment_allowed,full_time_established,normalize,posting_freshness,preference_assessment,preparation_location_rank)
from .evidence import load_facts
from .posting_resolution import (DESTINATION_UNRESOLVED, FOUND, LINKEDIN_RESOLUTION_LIMIT, RESOLVER_VERSION,
                                 PostingResolver, linkedin_lead, retry_due)
from .job_search import _company_key


OFFICIAL_SOURCES = {'greenhouse', 'lever', 'ashby', 'smartrecruiters'}
SOURCE_SLICE = 5
SOURCE_VISITS_PER_BATCH = 60
SOURCE_POSTINGS_PER_SEARCH = 100


def retrieval_order(jobs, preferences, applicant_location, *, retained=(), skip=lambda _: False, skipped=None,
                    linkedin_priority=lambda _: (0, 99, 0, 0, 0)):
    """Use the screening budget on relevant jobs across distinct employers."""
    current = datetime.now(timezone.utc)
    groups = defaultdict(lambda: defaultdict(list))
    candidates = []
    skipped = Counter() if skipped is None else skipped
    for job in jobs:
        if linkedin_lead(job) and job.description_quality != 'full':
            candidates.append((2, (*linkedin_priority(job), job.source_id), job))
            continue
        career, duties = career_direction(job.title, preferences, job.description)
        if career == 'Excluded' and clearly_unrelated_title(job.title):
            skipped['Clearly unrelated roles'] += 1
            continue
        location = preparation_location_rank(job, preferences, applicant_location)
        hours = employment_allowed(job, preferences)
        full_time = not preferences.full_time_only or full_time_established(job)
        band = 0 if career == 'Eligible' and location != 99 and hours and full_time else 1 if career == 'Eligible' else 2
        if not hours or (job.expires_at and job.expires_at <= current):
            band = 2
        age, _, _ = posting_freshness(job, current, preferences)
        freshness = 0 if age is not None and age < preferences.recent_days else 1 if age is None or age <= preferences.stale_days else 2
        title = normalize(job.title)
        hint = 0 if any(value.casefold() in title for value in preferences.target_titles) else 1 if any(value.casefold() in title for value in preferences.adjacent_titles) else 2
        data_duties = data_delivery_duties(duties) if career == 'Eligible' else 0
        compensation = preference_assessment(job, preferences)['compensation_preference_rank']
        order = (-data_duties, location, freshness, compensation, hint, job.source_id)
        candidates.append((band, order, job))
    # Choose one posting per verified identity before allocating employer slots.
    # An official listing wins an equivalent public aggregator observation.
    seen = set()
    for band, order, job in sorted(candidates, key=lambda item: (
        item[2].source not in OFFICIAL_SOURCES, item[1][1], item[0], item[1])):
        aliases = identity_aliases(job)
        if aliases & seen:
            skipped['Duplicate source observations'] += 1
            continue
        seen.update(aliases)
        groups[band][normalize(job.company)].append((order, job))
    for employers in groups.values():
        for postings in employers.values():
            postings.sort(key=lambda pair: pair[0])
    companies = {company for group in groups.values() for company in group}
    slots = Counter(normalize(job.company) for job in retained)
    # When multiple employers are available, an unusually large board should
    # never exhaust the batch after smaller employers run out of relevant jobs.
    ceiling = min(DISCOVERY_EMPLOYER_LIMIT, max(2, (preferences.discovery_batch_limit + 7) // 8)) if len(companies) > 1 else DISCOVERY_EMPLOYER_LIMIT
    for band in sorted(groups):
        rounds = deque((company, deque(postings)) for company, postings in sorted(groups[band].items(), key=lambda pair: pair[1][0][0]))
        while rounds:
            company, postings = rounds.popleft()
            if slots[company] >= ceiling:
                skipped['Employer screening cap'] += len(postings)
                continue
            while postings:
                job = postings.popleft()[1]
                if not skip(job):
                    slots[company] += 1
                    yield job
                    break
            if postings:
                rounds.append((company, postings))


def run(engine,batch_id,owner,*,source=None,progress=lambda _:None,check_forms=False,form_checker=None,writer=None,
        source_positions=None,documents_first=False,preparation_limit=None,suspend=lambda:False):
    from .workflow import WorkerProgress
    from .qualification_policy import FIT_PRIORITY
    from .application_queue import process_batch,protected_preparation_jobs,rejected_opportunity
    from .posting_review import PostingReviews, posting_hold, reviewed_manual_job
    db=engine.db;batch=db.discovery_batch(batch_id,owner)
    since = engine.workspace.operational_since()
    if since:
        if batch['created_at'] < since:
            raise ValueError('Historical searches cannot run in the active workspace.')
        saved_sources = SearchPreferences.model_validate_json(batch['preferences_json']).sources
        exact = (len(saved_sources) == 1 and saved_sources[0].posting_id and
                 saved_sources[0].source in {'greenhouse','lever','ashby','smartrecruiters'})
        if not exact and any(spec.source not in {'nyc','job_alert','manual'} for spec in saved_sources):
            raise ValueError('This saved plan includes a source outside the operational discovery policy.')
    if any(r['qualification_json'] and json.loads(r['qualification_json']).get('version')!=VERSION for r in db.discovery_rows(batch_id,owner)):
        raise ValueError('This batch has historical qualification rules. Run requalify to preserve it and assess a new batch.')
    if source is None:
        from .job_alerts import JobAlertSource
        def alert_enabled(provider):
            settings = db.profile(owner).search_preferences
            return settings.discover_job_alerts and provider in settings.job_alert_providers and 'job_alert' not in settings.disabled_sources
        alerts = JobAlertSource(reader=lambda:engine.gmail_client(owner),
            days=lambda:db.profile(owner).search_preferences.job_alert_lookback_days, enabled=alert_enabled,
            processed=lambda identifier:db.alert_processed(owner,identifier),
            remember=lambda identifier:db.remember_alert(owner,identifier))
        source=PublicJobSources(cache_dir=engine.workspace.path('source_cache'),alert_source=alerts)
    if ('live' if source.is_live else 'test')!=batch['mode']:raise ValueError('A test batch cannot be presented as live discovery, or vice versa.')
    resolver = None
    if isinstance(source, PublicJobSources):
        from .posting_resolution import load_career_sites
        resolver = PostingResolver(source, registry=load_career_sites(engine.workspace))
    db.claim_discovery(batch_id,owner,engine._worker_id)
    with engine._lock:engine._discovery_active.add(batch_id)
    profile=Profile.model_validate_json(batch['profile_json']);prefs=SearchPreferences.model_validate_json(batch['preferences_json'])
    batch_limit=prefs.discovery_batch_limit
    hold_reason = document_preparation_hold if documents_first else preparation_hold_reason
    _,facts=load_facts(engine.workspace,db,owner,batch['revision_id']);answers=db.answers(owner)
    protected,historical=protected_preparation_jobs(engine,owner)
    counts=dict(discovered=0,screened=0,potential=0,skipped_deferred=0,preparing=0,ready=0)
    skip_reasons={};state_lock=threading.RLock();wake=threading.Event();finished=threading.Event();prep_result={};prep_thread=None
    paused=False;discovery_complete=False;stopping=False
    def emit(message,stage,*,job=None,source_name='',completed=None,total=None,step=None):
        with state_lock:
            event=WorkerProgress(message,stage=stage,employer=job.company if job else '',title=job.title if job else '',
                source=source_name or (job.source if job else ''),counts=counts,completed=completed,total=total,
                batch_limit=batch_limit,skip_reasons=dict(skip_reasons),discovery_complete=discovery_complete,step=step,
                listing_id=job.provenance.get('linkedin_job_id','') if job else '')
        progress(event)
    def checkpoint():
        nonlocal paused,stopping
        while True:
            if stopping:return False
            status=db.discovery_checkpoint(batch_id,engine._worker_id)
            if status=='STOPPING':stopping=True;return False
            if suspend():return False
            if status!='PAUSED':
                if paused:emit('Resuming saved search.','Resuming search');paused=False
                return True
            if not paused:emit('Search paused; active steps will finish safely.','Paused');paused=True
            time.sleep(.1)
    def prep_progress(event):
        # Structured lane events carry current preparation counters; collection
        # counters remain authoritative and are never reset by another lane.
        if hasattr(event,'counts'):
            with state_lock:
                counts.update({k:v for k,v in event.counts.items() if k in {'preparing','ready'}})
                event.counts=dict(counts);event.batch_limit=batch_limit
                event.skip_reasons=dict(skip_reasons);event.discovery_complete=discovery_complete
        progress(event)
    def prepare_pending():
        try:prep_result.update(process_batch(engine,batch_id,owner,checker=form_checker,writer=writer,progress=prep_progress,
            checkpoint=checkpoint,stream_event=wake,stream_done=finished,documents_first=documents_first,batch_only=documents_first,
            limit=(preparation_limit if preparation_limit is not None else prefs.max_qualified) if documents_first else None))
        except Exception as error:
            # Coordinator errors are distinct from per-job failures, which are
            # isolated by process_batch. Keep diagnostics free of provider text.
            prep_result['coordinator_error']=type(error).__name__
            emit('Preparation coordinator stopped; saved diagnostics retained.','Preparation unavailable')
    def publish():
        rows=db.discovery_rows(batch_id,owner)
        current_reviews=PostingReviews(db,engine.workspace,owner)
        current_protected,_=protected_preparation_jobs(engine,owner)
        archived={n['job_id'] for n in db.queue_notes(owner) if n['archived']
                  or rejected_opportunity(info:=json.loads(n['details_json'])) or info.get('manual_only')
                  or info.get('disposition') in {'Keep for review','Complete manually'}}
        candidates=[]
        for row in rows:
            if not row['qualification_json'] or row['job_id'] in archived or row['job_id'] in current_protected:
                continue
            result=Qualification.model_validate_json(row['qualification_json'])
            job=DiscoveredJob.model_validate_json(row['payload_json'])
            review=current_reviews.review(row,job)
            if not posting_hold(job,review) and not hold_reason(reviewed_manual_job(job,review),result,prefs) and not was_applied(row['job_id'],job) and (
                not row['preparation_status'] or row['selected']):
                candidates.append((row['job_id'],result))
        selected=select_batch(candidates,None,recent_days=prefs.recent_days,stale_days=prefs.stale_days,prescreened=documents_first)
        db.publish_selection(batch_id,owner,selected,engine.workspace.settings().preparation_enabled,documents_first=documents_first)
        wake.set()
        return selected
    def was_applied(job_id,job):
        return job_id in protected or (historical and canonical_url(job.job_url,allow_http=True) in historical)
    try:
        retained=db.discovery_rows(batch_id,owner);seen={r['job_id'] for r in retained};counts['discovered']=len(seen)
        known={}
        prior=[DiscoveredJob.model_validate_json(row['payload_json']) for row in retained]
        aliases=set().union(*(identity_aliases(job) for job in prior))
        employer_counts=Counter(normalize(job.company) for job in prior)
        for row, job in zip(retained, prior):
            if row['qualification_json']:
                counts['screened'] += job.description_quality == 'full'
                saved=Qualification.model_validate_json(row['qualification_json'])
                counts['potential' if (not hold_reason(job,saved,prefs) if documents_first else automatically_eligible(saved)) else 'skipped_deferred']+=1
        bounded=hasattr(source,'fetch_slice')
        if bounded:source.checkpoint=checkpoint
        if check_forms:
            prep_thread=threading.Thread(target=prepare_pending,name='preparation-coordinator',daemon=True);prep_thread.start()
        def screen(row):
            if row['qualification_json']:return
            job=DiscoveredJob.model_validate_json(row['payload_json'])
            complete_description = job.description_quality == 'full'
            if complete_description:
                emit('Reading the saved job description.','Screening candidates',source_name='',step='screening')
                emit('Evaluating: '+job.company+' — '+job.title,'Screening candidates',job=job,completed=counts['screened'],total=counts['discovered'],step='qualification')
            result=evaluate(job,profile,facts,prefs,eligibility_answers=answers);db.save_qualification(batch_id,row['job_id'],result)
            if not documents_first:
                wake.set()
            counts['screened'] += complete_description
            hold = hold_reason(job,result,prefs) if documents_first else ''
            eligible=not hold if documents_first else automatically_eligible(result)
            counts['potential' if eligible else 'skipped_deferred']+=1
            decision=match_category(result) if result.outcome in FIT_PRIORITY else 'Skipped' if result.outcome=='Rejected' else 'Deferred'
            if not eligible:
                reason=hold or ('Complete job description needed' if not complete_description else
                        'Unrelated role' if result.career_status=='Excluded' else
                        'Location or legal eligibility' if result.geography_status!='Eligible' or result.eligibility_status=='Ineligible' else 'Deferred eligibility')
                skip_reasons[reason]=skip_reasons.get(reason,0)+1
            message = 'Classified '+job.company+' — '+job.title+': '+decision if complete_description else 'Not Yet Assessed — '+job.company+' — '+job.title
            emit(message,'Screening candidates',job=job,completed=counts['screened'],total=counts['discovered'],step='qualification')
        # Resume pending records before requesting another source snapshot.
        for row in retained:
            if not checkpoint():break
            screen(row)
        failed=[]
        specs={spec.cache_key:spec for spec in prefs.sources}
        market_first=any(spec.source in MARKET_SEARCH_SOURCES for spec in specs.values())
        if source_positions is None:
            providers=[deque(key for key,spec in specs.items() if spec.source==provider)
                       for provider in ('greenhouse','lever','ashby','smartrecruiters')]
            positions=deque((key,0) for key in specs if key == 'manual:resolve-linkedin')
            positions.extend((key,0) for key,spec in specs.items() if spec.source in MARKET_SEARCH_SOURCES)
            while any(providers):
                positions.extend((group.popleft(),0) for group in providers if group)
            positions.extend((key,0) for key,spec in specs.items()
                             if key != 'manual:resolve-linkedin' and spec.source not in OFFICIAL_SOURCES|MARKET_SEARCH_SOURCES)
        else:
            positions=deque((key,offset) for key,offset in source_positions if key in specs)
        carry=deque()
        employer_downloads=Counter()
        source_ids=defaultdict(set)
        requested=visits=0
        intake_skipped=Counter()
        enrichment_remaining=16
        linkedin_remaining = LINKEDIN_RESOLUTION_LIMIT
        resolution = Counter(dict.fromkeys(('leads_examined', 'employer_lookups_attempted', 'public_requests',
                                            'cache_hits', 'cooldown_deferred', 'budget_deferred',
                                            'exact_postings_resolved', 'complete_descriptions_retrieved'), 0))

        def skip(job):
            ids=identity_aliases(job)
            if ids & aliases:
                intake_skipped['Duplicate source observations']+=1
                return True
            if employer_counts[normalize(job.company)]>=DISCOVERY_EMPLOYER_LIMIT:
                intake_skipped['Employer screening cap']+=1
                return True
            signature=db.screening_signature(job)
            if job.source != 'manual' and not job.provenance.get('linkedin_job_id') and not job.provenance.get('applicant_import') and any(known.get(alias)==signature for alias in ids):
                intake_skipped['Previously screened unchanged']+=1
                return True
            return False

        def prioritize(title, identifier, location=''):
            title=normalize(title)
            direct=any(term.casefold() in title for term in prefs.target_titles)
            data=any(word in title for word in ('data','automation','integration','analytics','etl','python','sql','pipeline'))
            related=any(word in title for word in ('engineer','developer','platform','backend'))
            senior=bool(re.search(r'\b(?:principal|director|manager|vice president|head of)\b',title))
            geo=preparation_location_rank(SimpleNamespace(location=location,locations=[],location_details=[],company='',
                countries=[],workplace='Unknown',remote_scope='Unknown'),prefs,profile.location)
            return (clearly_unrelated_title(title) if prefs.career_focus=='engineering_transition' else False,
                    not direct,not data,geo,senior,not related,identifier)

        def enrich(job):
            nonlocal enrichment_remaining
            if not enrichment_remaining or job.source=='nyc':
                return job
            from .posting_review import MANUAL_VERIFIED, posting_verification
            if posting_verification(job,{}) == MANUAL_VERIFIED and job.source=='himalayas':
                return job
            if job.description_quality=='full':
                lead=evaluate(job,profile,facts,prefs,eligibility_answers=answers)
                if not automatically_eligible(lead):
                    return job
            enrichment_remaining-=1
            if since:
                from .job_search import official_identity, verification_failure
                if not official_identity(job.provenance.get('official_hint', '')):
                    return verification_failure(job, 'no exact employer posting; use Add Job to confirm the official listing')
            return source.resolve_market_job(job,profile.search_preferences.sources)

        def resolve_linkedin(job):
            nonlocal linkedin_remaining
            resolution['leads_examined'] += 1
            if job.description_quality == 'full':
                resolution['verified_snapshot_reused'] += 1
                return job
            elif not resolver or not retry_due(job, datetime.now(timezone.utc)):
                disposition = 'cooldown_deferred' if resolver else 'resolver_unavailable'
            elif not linkedin_remaining:
                disposition = 'budget_deferred'
            else:
                linkedin_remaining -= 1
                disposition = 'employer_lookups_attempted'
                emit('Resolving employer posting for '+job.company+' — '+job.title, 'Resolving employer posting', job=job,step='posting')
                job = resolver.resolve(job, profile.search_preferences.sources)
                resolution['public_requests'] += int(job.provenance.get('official_verification_requests', '0'))
                resolution['cache_hits'] += int(job.provenance.get('official_verification_cache_hits', '0'))
            resolution[disposition] += 1
            return job.model_copy(update={'provenance': {**job.provenance, 'resolution_disposition': disposition}})

        while positions and counts['discovered']<batch_limit and requested<batch_limit and visits<SOURCE_VISITS_PER_BATCH:
            if not checkpoint():break
            key,offset=positions.popleft()
            spec=specs[key]
            company=normalize(spec.company)
            direct=spec.source in OFFICIAL_SOURCES
            saved_linkedin = spec.source == 'manual' and spec.board == 'resolve-linkedin'
            available=DISCOVERY_EMPLOYER_LIMIT-max(employer_counts[company],employer_downloads[company]) if direct else batch_limit if spec.source=='job_alert' or saved_linkedin else DISCOVERY_EMPLOYER_LIMIT
            if available<=0:
                carry.append((key,offset))
                continue
            fixed_new_page=spec.source=='himalayas' and spec.category=='full-time' and offset % 20==0
            if fixed_new_page and batch_limit-requested<20:
                if batch_limit>=20:carry.append((key,offset))
                continue
            slice_limit={'jobicy':20,'remotive':12,'himalayas':8,'nyc':8,'job_alert':batch_limit}.get(spec.source,batch_limit if saved_linkedin else SOURCE_SLICE)
            source_limit = batch_limit if spec.source == 'job_alert' or saved_linkedin else SOURCE_POSTINGS_PER_SEARCH
            limit=min(slice_limit,available,batch_limit-requested,batch_limit-counts['discovered'],
                      source_limit-offset)
            if offset==0:
                limit=min(limit,max(1,batch_limit-requested-len(positions)))
            board=key if offset==0 else f'{key}#{offset}'
            cached=db.discovery_fetch(batch_id,board)
            if cached and cached['result_json'] and not cached['error']:
                result=FetchResult.model_validate_json(cached['result_json'])
                emit('Resuming saved public-source snapshot: '+spec.company,'Discovering jobs',source_name=spec.source)
            else:
                emit('Checking availability for '+spec.company,'Checking sources',source_name=spec.source)
                try:
                    result=source.fetch_slice(spec,offset,limit,prioritize) if bounded else source.fetch(spec)
                    if (spec.source in MARKET_SEARCH_SOURCES and not (spec.source == 'job_alert' and spec.board == 'linkedin')
                            and hasattr(source,'resolve_market_job')):
                        result=result.model_copy(update={'jobs':[enrich(job) for job in result.jobs]})
                    db.save_discovery_fetch(batch_id,board,result.model_dump_json())
                except InterruptedError:stopping=True;break
                except Exception as error:
                    visits+=1
                    known_error=isinstance(error,DiscoveryError)
                    adapter=getattr(source,'adapters',{}).get(spec.source)
                    diagnostic=FetchResult(jobs=[],raw_count=0,endpoint='',
                        status=error.kind if known_error else 'source fetch failed',
                        http_status=error.status if known_error else None,
                        retry_at=error.retry_at if known_error else None,
                        endpoint_label=error.endpoint_label if known_error else '',
                        network_requests=getattr(adapter,'network_requests',0),cache_hits=getattr(adapter,'cache_hits',0))
                    detail=diagnostic.status+(f' (HTTP {diagnostic.http_status})' if diagnostic.http_status else '')
                    db.save_discovery_fetch(batch_id,board,diagnostic.model_dump_json(),error=detail);failed.append(key)
                    emit(spec.company+': source unavailable; continuing.','Discovering jobs',source_name=spec.source);continue
            if not result.status:
                result=result.model_copy(update={'status': 'cache reused' if result.cache_hits and not result.network_requests
                                                 else 'retrieved' if result.jobs else 'no matching jobs'})
            visits+=1
            if bounded:
                requested+=result.raw_count if spec.source=='himalayas' and spec.category=='full-time' else max(result.raw_count,len(result.jobs))
                if direct:employer_downloads[company]+=max(result.raw_count,len(result.jobs))
            page_ids={job.source_id for job in result.jobs}
            repeated=bool(page_ids) and page_ids<=source_ids[key]
            source_ids[key].update(page_ids)
            if repeated:
                intake_skipped['Source repeated a page']+=1
            elif (result.next_offset is not None and offset<result.next_offset<SOURCE_POSTINGS_PER_SEARCH
                  and not (market_first and direct and result.next_offset>=2*SOURCE_SLICE)):
                positions.append((key,result.next_offset))
            for warning in result.warnings:
                if warning in {'Bulk-only feed skipped in bounded discovery.','Public source is cooling down.'}:
                    intake_skipped[warning]+=1
                    emit(spec.company+': '+warning,'Discovering jobs',source_name=spec.source)
            # One source slice is ranked with complete descriptions, then screened
            # before the next network request. Synthetic sources may supply a full fixture.
            known=db.screened_postings(owner,batch_id,jobs=result.jobs) if bounded else db.screened_postings(owner,batch_id)
            before_slice=intake_skipped.copy()
            before_resolution=resolution.copy()
            ordered=retrieval_order(result.jobs,prefs,profile.location,skip=skip,skipped=intake_skipped,
                linkedin_priority=lambda job: (not (resolver and _company_key(job.company) in resolver.registry),
                    prioritize(job.title, job.source_id, job.location)[3], 0, 0, 0))
            source_allowance=limit if bounded else max(1,batch_limit-counts['discovered']-len(positions))
            retained_count=0
            for raw_job in islice(ordered,source_allowance):
                if (counts['discovered']>=batch_limit or not checkpoint()):break
                job = resolve_linkedin(raw_job) if raw_job.provenance.get('linkedin_job_id') else raw_job
                try:
                    jid,observation_id=db.ingest_discovered(batch_id,owner,job)
                except ValueError as error:
                    if job is raw_job or job.provenance.get('official_verification') != FOUND or not str(error).startswith('Conflicting verified position identities'):
                        raise
                    job = raw_job.model_copy(update={'provenance': {**raw_job.provenance,
                        'official_verification': DESTINATION_UNRESOLVED,
                        'official_verification_reason': 'An existing application identity needs reconciliation.',
                        'official_verification_version': RESOLVER_VERSION,
                        'official_verification_checked_at': job.provenance['official_verification_checked_at'],
                        'official_verification_requests': job.provenance['official_verification_requests'],
                        'official_verification_cache_hits': job.provenance['official_verification_cache_hits'],
                        'resolution_disposition': job.provenance['resolution_disposition'],
                        'official_verification_retry_at': (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat()}})
                    jid,observation_id=db.ingest_discovered(batch_id,owner,job)
                if (raw_job.description_quality != 'full'
                        and job.provenance.get('resolution_disposition') == 'employer_lookups_attempted'):
                    resolution['exact_postings_resolved'] += job.provenance.get('official_verification') == FOUND
                    resolution['complete_descriptions_retrieved'] += job.description_quality == 'full'
                if jid in seen:continue
                seen.add(jid);counts['discovered']=len(seen)
                retained_count+=1
                aliases.update(identity_aliases(job))
                employer_counts[normalize(job.company)]+=1
                screen({'job_id':jid,'observation_id':observation_id,'payload_json':job.model_dump_json(),'qualification_json':None})
            slice_intake=dict(intake_skipped-before_slice)
            slice_intake.update({'LinkedIn ' + key.replace('_', ' '): count for key, count in (resolution-before_resolution).items()})
            slice_intake['retained']=retained_count+result.intake.get('retained',0)
            for reason, count in result.intake.items():
                if reason!='retained':slice_intake[reason]=max(count,slice_intake.get(reason,0))
            db.save_discovery_fetch(batch_id,board,result.model_copy(update={'intake':slice_intake}).model_dump_json())
            if spec.source == 'job_alert' and checkpoint():
                if adapter := getattr(source,'adapters',{}).get('job_alert'):
                    adapter.commit(key)
        for reason,count in intake_skipped.items():
            skip_reasons[reason]=skip_reasons.get(reason,0)+count
        emit(f'Source screening retained {counts["discovered"]} jobs; skipped {intake_skipped["Duplicate source observations"]} duplicate observations.',
             'Screening candidates',completed=counts['screened'],total=counts['discovered'])
        selected=publish()
        discovery_complete=True;finished.set();wake.set()
        emit('Discovery complete — preparing applications' if check_forms else 'Discovery complete.','Discovery complete — preparing applications' if check_forms else 'Search complete',completed=counts['screened'],total=counts['discovered'])
        if prep_thread:
            # Provider/browser operations have their own bounded timeouts. Do
            # not claim a stopped worker while it is still writing documents.
            while prep_thread.is_alive():prep_thread.join(.1)
        stopped=stopping or not checkpoint()
        coordinator_error=prep_result.get('coordinator_error')
        final_status = ('STOPPED' if stopping else 'PAUSED') if stopped else 'FAILED' if failed or coordinator_error else 'COMPLETED'
        db.finish_discovery(batch_id,engine._worker_id,final_status,
            'PREPARATION_COORDINATOR_FAILED: '+coordinator_error if coordinator_error else
            'Partial discovery; failed public sources: '+', '.join(failed) if failed else None)
        summary=db.discovery_summary(batch_id,owner)
        if resolution['leads_examined']:
            summary['posting_resolution'] = dict(resolution)
        summary['remaining_sources']=[] if stopped or coordinator_error else [*positions,*carry]
        if check_forms:summary['form_checks']=prep_result
        emit('Search saved for resuming.' if final_status=='PAUSED' else 'Search stopped at a safe checkpoint.' if stopped else 'Preparation coordinator unavailable; saved work retained.' if coordinator_error else 'Discovery work chunk finished.',
            'Stopped' if stopped else 'Preparation unavailable' if coordinator_error else 'Search complete',completed=counts['screened'],total=counts['discovered'])
        return summary
    except Exception as error:
        stopping=True;finished.set();wake.set()
        if prep_thread:
            while prep_thread.is_alive():prep_thread.join(.1)
        db.finish_discovery(batch_id,engine._worker_id,'FAILED',type(error).__name__+': discovery failed')
        raise
    finally:
        with engine._lock:engine._discovery_active.discard(batch_id)
