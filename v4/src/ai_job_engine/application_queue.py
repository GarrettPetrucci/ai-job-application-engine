"""Small operational notes over existing jobs/ledgers; never a submission state."""
from collections import Counter
from datetime import datetime, timezone, timedelta
from pathlib import Path
import hashlib,json,sqlite3
from .models import DiscoveredJob, Qualification


DISCOVERY_REVIEW_REASON='Required experience needs review; no qualifications were invented.'
FORM_CAPACITY = object()


def discovery_candidate(source):
    """A saved discovery decision is not an application error or a new application."""
    from .qualification import automatically_eligible
    from .qualification_policy import match_category
    job=json.loads(source['payload_json']);q=json.loads(source['qualification_json'] or '{}')
    assessed=Qualification.model_validate(q) if q else None
    eligible=bool(assessed and automatically_eligible(assessed))
    status='Skipped' if q.get('outcome')=='Rejected' or q.get('career_status')=='Excluded' else 'Ranked' if eligible else 'Deferred'
    return dict(application_id='job:'+source['job_id'],job_id=source['job_id'],candidate=True,
        discovery_batch_created_at=source['discovery_batch_created_at'],
        discovery_only=True,status=status,company=job['company'],title=job['title'],
        location=job.get('location',''),salary=job.get('salary',''),url=job.get('apply_url') or job['job_url'],
        official_url=job['job_url'],session_available=False,can_reprepare=False,
        queued_documents=source.get('queue_status')=='QUEUED' and source.get('queue_batch_id')==source.get('batch_id'),
        listing_id=job.get('provenance',{}).get('linkedin_job_id',''),
        missing=[],discovery_reasons=q.get('unverified',[])+q.get('reasons',[]),
        review_only=not eligible,source_url=job.get('provenance',{}).get('discovery_url',''),
        source_name=job.get('provenance',{}).get('discovery_source',''),**_describe_assessment(q),result='Not submitted')


def _match_details(conn, owner, *, application_id='', job_id='', run_id=None):
    """Read an application's preparation-time assessment, never today's guess."""
    from .qualification_policy import match_category
    assessment={}
    if application_id:
        app=conn.execute('SELECT * FROM applications WHERE id=? AND applicant_id=?',(application_id,owner)).fetchone()
        if not app:return {'match_category':'Unclassified','match_explanation':'No saved match assessment.'}
        job_id=app['job_id']
        if run_id is None:
            confirmed=conn.execute('SELECT document_run_id FROM confirmed_submissions WHERE application_id=?',(application_id,)).fetchone()
            if confirmed and not confirmed['document_run_id']:
                return {'match_category':'Unclassified','match_explanation':'Confirmed application has no bound preparation-time assessment.'}
            run_id=confirmed['document_run_id'] if confirmed else app['latest_run_id']
        run=conn.execute('SELECT * FROM runs WHERE id=? AND application_id=?',(run_id,application_id)).fetchone() if run_id else None
        if run:
            config=json.loads(run['configuration_json'])
            assessment=config.get('preparation_context',{}).get('qualification') or {}
            observation=config.get('source_observation_id')
            if not assessment and observation:
                row=conn.execute('''SELECT b.qualification_json FROM batch_jobs b
                    JOIN discovery_batches d ON d.id=b.batch_id WHERE d.applicant_id=?
                    AND b.job_id=? AND b.observation_id=? AND d.created_at<=?
                    AND b.qualification_json IS NOT NULL ORDER BY d.created_at DESC,d.id DESC LIMIT 1''',
                    (owner,job_id,observation,run['started_at'])).fetchone()
                if row:assessment=json.loads(row[0])
    elif job_id:
        row=conn.execute('''SELECT b.qualification_json FROM batch_jobs b JOIN discovery_batches d ON d.id=b.batch_id
            WHERE d.applicant_id=? AND b.job_id=? AND b.qualification_json IS NOT NULL
            ORDER BY d.created_at DESC,d.id DESC LIMIT 1''',(owner,job_id)).fetchone()
        if row:assessment=json.loads(row[0])
    return _describe_assessment(assessment)


def _describe_assessment(assessment):
    from .qualification_policy import match_category
    category=match_category(assessment)
    if not assessment:return {'match_category':category,'match_explanation':'No saved match assessment; classification remains unknown.'}
    parts=[]
    if assessment.get('matched_skills'):parts.append('Supported: '+', '.join(assessment['matched_skills'][:5]))
    gaps=(assessment.get('unknown_skills',[]) if 'unknown_skills' in assessment else
          [skill for skill in assessment.get('missing_skills',[]) if skill not in assessment.get('confirmed_gaps',[])])
    if gaps:parts.append('Not established: '+', '.join(gaps[:5]))
    if assessment.get('confirmed_gaps'):parts.append('Confirmed gaps: '+', '.join(assessment['confirmed_gaps'][:4]))
    reasons=assessment.get('reasons',[])
    material=[reason for reason in reasons if reason.startswith(('Role-specific years requirement',
        'General analytics tenure is shorter','Only personal-project evidence'))]
    parts.extend([*material[:2],*assessment.get('unverified',[])[:2],*reasons[:1]])
    return {'match_category':category,'match_explanation':'; '.join(parts)[:450] or 'Saved assessment: '+str(assessment.get('outcome','Unclassified'))}


def application_statistics(engine, owner, *, clock=None):
    """Count unique confirmed ledger records; queue state is never evidence."""
    current=(clock or (lambda:datetime.now().astimezone()))()
    if current.tzinfo is None:raise ValueError('Statistics clock must include its timezone.')
    result={'today':0,'last_7_days':0,'all_time':0,
        'by_category':{'Strong Match':0,'Growth Opportunity':0,'Reach':0,'Super Reach':0},'unclassified':0}
    with engine.db.connect() as conn:
        rows=conn.execute('''SELECT s.* FROM confirmed_submissions s JOIN applications a ON a.id=s.application_id
            LEFT JOIN supervised_submission_attempts t ON t.application_id=a.id
            WHERE a.applicant_id=? AND (t.id IS NULL OR t.state='CONFIRMED' OR EXISTS(SELECT 1 FROM submission_receipts x
                WHERE x.application_id=a.id AND x.relation='later_submission'))''',(owner,)).fetchall()
        for row in rows:
            try:submitted=datetime.fromisoformat(row['submitted_at'].replace('Z','+00:00'))
            except (ValueError,TypeError):continue
            if submitted.tzinfo is None or submitted>current:continue
            result['all_time']+=1
            # OS-local conversion uses the historical DST offset for that date.
            # An injected clock may deliberately provide a different test zone.
            day=submitted.astimezone(current.tzinfo if clock is not None else None).date()
            result['today']+=int(day==current.date())
            result['last_7_days']+=int(current.date()-timedelta(days=6)<=day<=current.date())
            category=_match_details(conn,owner,application_id=row['application_id'],run_id=row['document_run_id'])['match_category']
            if category in result['by_category']:result['by_category'][category]+=1
            else:result['unclassified']+=1
    return result


def note_for(engine,owner,job_id):
    return next((x for x in engine.db.queue_notes(owner) if x['job_id']==job_id),None)


def protected_preparation_jobs(engine, owner):
    """Snapshot duplicate blocks for queue projections; workers still recheck before opening forms."""
    statuses, historical = submission_protection(engine, owner)
    return set(statuses), set(historical)


def submission_protection(engine, owner, *, recovery_session_id=''):
    """Return exact job IDs and registered historical posting URLs with submission evidence."""
    from .discovery import canonical_url
    from .job_intake import listing_identity
    from .posting_review import possible_submitted_copies, reviewed_application_links

    historical = {}
    for row in history_rows(engine, owner):
        if row.get('url'):
            try:
                historical[canonical_url(row['url'], allow_http=True)] = (
                    'Applied' if row.get('receipt') else 'Protected submission')
            except ValueError:
                continue
    with engine.db.connect() as conn:
        rows = conn.execute('''SELECT a.job_id,j.url,s.application_id confirmed,t.state attempt,
            json_extract(o.payload_json,'$.provenance.discovery_url') AS verified_source_url,
            json_extract(o.payload_json,'$.provenance.official_verification') AS posting_verification,
            (json_extract(n.details_json,'$.submission_report.application_id')=a.id OR
                json_extract(n.details_json,'$.confirmation_review.prepared_scope.document_run_id')=a.latest_run_id) AS reported,
            EXISTS (SELECT 1 FROM employer_sessions e WHERE e.application_id=a.id AND e.id<>?
                AND json_extract(e.details_json,'$.startup_recovery.submission_uncertain')=1) AS uncertain,
                later.application_id IS NOT NULL AS resubmitted
            FROM applications a JOIN jobs j ON j.id=a.job_id
            LEFT JOIN confirmed_submissions s ON s.application_id=a.id
            LEFT JOIN (SELECT DISTINCT application_id FROM submission_receipts WHERE relation='later_submission') later
                ON later.application_id=a.id
            LEFT JOIN supervised_submission_attempts t ON t.application_id=a.id
            LEFT JOIN runs r ON r.id=COALESCE(s.document_run_id,t.document_run_id,a.latest_run_id) AND r.application_id=a.id
            LEFT JOIN job_observations o ON o.id=json_extract(r.configuration_json,'$.source_observation_id') AND o.job_id=a.job_id
            LEFT JOIN application_queue_notes n ON n.applicant_id=a.applicant_id AND n.item_key='job:'||a.job_id
            WHERE a.applicant_id=?''', (recovery_session_id,owner)).fetchall()
    protected = {}
    canonical = dict(historical)
    for row in rows:
        if row['confirmed'] or row['attempt'] or row['uncertain'] or row['reported']:
            status = ('Applied' if row['confirmed'] and (row['attempt'] in (None, 'CONFIRMED') or row['resubmitted']) else
                      'Confirmation pending' if row['reported'] and not (row['attempt'] or row['uncertain']) else 'Protected submission')
            protected[row['job_id']] = status
            if row['posting_verification']=='Exact posting found' and (identity := listing_identity(row['verified_source_url'])):
                source_url = canonical_url(identity[1])
                historical[source_url] = status
                canonical[source_url] = status
            if row['url']:
                try:
                    canonical[canonical_url(row['url'], allow_http=True)] = status
                except ValueError:
                    continue
    for job_id, posting in reviewed_application_links(engine.db, owner, engine.workspace):
        if posting in canonical:
            protected.setdefault(job_id, canonical[posting])
    if historical:
        with engine.db.connect() as conn:
            for row in conn.execute('''SELECT job_id,substr(alias,5) AS url FROM job_identity_aliases
                WHERE ambiguous=0 AND alias LIKE 'url:%' '''):
                if row['url'] in historical:
                    protected.setdefault(row['job_id'],historical[row['url']])
    for job_id, status in possible_submitted_copies(engine.db, owner, protected).items():
        protected.setdefault(job_id, status)
    return protected, historical


def rejected_opportunity(note):
    return (note.get('not_pursuing') is True or note.get('applicant_rejected') is True
            or note.get('disposition') in {'Rejected by applicant', 'Reject opportunity'}
            or (note.get('reason') or '').startswith('Skipped unrelated '))


def prepared_linkedin_jobs(db, owner):
    """Exact alert identities already holding an applicant's completed package."""
    from collections import defaultdict
    from .job_intake import board_posting_key, listing_identity

    jobs = defaultdict(set)
    with db.connect() as conn:
        rows = conn.execute('''SELECT a.job_id,json_extract(o.payload_json,'$.provenance.discovery_url') AS source_url
            FROM applications a JOIN runs r ON r.id=a.latest_run_id AND r.application_id=a.id AND r.status='COMPLETE'
            JOIN job_observations o ON o.id=json_extract(r.configuration_json,'$.source_observation_id') AND o.job_id=a.job_id
            WHERE a.applicant_id=? AND a.status IN ('READY','NEEDS_REVIEW')
            AND (SELECT COUNT(*) FROM documents d WHERE d.run_id=r.id AND d.kind IN ('resume','cover_letter'))=2''',(owner,))
        for row in rows:
            if (identity := listing_identity(row['source_url'])) and identity[0]=='linkedin':
                jobs[board_posting_key(identity).split(':',1)[1]].add(row['job_id'])
    return jobs


def preparation_funnel(engine, owner, batch, summary, jobs, *, decisions=None):
    """Project saved milestones for this discovery batch, including after restart."""
    result = dict(discovered=summary.get('discovered', 0), screened=summary.get('processed', 0),
                  retrieved=summary.get('raw_postings',0),
                  eligible=0, matches={'Strong': 0, 'Target': 0, 'Reach': 0, 'Super Reach': 0}, queued=0,
                  documents=0, forms=0, deferred=0, reasons={},direct_routes=0,manual_routes=0,failed=0)
    reasons = Counter()
    if batch:
        from .posting_review import MANUAL_VERIFIED, VERIFIED, posting_verification
        for row, _, _, decision in (preparation_decisions(engine, owner, batch, jobs) if decisions is None else decisions):
            if decision['eligible']:
                result['eligible'] += 1
                fit = decision['fit']
                result['matches'][fit] = result['matches'].get(fit, 0) + 1
                if not decision['duplicate'] and not decision['archived'] and not decision['rejected']:
                    status=posting_verification(decision['effective_job'],decision['review'])
                    result['direct_routes'] += status==VERIFIED
                    result['manual_routes'] += status==MANUAL_VERIFIED
            result['failed'] += bool(decision['latest_run_id'] and row['preparation_status']=='FAILED')
            for stage in ('queued', 'documents', 'forms'):
                result[stage] += decision[stage]
            if decision['reason']:
                reasons[decision['reason']] += 1
    result.update(deferred=sum(reasons.values()), reasons=dict(reasons.most_common()))
    return result


def preparation_decisions(engine, owner, batch, jobs, *, protection=None):
    """Read-only projection shared by the dashboard funnel and Search Results."""
    from .discovery import canonical_url
    from .qualification import automatically_eligible, document_preparation_hold, preparation_hold_reason
    from .qualification_policy import FIT_LABELS, VERSION, fit_outcome

    db = engine.db
    prefs = db.profile(owner).search_preferences
    automatic = engine.workspace.settings().preparation_enabled and prefs.automatic_document_preparation
    notes = {row['job_id']: (row['archived'], json.loads(row['details_json'])) for row in db.queue_notes(owner)}
    protected, historical = protection if protection is not None else submission_protection(engine, owner)
    from .posting_review import PostingReviews, posting_hold, reviewed_manual_job
    reviews = PostingReviews(db, engine.workspace, owner)
    with db.connect() as conn:
        milestones = {row['job_id']: row for row in conn.execute('''SELECT a.job_id,
            MAX(CASE WHEN r.id=a.latest_run_id THEN r.id END) AS latest_run_id,
            MAX(r.status='COMPLETE' AND (SELECT COUNT(DISTINCT d.kind) FROM documents d
                WHERE d.run_id=r.id AND d.kind IN ('resume','cover_letter'))=2) AS documents,
            MAX(EXISTS (SELECT 1 FROM employer_sessions e JOIN employer_session_events v ON v.session_id=e.id
                WHERE e.document_run_id=r.id AND v.state='READY_FOR_REVIEW')) AS form
            FROM runs r JOIN applications a ON a.id=r.application_id
            WHERE a.applicant_id=? AND json_extract(r.configuration_json,'$.preparation_context.discovery_batch_id')=?
            GROUP BY a.job_id''', (owner,batch['id']))}
    active_revision = db.active_evidence(owner)['id']
    boundary = engine.workspace.operational_since()
    v3 = bool(boundary and batch['created_at'] >= boundary)
    policy = document_preparation_hold if v3 else preparation_hold_reason
    for job_id, row in jobs.items():
        outdated_evidence = row.get('qualification_revision_id', batch['revision_id']) != active_revision
        q = Qualification.model_validate_json(row['qualification_json']) if row['qualification_json'] else None
        job = DiscoveredJob.model_validate_json(row['payload_json'])
        saved = milestones.get(job_id)
        archived, info = notes.get(job_id, (False, {}))
        prior_status = protected.get(job_id) or (historical and historical.get(canonical_url(job.job_url, allow_http=True)))
        duplicate = bool(prior_status)
        review = reviews.review(row, job)
        effective_job = reviewed_manual_job(job, review)
        current_eligible = bool(q and (not policy(effective_job,q,prefs) if v3 else automatically_eligible(q)))
        historically_eligible = bool(q and q.version != VERSION and q.outcome in FIT_LABELS and not q.unverified
                                     and q.career_status == q.geography_status == q.eligibility_status == 'Eligible')
        eligible = current_eligible if v3 else current_eligible or historically_eligible
        score = q.score if q and (not v3 or (q.outcome != 'Rejected' and not any(
            reason.startswith('The posting has no scorable') for reason in q.reasons))) else None
        fit = (FIT_LABELS[fit_outcome(score)] if score is not None else 'Not Yet Assessed') if v3 else \
            {**FIT_LABELS, 'Rejected': 'Ineligible'}.get(q.outcome if q else None, 'Review')
        if v3 and not current_eligible and q and policy(effective_job,q,prefs):
            fit = 'Ineligible'
        queue = row['queue_status'] if row['queue_batch_id'] == batch['id'] and row['queue_observation_id'] == row['observation_id'] else None
        reason = ''
        if not q:
            pass
        elif duplicate:
            reason = 'Already applied or protected by submission history'
        elif archived or rejected_opportunity(info) or (info.get('manual_only') and not info.get('manual_documents')) or info.get('disposition') in {'Keep for review', 'Complete manually'}:
            reason = 'Archived or held for manual review'
        elif hold := posting_hold(job, review):
            reason = hold
        elif not current_eligible:
            reason = policy(effective_job, q, prefs)
        elif saved and saved['form']:
            pass
        elif row['preparation_status'] and not saved:
            reason = 'Existing application or document package from an earlier run'
        elif outdated_evidence and not saved:
            reason = 'Saved qualification uses an older Career Bank revision'
        else:
            reason = policy(effective_job, q, prefs)
            if not reason and not automatic:
                reason = 'Automatic preparation is disabled in Settings or applicant preferences'
            if not reason and (row['preparation_status'] in {'FAILED','NEEDS_REVIEW'} and not (saved and saved['documents'])):
                reason = 'Document or browser preparation deferred'
        yield row, job, q, dict(
            eligible=eligible, documents_first=v3, fit=fit, score=score, reason=reason, duplicate=duplicate, archived=bool(archived),
            rejected=rejected_opportunity(info), prior_status=prior_status or '', review=review,
            effective_job=effective_job,
            authorized_qualified=bool(current_eligible and automatic and not reason and not duplicate and not outdated_evidence),
            queued=bool(saved or queue in {'QUEUED', 'PREPARING', 'PREPARED', 'FAILED'}),
            documents=bool(saved and saved['documents']), forms=bool(saved and saved['form']),
            latest_run_id=saved['latest_run_id'] if saved else None,
            queue_status=queue, queue_reason=row['queue_reason'] if queue else '', note=info)


def history_rows(engine,owner):
    rows=[]
    for note in engine.db.queue_notes(owner):
        info=json.loads(note['details_json'])
        if not info.get('history_database'):continue
        path=Path(info['history_database']).resolve()
        # Registered by the user-directed cleanup, never supplied by a web page.
        if not path.is_relative_to(engine.workspace.home.parent.resolve()):continue
        try:
            with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True) as c:
                c.row_factory=sqlite3.Row
                app=c.execute('''SELECT a.*,j.company,j.title,j.url FROM applications a
                    JOIN jobs j ON j.id=a.job_id WHERE a.id=? AND a.applicant_id=?''',(info['history_application'],owner)).fetchone()
                if not app:continue
                attempt=c.execute('SELECT * FROM supervised_submission_attempts WHERE application_id=?',(app['id'],)).fetchone()
                receipt=c.execute('SELECT * FROM confirmed_submissions WHERE application_id=?',(app['id'],)).fetchone()
                status='UNKNOWN' if attempt and attempt['state']=='UNKNOWN' else 'Submitted — Confirmed' if receipt else 'Needs Attention'
                rows.append(dict(application_id=note['item_key'],job_id='',company=app['company'],title=app['title'],
                    status=status,app_status=app['status'],url=app['url'],official_url=app['url'],location='Saved history',salary='',
                    archived=True,history_database=str(path),history_application=app['id'],session_available=False,can_reprepare=False,
                    missing=['Archived history. An uncertain submission cannot be retried.'] if status=='UNKNOWN' else ['Archived history.'],
                    receipt={'receipt_id':receipt['confirmation_reference']} if receipt else None,
                    **_match_details(c,owner,application_id=app['id'])))
        except sqlite3.Error:
            rows.append(dict(application_id=note['item_key'],company=info.get('company','Saved application'),title=info.get('title',''),
                status='UNKNOWN',archived=True,session_available=False,can_reprepare=False,url=info.get('official_url',''),
                missing=['History could not be read. No preparation or retry permitted.']))
    return rows


def duplicate_reason(engine,owner,job_id,*,protection=None,recovery_session_id=''):
    with engine.db.connect() as c:
        job=c.execute('SELECT * FROM jobs WHERE id=?',(job_id,)).fetchone()
        app=c.execute('''SELECT a.id,s.application_id confirmation FROM applications a
            LEFT JOIN confirmed_submissions s ON s.application_id=a.id
            WHERE a.job_id=? AND a.applicant_id=?''',(job_id,owner)).fetchone()
        uncertain=app and c.execute('''SELECT 1 FROM employer_sessions WHERE application_id=? AND id<>?
            AND json_extract(details_json,'$.startup_recovery.submission_uncertain')=1 LIMIT 1''',(app['id'],recovery_session_id)).fetchone()
        reported=app and engine.db._report_for(c,owner,job_id)
        aliases={r[0].removeprefix('url:') for r in c.execute('''SELECT alias FROM job_identity_aliases
            WHERE job_id=? AND ambiguous=0 AND alias LIKE 'url:%' ''',(job_id,))}
    if not job:raise ValueError('Unknown job.')
    if reported:return 'The applicant reported submission. Reconciliation only; never retry.'
    if app and (app['confirmation'] or uncertain or engine.db.submission_attempt(app['id'],owner)):
        return 'A prior submission exists. Reconciliation only; never retry.'
    protected, historical = protection if protection is not None else submission_protection(engine,owner,recovery_session_id=recovery_session_id)
    if job_id in protected:
        if protected[job_id].startswith('Possible duplicate'):
            return 'The publisher listing matches a saved posting with submission evidence. Reconcile the duplicate before proceeding.'
        return 'Exact employer requisition matches a saved application with submission evidence. Reconciliation only.'
    from .discovery import canonical_url
    if job['url']:aliases.add(canonical_url(job['url'],allow_http=True))
    if aliases.intersection(historical):
        return 'A historical application already exists for this requisition. Do not duplicate or retry it.'
    return ''


def same_preparation_posting(prepared, current):
    """Allow a saved LinkedIn package to use its newly verified exact posting."""
    from .posting_review import material_details

    if material_details(prepared) == material_details(current):
        return True
    return resolved_linkedin_preparation(prepared,current)


def resolved_linkedin_preparation(prepared, current):
    from .job_intake import listing_identity
    from .manual_opportunity import official_review_destination

    original = listing_identity(prepared.job_url)
    return bool(original and prepared.source=='job_alert' and prepared.board=='linkedin'
        and prepared.description_quality!='full' and current.provenance.get('official_verification')=='Exact posting found'
        and official_review_destination(current)
        and original == listing_identity(current.provenance.get('discovery_url')))


def prepare_queued_form(engine, owner, app_id, *, browser=None, checker=None, allow_attachments=True,
                        progress=lambda _:None, retry=False, allow_open=True):
    """Open one validated automatic package on the owning browser worker."""
    from .evidence import load_facts
    from .qualification import document_preparation_hold, evaluate, preparation_hold_reason
    from .browser_recovery import may_requeue_closed
    from .manual_opportunity import himalayas_link, official_review_destination
    from .posting_review import PostingReviews, posting_hold
    db=engine.db
    with engine._browser_preparation_lock:
        if db.active_employer_session(owner):
            return None
        profile=db.profile(owner)
        settings = engine.workspace.settings()
        if not profile.search_preferences.automatic_document_preparation or not (settings.preparation_enabled and settings.automatic_form_preparation):
            return None
        app=db.application(app_id,owner)
        previous=db.latest_employer_session(app_id,owner)
        if (app['status']!='READY' or duplicate_reason(engine,owner,app['job_id'])
            or (previous and (previous['state']!='CLOSED' or not (retry or may_requeue_closed(previous))))):
            return None
        if previous:
            evidence = json.loads(previous['details_json'])
            handoff = evidence.get('human_handoff',{})
            attestation = evidence.get('startup_recovery',{}).get('applicant_non_submission',{})
            confirmed = (attestation.get('applicant_id')==owner and attestation.get('document_run_id')==app['latest_run_id'])
            if (evidence.get('manual_control_intent') or handoff.get('passive_observation')) and not confirmed:
                return None
            if evidence.get('attachments') or evidence.get('upload_attempts') or handoff.get('traffic_counts',{}).get('upload'):
                allow_attachments = False
        run=db.run(app['latest_run_id'],owner)
        config=json.loads(run['configuration_json'])
        context = config.get('preparation_context',{})
        document_first = context.get('documents_first',False)
        mode = context.get('mode')
        if mode!='automatic_preparation' and not (document_first and mode=='manual_completion'):
            return None
        note=note_for(engine,owner,app['job_id']);info=json.loads(note['details_json']) if note else {}
        since = engine.workspace.operational_since()
        if since and app['created_at'] < since:
            return None
        parked = info.get('automatic_form_parked_run')==run['id']
        if (note and note['archived'] or rejected_opportunity(info)
            or info.get('disposition') in {'Keep for review','Complete manually'}):
            return None
        def park(reason, *, category='System Issue', destination=None):
            manual = {'manual_destination':destination,'manual_only':True,'manual_documents':True} if destination else {}
            db.save_queue_note(owner,'job:'+app['job_id'],job_id=app['job_id'],details={
                'automatic_form_parked_run':run['id'],'stage':'deferred','reason':reason,'issue_category':category,**manual})
        with db.connect() as conn:
            source=conn.execute('''SELECT id,payload_json FROM job_observations WHERE job_id=?
                ORDER BY observed_at DESC,rowid DESC LIMIT 1''',(app['job_id'],)).fetchone()
            bound=conn.execute('SELECT payload_json FROM job_observations WHERE id=? AND job_id=?',
                (config.get('source_observation_id'),app['job_id'])).fetchone()
        check=info.get('form_check') or {}
        job=DiscoveredJob.model_validate_json(source['payload_json']) if source else None
        prepared=DiscoveredJob.model_validate_json(bound[0]) if bound else None
        promoted = bool(document_first and prepared and job and resolved_linkedin_preparation(prepared,job))
        if (mode=='manual_completion' and not promoted) or (info.get('manual_only') and not (parked or promoted)):
            return None
        if job and himalayas_link(job):
            return None
        if job and posting_hold(job, PostingReviews(db, engine.workspace, owner).review(
                {'job_id': app['job_id'], 'observation_id': source['id']}, job)):
            return None
        if not job or not bound or (config.get('source_observation_id')!=source['id'] and
                (not document_first or not same_preparation_posting(prepared,job))):
            park('Saved package or form check no longer matches the current posting. Documents preserved.')
            return None
        if parked and not retry and check.get('application_url')==job.apply_url:
            return None
        _,facts=load_facts(engine.workspace,db,owner)
        result=evaluate(job,profile,facts,profile.search_preferences,eligibility_answers=db.answers(owner))
        hold_reason = document_preparation_hold if document_first else preparation_hold_reason
        if hold_reason(job,result,profile.search_preferences) or (document_first and not official_review_destination(job)):
            park('Current eligibility or application priorities exclude automatic form preparation. Documents preserved.',category='Qualification')
            return None
        if document_first:
            try:
                check=check_form(engine,owner,app['job_id'],observation_id=source['id'],checker=checker,refresh=retry)
            except (ValueError,OSError):
                check={'usable':False,'reason':'The form check could not finish.'}
        if not check.get('usable') or check.get('official_url')!=job.job_url or check.get('application_url')!=job.apply_url:
            park(check.get('reason') or 'Form unavailable. Documents preserved.',
                 category=check.get('category','System Issue'),
                 destination=official_review_destination(job) if document_first else None)
            return None
        if not allow_open:
            return FORM_CAPACITY
        try:
            if parked or promoted:
                db.save_queue_note(owner,'job:'+app['job_id'],job_id=app['job_id'],details={
                    'automatic_form_parked_run':None,'automatic_form_attention':False,'stage':'preparation',
                    'reason':'','manual_destination':None,'manual_only':False,'manual_documents':False})
            row=engine.prepare_employer(app_id,owner,check.get('direct_url') or job.apply_url,
                basis='Saved official posting and verified form for this validated package.',
                browser=browser,manual_handoff=True,allow_attachments=allow_attachments,progress=progress)
        except (ValueError,OSError):
            park('Automatic form preparation stopped before browser readiness. Documents preserved.',
                 destination=official_review_destination(job) if document_first else None)
            return None
        details=json.loads(row['details_json'])
        controller=getattr(engine,'_employer',None)
        handoff=details.get('human_handoff',{})
        if (row['state'] in {'BLOCKED','INTERRUPTED','NEEDS_ATTENTION'} and controller
            and controller.session_id==row['id'] and controller.browser
            and not getattr(controller.browser,'manual_control',False)
            and not handoff.get('observer_active') and not handoff.get('passive_observation')
            and not any(details.get(key) for key in ('fields','attachments','upload_attempts'))
            and not db.submission_attempt(app_id,owner)):
            # Only newly opened, untouched automated sessions can relinquish
            # the lane. Preserve all sessions holding applicant or upload state.
            if row['state']=='NEEDS_ATTENTION' or handoff.get('challenge_type','NONE')!='NONE':
                reasons=[q['label'] for q in details.get('questions',[]) if q.get('required') and q.get('attention_kind')!='engineering']
                db.save_queue_note(owner,'job:'+app['job_id'],job_id=app['job_id'],details={
                    'automatic_form_parked_run':run['id'],'automatic_form_attention':True,'stage':'preparation',
                    'reason':row['step']+(' '+', '.join(reasons) if reasons else '')})
            else:
                park(row['step']+'. Documents preserved.',category=details.get('automation_status') or 'System Issue')
            return engine.close_employer(owner)
        return row


def decorate(engine,owner,rows):
    rows=[dict(r) for r in rows];notes=engine.db.queue_notes(owner);by_job={r.get('job_id'):r for r in rows if r.get('job_id')}
    with engine.db.connect() as conn:
        document_apps={r[0] for r in conn.execute('''SELECT DISTINCT a.id FROM applications a
            JOIN documents d ON d.run_id=a.latest_run_id WHERE a.applicant_id=?''',(owner,))}
    for note in notes:
        if not note['job_id']:continue
        info=json.loads(note['details_json']);check=info.get('form_check',{})
        row=by_job.get(note['job_id'])
        if row is None:
            with engine.db.connect() as c:
                source=c.execute('''SELECT o.payload_json,b.qualification_json,d.created_at AS discovery_batch_created_at
                    FROM batch_jobs b
                    JOIN discovery_batches d ON d.id=b.batch_id JOIN job_observations o ON o.id=b.observation_id
                    WHERE b.job_id=? AND d.applicant_id=?
                    ORDER BY d.created_at DESC,d.rowid DESC LIMIT 1''',(note['job_id'],owner)).fetchone()
            if not source:continue
            job=json.loads(source['payload_json'])
            row=discovery_candidate(dict(source,job_id=note['job_id']))
            row['match']='Review the saved job and its requirements.'
            rows.append(row)
        row.update(archived=bool(note['archived']),queue_note=info)
        if row.get('candidate'):
            row['discovery_only']=True
            if row['status']=='Needs Attention' and not row.get('application_issue'):
                row['status']='Deferred' if row.get('review_only') else 'Ranked'
        if info.get('official_url'):row['official_url']=info['official_url']
        if check:
            row.update(form_check=check,issue_category=check.get('category',''),last_checked=check.get('checked_at',''))
            from .form_feasibility import FEASIBILITY_VERSION
            obsolete_blank=(row.get('candidate') and check.get('feasibility_version')!=FEASIBILITY_VERSION
                and check.get('category')=='Website Issue' and check.get('reason','').startswith((
                    'No usable application form appeared.','Application page is unavailable;')))
            if check.get('category')=='Posting Closed' and row.get('candidate'):
                row.update(status='Skipped',website_issue=False,discovery_only=True)
            if obsolete_blank:
                row.update(status='Deferred',website_issue=False,discovery_only=True,form_check_pending=True)
            elif (not check.get('usable') and check.get('category') in {'Website Issue','System Issue'}
                  and info.get('stage')=='deferred' and row['status'] not in {'UNKNOWN','Submitted — Confirmed','PARTIALLY_PREPARED_FOR_REVIEW'}):
                row.update(status='Deferred',website_issue=False,discovery_only=bool(row.get('candidate')))
            elif not check.get('usable') and check.get('category')=='Unsupported Application' and row['status'] not in {'UNKNOWN','Submitted — Confirmed','Skipped','PARTIALLY_PREPARED_FOR_REVIEW'}:
                row.update(status='Unsupported Automation',website_issue=False,missing=[check['reason']],can_reprepare=False)
            elif not check.get('usable') and check.get('reason_code')=='ACCESS_RESTRICTED' and row['status'] not in {'UNKNOWN','Submitted — Confirmed','Skipped','PARTIALLY_PREPARED_FOR_REVIEW'}:
                row.update(status='Blocked — Access',website_issue=False,missing=[check['reason']],can_reprepare=False)
            elif not check.get('usable') and check.get('category') in {'Website Issue','System Issue','Browser Issue'} and row['status'] not in {'UNKNOWN','Submitted — Confirmed','Skipped','PARTIALLY_PREPARED_FOR_REVIEW'}:
                row.update(status='Deferred',website_issue=False,missing=[check['reason']],can_reprepare=False)
            elif not check.get('usable') and row['status'] not in {'UNKNOWN','Submitted — Confirmed','Skipped','PARTIALLY_PREPARED_FOR_REVIEW'}:
                row.update(status='Needs Attention',application_issue=True,discovery_only=False,website_issue=True,missing=[check['reason']],can_reprepare=False)
        if (info.get('stage')=='preparation' or str(info.get('reason','')).startswith('Document preparation is disabled in Settings.')) and row['status'] not in {'UNKNOWN','Submitted — Confirmed','PARTIALLY_PREPARED_FOR_REVIEW'}:
            row.update(status='Needs Attention',application_issue=True,discovery_only=False)
        if info.get('reason') and info['reason']!=DISCOVERY_REVIEW_REASON and row['status']!='PARTIALLY_PREPARED_FOR_REVIEW':
            row['missing']=list(dict.fromkeys([*row.get('missing',[]),info['reason']]))
        if info.get('issue_category'):row['issue_category']=info['issue_category']
        if info.get('stage')=='deferred' and row['status'] not in {'UNKNOWN','Submitted — Confirmed','PARTIALLY_PREPARED_FOR_REVIEW'}:
            # An operational failure is retained for diagnostics, not a task
            # asking the applicant to repair a writer/browser service. This
            # display state never clears a run, retry guard or immutable attempt.
            row.update(status='Deferred',website_issue=False,application_issue=False,
                       automatic_retry_blocked=not info.get('retryable',False))
        if info.get('automatic_form_attention') and row['status'] in {'Session Expired','Needs Attention'}:
            row.update(status='Needs Attention',application_issue=True,discovery_only=False)
        destination=info.get('manual_destination')
        if destination and row['status'] not in {'UNKNOWN','Submitted — Confirmed','Preparing','PARTIALLY_PREPARED_FOR_REVIEW'}:
            expires=destination.get('expires_at')
            if expires and datetime.fromisoformat(expires)<=datetime.now(timezone.utc):
                row.update(status='Deferred',deferred_reason='The saved posting has expired.',pending_form=False)
            else:
                row.update(status='Manual Completion',manual_destination=destination,pending_form=False,can_reprepare=False)
        row['documents_generated']=row['application_id'] in document_apps
        row['form_prepared']=bool(row.get('session_available') and row['status'] in {'Ready for Human Action','Human Action in Progress','PARTIALLY_PREPARED_FOR_REVIEW'})
    rows.extend(history_rows(engine,owner))
    with engine.db.connect() as conn:
        for row in rows:
            if row.get('history_database'):continue
            if row.get('candidate') and row.get('match_explanation'):continue
            app_id=row.get('application_id','')
            row.update(_match_details(conn,owner,application_id=app_id if app_id and not app_id.startswith('job:') else '',
                job_id=row.get('job_id','')))
    return rows


def check_form(engine,owner,job_id,*,checker=None,refresh=False,observation_id=None):
    from .form_feasibility import check,failure,FEASIBILITY_VERSION
    from .manual_opportunity import himalayas_link
    note=note_for(engine,owner,job_id);info=json.loads(note['details_json']) if note else {}
    if rejected_opportunity(info):return failure('The applicant deliberately rejected this posting.','Missing Information')
    if note and note['archived']:return failure('Archived application. Restore deliberately before any preparation.','Missing Information')
    duplicate=duplicate_reason(engine,owner,job_id)
    if duplicate:return failure(duplicate,'Submission Uncertain')
    if engine.db.active_employer_session(owner):raise ValueError('One employer browser is already open. Preserve or close it before another form check.')
    with engine.db.connect() as c:
        source=c.execute('''SELECT o.payload_json FROM batch_jobs b JOIN discovery_batches d ON d.id=b.batch_id
            JOIN job_observations o ON o.id=b.observation_id WHERE b.job_id=? AND d.applicant_id=?
            AND (? IS NULL OR o.id=?) ORDER BY d.created_at DESC LIMIT 1''',
            (job_id,owner,observation_id,observation_id)).fetchone()
    if not source:raise ValueError('A verified saved posting is required before checking its form.')
    job=DiscoveredJob.model_validate_json(source[0])
    if himalayas_link(job):
        return failure('Use the saved Himalayas application link for manual completion.', 'Unsupported Application')
    old=info.get('form_check')
    if (not refresh and old and not info.get('retry_requested') and old.get('platform')==job.source
        and old.get('official_url')==job.job_url and old.get('application_url')==job.apply_url):
        if not old.get('usable') and old.get('feasibility_version')==FEASIBILITY_VERSION:
            transient=old.get('category') in {'Website Issue','System Issue'}
            if not transient or datetime.fromisoformat(old['checked_at'])>datetime.now(timezone.utc)-timedelta(minutes=5):return old
        if old.get('usable') and datetime.fromisoformat(old['checked_at'])>datetime.now(timezone.utc)-timedelta(hours=1):return old
    from .models import MARKET_SEARCH_SOURCES
    if job.source in MARKET_SEARCH_SOURCES:
        result=failure('The saved lead does not identify a verified employer form.','Unsupported Application',
                       checked_at=datetime.now(timezone.utc).isoformat(),elapsed_seconds=0)
    else:result=(checker or check)(job.model_dump(mode='json'))
    result.update(feasibility_version=FEASIBILITY_VERSION,official_url=job.job_url,application_url=job.apply_url,platform=job.source,
                  documents_generated=False,form_prepared=False,submission_attempt=False)
    engine.db.save_queue_note(owner,'job:'+job_id,job_id=job_id,
        details={'official_url':job.job_url,'form_check':result,'retry_requested':False,
                 **({'form_check_history':[*(info.get('form_check_history') or []),old]} if old and old!=result else {})})
    return result


def inspect_job_url(engine,owner,row,*,opener=None):
    from .employer import safe_url
    from .discovery import canonical_url
    url=row.get('official_url') or row.get('url')
    if not url:raise ValueError('No verified exact posting link is saved.')
    safe_url(url);canonical_url(url)
    # A deliberate browser GET is not a resume/retry/authorization operation.
    if opener is None:
        import webbrowser
        opener=webbrowser.open
    return opener(url)


def disposition(engine,owner,row,action,*,reason=''):
    if action in {'Not Pursuing','Reconsider'}:
        if (row.get('candidate') or row.get('history_database') or row.get('receipt')
            or row.get('has_submission_attempt') or row['status'] in {'UNKNOWN','Submitted — Confirmed'}
            or duplicate_reason(engine,owner,row['job_id'])):
            raise ValueError('An application with submission evidence must remain protected.')
        active = engine.db.active_employer_session(owner)
        if active and active['application_id'] == row['application_id']:
            raise ValueError('Close the existing employer form and recheck it before changing this decision.')
        note = note_for(engine,owner,row['job_id'])
        previous = json.loads(note['details_json']) if note else {}
        archiving = action == 'Not Pursuing'
        if archiving and (previous.get('not_pursuing') or not row.get('review_level')):
            raise ValueError('Select an application currently ready for review.')
        if not archiving and not previous.get('not_pursuing'):
            raise ValueError('Select an application marked Not Pursuing.')
        if not isinstance(reason,str) or len(reason)>500:
            raise ValueError('Enter an optional reason of up to 500 characters.')
        decision = {'action': action,'at': datetime.now(timezone.utc).isoformat(),'reason': reason.strip()}
        engine.db.save_queue_note(owner,'job:'+row['job_id'],job_id=row['job_id'],archived=archiving,
            details={'not_pursuing':archiving,'manual_only':True,'retry_requested':False,
                     'pursuit_decisions':[*previous.get('pursuit_decisions',[]),decision]})
        return
    if row.get('queue_note',{}).get('not_pursuing'):
        raise ValueError('Choose Reconsider to restore this archived application.')
    if row.get('history_database') or row['status']=='UNKNOWN' or row.get('receipt'):
        if action not in {'Keep for review','Dismiss / archive'}:
            raise ValueError('Historical or uncertain submissions cannot be retried. Review the saved evidence.')
    if action=='Try automated preparation later':
        existing = note_for(engine, owner, row['job_id'])
        if existing and rejected_opportunity(json.loads(existing['details_json'])):
            raise ValueError('The applicant deliberately rejected this posting.')
        if duplicate_reason(engine,owner,row['job_id']):raise ValueError('UNKNOWN or previous submission; no retry permitted.')
        details={'retry_requested':True,'manual_only':False,'disposition':action,'form_check':None,'reason':'Retry requested for a later search. No request sent.'}
        archived=False
    elif action=='Complete manually':
        details={'manual_only':True,'reason':'Complete outside the managed form only after reviewing prior history. No success is recorded without confirmation evidence.'};archived=False
    elif action=='Keep for review':
        details={'manual_only':True,'reason':'Kept for your review; no automatic retry.'};archived=None
    elif action=='Dismiss / archive':details={'reason':'Archived by applicant. History and duplicate protection retained.'};archived=True
    elif action=='Restore to active':details={'manual_only':True};archived=False
    else:raise ValueError('Unknown queue action.')
    engine.db.save_queue_note(owner,row['application_id'] if row.get('history_database') else 'job:'+row['job_id'],
        job_id='' if row.get('history_database') else row['job_id'],archived=archived,details=details)


def document_paths(engine,owner,row,*,readable=True):
    if not row.get('history_database'):
        return engine.document_paths(row['application_id'],owner,readable=readable,run_id=(row.get('receipt') or {}).get('document_run_id'))
    registered=next((r for r in history_rows(engine,owner) if r['application_id']==row['application_id']),None)
    if not registered:raise ValueError('History source does not belong to this applicant.')
    path=Path(registered['history_database']);paths={}
    with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True) as c:
        for kind,relative,sha in c.execute('''SELECT d.kind,d.relative_path,d.sha256 FROM documents d
            JOIN applications a ON d.run_id=COALESCE((SELECT s.document_run_id FROM confirmed_submissions s
                WHERE s.application_id=a.id),a.latest_run_id) WHERE a.id=? AND a.applicant_id=?''',(registered['history_application'],owner)):
            item=(path.parent/relative).resolve()
            if item.is_relative_to(path.parent) and item.is_file() and hashlib.sha256(item.read_bytes()).hexdigest()==sha:paths[kind]=item
    return paths


def document_folder(engine,owner,row):
    from .application_folders import sync_package
    return sync_package(engine,owner,row)


def process_batch(engine,batch_id,owner,*,checker=None,writer=None,limit=None,progress=lambda _:None,checkpoint=lambda:True,
                  stream_event=None,stream_done=None,documents_first=False,batch_only=False):
    from .preparation_workers import process
    return process(engine,batch_id,owner,checker=checker,writer=writer,limit=limit,progress=progress,
                   checkpoint=checkpoint,stream_event=stream_event,stream_done=stream_done,
                   documents_first=documents_first,batch_only=batch_only)
