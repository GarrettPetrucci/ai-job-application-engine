"""Dashboard view of validated packages and owned forms. No lifecycle writes."""
import json

from .application_queue import rejected_opportunity, same_preparation_posting, submission_protection
from .manual_opportunity import manual_destination, official_review_destination, preparation_destination
from .models import DiscoveredJob, Qualification
from .posting_review import PostingReviews, posting_hold, posting_review_status, reviewed_manual_job
from .qualification import document_preparation_hold, preparation_hold_reason


REVIEW_TOTAL = 'Ready for My Review'
REVIEW_LEVELS = ('Fully Filled', 'Partially Filled', 'Documents Ready')
LIVE_REVIEW = {'Ready for Human Action', 'PARTIALLY_PREPARED_FOR_REVIEW',
               'Human Action in Progress', 'Awaiting Verification'}


def review_rows(engine, owner, rows, *, protection=None):
    candidates = [row for row in rows if row.get('app_status') == 'READY' and not row.get('archived')
                  and not row.get('candidate') and not row.get('history_database') and not row.get('receipt')
                  and not row.get('has_submission_attempt') and not row.get('automatic_form_pending')
                  and row['status'] not in {'UNKNOWN', 'Submitted — Confirmed', 'Confirmation pending', 'Preparing', 'Skipped'}]
    if not candidates:
        return rows
    from .discovery import canonical_url

    db = engine.db
    prefs = db.profile(owner).search_preferences
    protected, historical = protection if protection is not None else submission_protection(engine, owner)
    reviews = PostingReviews(db, engine.workspace, owner)
    with db.connect() as conn:
        refreshed = db._saved_qualification_run(conn, owner)
        saved = 'LEFT JOIN saved_qualifications sq ON sq.revision_id=? AND sq.observation_id=b.observation_id' if refreshed else ''
        qualification = 'COALESCE(sq.qualification_json,b.qualification_json)' if refreshed else 'b.qualification_json'
        args = (refreshed['id'], owner) if refreshed else (owner,)
        metadata = {record['id']: record for record in conn.execute(f'''SELECT a.id,a.latest_run_id,
            r.status, r.validation_json,r.configuration_json,o.id AS observation_id,o.payload_json,
            newest.id AS current_observation_id, newest.payload_json AS current_payload,
            (SELECT {qualification} FROM batch_jobs b JOIN discovery_batches d ON d.id=b.batch_id {saved}
             WHERE b.job_id=a.job_id AND d.applicant_id=a.applicant_id AND b.qualification_json IS NOT NULL
             ORDER BY d.created_at DESC,d.id DESC LIMIT 1) AS latest_qualification
            FROM applications a JOIN runs r ON r.id=a.latest_run_id AND r.application_id=a.id
            JOIN job_observations o ON o.id=json_extract(r.configuration_json,'$.source_observation_id')
             AND o.job_id=a.job_id
            LEFT JOIN job_observations newest ON newest.id=(SELECT id FROM job_observations x
              WHERE x.job_id=a.job_id ORDER BY observed_at DESC,rowid DESC LIMIT 1)
            WHERE a.applicant_id=? AND a.status='READY' AND r.status='COMPLETE' ''', args)}

    for row in candidates:
        app_id, job_id = row['application_id'], row['job_id']
        record, note = metadata.get(app_id), row.get('queue_note', {})
        if (not record or job_id in protected or rejected_opportunity(note)
            or note.get('disposition') == 'Keep for review'):
            continue
        parked_form = note.get('automatic_form_parked_run') == record['latest_run_id']
        if note.get('stage') == 'deferred' and not parked_form:
            continue
        # An owned browser that still has work in progress or requires a
        # separate recovery must never gain a second manual application route.
        live = row.get('session_available')
        if live and (row['status'] not in LIVE_REVIEW or row.get('session_document_run_id') != record['latest_run_id']):
            continue
        if not live and row.get('session_owner_alive') and row.get('session_state') != 'CLOSED':
            continue
        try:
            job = DiscoveredJob.model_validate_json(record['payload_json'])
            observation = record['observation_id']
            check = note.get('form_check') or {}
            if (not live and check.get('category')=='Posting Closed' and check.get('official_url')==job.job_url
                    and check.get('application_url')==job.apply_url):
                row.update(display_status='Posting closed',manual_destination=None,action_kind='issue',action='Review Posting',
                           next_copy='The employer form check confirmed this posting is closed. Documents are preserved.')
                continue
            if not live and record['current_observation_id'] != observation and record['current_payload']:
                latest_posting=DiscoveredJob.model_validate_json(record['current_payload'])
                if not same_preparation_posting(job,latest_posting):
                    row.update(display_status='Posting changed', manual_destination=None, action_kind='issue',
                               action='Review Posting',
                               next_copy='The current posting differs from the version used to prepare these documents. Review the posting before reusing the package.')
                    continue
                job, observation = latest_posting, record['current_observation_id']
            if historical and canonical_url(job.job_url, allow_http=True) in historical:
                continue
            review = reviews.review({'observation_id': observation, 'job_id': job_id}, job)
            if not live and (hold_status := posting_review_status(job, review)):
                row.update(display_status=hold_status, manual_destination=None, action_kind='issue', action='Review Posting',
                           next_copy=review.get('verification_reason') or posting_hold(job, review) or hold_status,
                           posting_checked_at=review.get('checked_at'))
                continue
            if posting_hold(job, review):
                continue
            job = reviewed_manual_job(job, review)
            context = json.loads(record['configuration_json']).get('preparation_context', {})
            earned = Qualification.model_validate(context.get('qualification'))
            latest = Qualification.model_validate_json(record['latest_qualification']) if record['latest_qualification'] else earned
            # The bound manual posting review can correct employment metadata,
            # while a newer materially negative qualification remains a stop.
            documents_first = context.get('documents_first', False)
            hold_reason = document_preparation_hold if documents_first else preparation_hold_reason
            if hold_reason(job, latest, prefs):
                continue
            destination = (preparation_destination(job) if documents_first else
                           official_review_destination(job) or manual_destination(job))
            if not destination or (not documents_first and not destination.get('verified')):
                continue
            report = json.loads(record['validation_json'])
            if report.get('outcome') not in {'PASS', 'REVIEW'} or any(issue.get('severity')=='HARD_FAIL' for issue in report.get('issues', [])):
                continue
            paths = engine.document_paths(app_id, owner, readable=False, run_id=record['latest_run_id'])
            if not all(kind in paths and paths[kind].suffix.lower() == '.docx' for kind in ('resume','cover_letter')):
                continue
        except (OSError, TypeError, ValueError, KeyError):
            continue

        summary = row.get('preparation_summary') or {}
        if live and row.get('required_fields_complete') and not summary.get('remaining_required'):
            level = 'Fully Filled'
        elif live and (summary.get('verified_fields') or summary.get('verified_attachments')):
            level = 'Partially Filled'
        elif live:
            continue  # Leave the existing browser under its owning workflow.
        else:
            level = 'Documents Ready'
        if live:
            action = 'Open the existing prepared form, review the answers and finish the checklist before submitting yourself.'
            issues = row.get('missing', []) if level == 'Partially Filled' else []
        else:
            action = ('The previous browser session is closed or unavailable. Open the saved application link and attach the documents yourself.'
                      if row.get('session_state') else 'Open the saved application link, complete the form, and attach the documents yourself.')
            issues = list(row.get('missing', [])) if row.get('session_state') or parked_form else []
        if documents_first:
            if not destination.get('verified'):
                action = 'Open the original listing and verify the employer application before sending information.'
                issues.append('Official posting and application destination are unverified.')
            if context.get('tailoring') == 'role-targeted':
                issues.append('The role-targeted documents were written before the full posting was available.'
                              if job.description_quality=='full' else 'Role-targeted documents. Full posting details were unavailable.')
            if job.employment_type == 'Unknown':
                issues.append('Employment type is unknown.')
            if job.workplace == 'Unknown':
                issues.append('Work arrangement is unknown. Check location and remote eligibility.')
        row.update(review_level=level, display_status=level, review_destination=destination,
                   posting_checked_at=review.get('checked_at'),
                   review_documents=['resume','cover_letter'], current_issues=issues, next_copy=action,
                   preparation_summary=summary if live else {},
                   can_retry_form=bool(not live and row.get('form_retry_eligible')))
    return rows
