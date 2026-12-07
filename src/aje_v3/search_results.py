"""Read-only dashboard projections for saved discovery batches."""
from collections import Counter, OrderedDict
from datetime import datetime, timedelta, timezone
import json
import re
from threading import Lock
from time import monotonic

from .application_queue import duplicate_reason, preparation_decisions
from .discovery_pipeline import OFFICIAL_SOURCES
from .evidence import load_facts
from .manual_opportunity import himalayas_link, manual_destination, official_review_destination, public_link
from .posting_review import (MANUAL_VERIFIED, UNAVAILABLE, UNVERIFIED, VERIFIED, employer_link, posting_hold, posting_verification,
                             posting_review_status, review_qualification_note)
from .qualification_policy import FIT_LABELS


PAGE_SIZE = 25
HISTORY_SIZE = 16
SOURCE_NAMES = {
    'adzuna': 'Adzuna', 'ashby': 'Ashby', 'greenhouse': 'Greenhouse', 'himalayas': 'Himalayas',
    'jobicy': 'Jobicy', 'lever': 'Lever', 'nyc': 'NYC Open Data', 'remotive': 'Remotive', 'remoteok': 'Remote OK',
    'smartrecruiters': 'SmartRecruiters', 'job_alert': 'Gmail job alert', 'manual': 'Applicant import',
}
FIT_ORDER = {fit: rank for rank, fit in enumerate((*FIT_LABELS.values(), 'Review', 'Not Yet Assessed', 'Ineligible'))}
SORT_COLUMNS = {'company', 'location', 'salary', 'source', 'fit', 'readiness', 'status', 'reason'}
WORKFLOW = {'GATED': 'Held', 'QUEUED': 'Queued', 'PREPARING': 'Preparing',
            'PREPARED': 'Prepared', 'FAILED': 'Preparation failed'}


def compact_salary(value):
    if len(value) <= 90:
        return value
    amounts = re.search(r'\$\s*\d[\d,]*(?:\.\d+)?(?:\s*[kK])?'
                        r'(?:\s*(?:–|—|-|to)\s*\$?\s*\d[\d,]*(?:\.\d+)?(?:\s*[kK])?)?', value)
    return amounts[0].strip() if amounts else ''


def _page(rows, offset, size, total=None):
    total = len(rows) if total is None else total
    return {'offset': offset, 'size': size, 'total': total}


def _offset(value, total, size):
    return min(max(0, value) // size, max(0, total - 1) // size) * size


def _batch_header(batch):
    return {key: batch[key] for key in ('id', 'status', 'created_at', 'updated_at', 'error', 'mode')} if batch else None


def _destination(job, review, *, excluded=False):
    posting_status = posting_verification(job, review)
    if excluded or posting_review_status(job, review):
        return None
    if posting_status == MANUAL_VERIFIED:
        return manual_destination(job)
    if review.get('metadata_recheck') and review.get('manual_ready') and posting_status == VERIFIED:
        return official_review_destination(job)
    if route := himalayas_link(job):
        return {**(manual_destination(job) or {
            'url': route, 'verified': False,
            'label': 'Continue on Himalayas',
            'instructions': 'Use this listing’s Himalayas application flow. Sign-in and the final application method depend on the posting.',
        }), 'publisher': True, 'verified': False}
    if destination := manual_destination(job):
        return destination
    if posting_status == VERIFIED and job.source in OFFICIAL_SOURCES and (url := employer_link(job.apply_url or job.job_url)):
        return {'url': url, 'verified': True, 'label': 'Open official posting or application'}
    return None


def _current_form_check(check):
    if not check.get('usable'):
        return False
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(check['checked_at'])
    except (KeyError, TypeError, ValueError):
        return False
    return timedelta(0) <= age <= timedelta(hours=1)


def _job_row(row, job, qualification, decision):
    queue = decision['queue_status']
    reason = decision['reason']
    note = decision['note']
    check = note.get('form_check') or {}
    same_posting = check.get('official_url') == job.job_url and check.get('application_url') == job.apply_url
    review = decision['review']
    assessed = job.description_quality == 'full'
    documents_first = decision.get('documents_first', False)
    fit = decision['fit'] if assessed or (documents_first and decision['fit'] == 'Ineligible') else 'Not Yet Assessed'
    effective = decision['effective_job']
    posting_status = posting_verification(job, review)
    exclusion = (decision['prior_status'] or ('Not Pursuing' if note.get('not_pursuing') else
                 'Applicant rejected' if decision['rejected'] else
                 'Archived' if decision['archived'] else UNAVAILABLE if posting_status == UNAVAILABLE else
                 'Outside eligibility' if fit == 'Ineligible' else ''))
    # Operational notes can outlive the observation. Use a recorded reason when its scope is known.
    recorded_reason = ''
    if queue in {'GATED', 'FAILED'}:
        recorded_reason = decision['queue_reason']
    elif reason == 'Archived or held for manual review':
        recorded_reason = note.get('reason')
    elif reason.startswith('Form check:') and same_posting:
        recorded_reason = check.get('reason')
    elif reason == 'Document or browser preparation deferred' and decision['latest_run_id']:
        if note.get('automatic_form_parked_run') == decision['latest_run_id']:
            recorded_reason = note.get('reason')
    elif qualification and qualification.eligibility_issues and reason in {
        'Outside eligibility or career scope', 'Qualification or eligibility needs review'
    }:
        recorded_reason = qualification.eligibility_issues[0]
    if exclusion:
        status = exclusion
        if decision['prior_status']:
            recorded_reason = ('This publisher copy matches a posting with protected application history. Reconciliation required.'
                               if status.startswith('Possible duplicate') else
                               'This exact employer posting has a confirmed application.' if status == 'Applied' else
                               'This exact employer posting has a protected submission attempt. Review saved evidence.')
        elif exclusion == 'Not Pursuing':
            recorded_reason = note['pursuit_decisions'][-1]['reason'] or exclusion
        elif exclusion in {'Archived', 'Applicant rejected'}:
            recorded_reason = note.get('reason') or exclusion
        elif exclusion == UNAVAILABLE:
            recorded_reason = review.get('blocker') or UNAVAILABLE
    elif decision['forms']:
        status = 'Ready for Review'
    elif decision['documents']:
        status = 'Documents prepared'
    elif decision['duplicate']:
        status = 'Duplicate protected'
    elif queue:
        status = WORKFLOW[queue]
    elif not qualification:
        status = 'Awaiting screening'
    elif decision['fit'] == 'Ineligible':
        status = 'Skipped'
    else:
        status = 'Deferred' if reason else 'Screened'

    if decision['forms']:
        reason, recorded_reason = '', ''
    elif not reason and not queue and not decision['queued']:
        reason = 'No preparation decision was saved' if qualification else 'Qualification has not been saved'

    route = _destination(effective, review)
    blocker = posting_hold(job, review)
    manual_qualified = decision['authorized_qualified'] or decision['documents'] or (
        reason == 'Automatic preparation is disabled in Settings or applicant preferences')
    manual_route = manual_destination(effective)
    manual = bool(not exclusion and not blocker and decision['eligible'] and route and manual_route
                  and manual_route['verified'] and manual_qualified)
    has_fit = fit in FIT_LABELS.values()
    automatic = bool(not exclusion and not blocker and has_fit and route and route['verified'] and not route.get('publisher')
                     and decision['authorized_qualified'] and same_posting and _current_form_check(check) and not manual)
    if not exclusion:
        if blocker:
            recorded_reason = blocker
        elif manual:
            status = 'Manual Completion'
            recorded_reason = ('Review the saved documents and finish the application.' if decision['documents'] else
                'Verified manual route. Resume Preparation to create documents without opening the employer form.'
                if decision['authorized_qualified'] else 'Verified manual route. Document preparation is gated by current settings.')
        elif automatic:
            status = 'Ready for Preparation'
            recorded_reason = 'Verified supported form. Use the existing preparation workflow.'
        elif has_fit and not recorded_reason and not decision['reason'] and not queue:
            recorded_reason = 'Application form compatibility has not been verified.'
    required_gap = qualification and any(requirement.priority == 'required' and requirement.confirmed_gaps
                                         for requirement in qualification.requirements)
    insufficient = bool(required_gap or review_qualification_note(review) or
        (posting_status == VERIFIED and review.get('full_time') is True and blocker
         and any(term in blocker.casefold() for term in ('proficiency', 'experience', 'skill', 'qualificat'))))
    eligible_for_preparation = bool(not exclusion and not blocker and decision['authorized_qualified']
                                    and not decision['documents'] and not decision['forms'])
    if not exclusion and decision['documents'] and status not in {'Manual Completion','Prepared'}:
        status = 'Prepared'
    if decision['documents'] and (not exclusion or exclusion == UNAVAILABLE) and (hold := posting_review_status(job, review)):
        status = hold
    return dict(
        id=row['job_id'], company=job.company, title=job.title, location=job.location or ' / '.join(job.locations),
        salary=compact_salary(job.salary), source=job.provenance.get('discovery_source') or SOURCE_NAMES.get(job.source, job.source),
        fit=fit, score=decision.get('score') if assessed else None, status=status, reason=recorded_reason or reason,
        gate=decision['reason'], qualification_checked_at=row.get('qualification_checked_at'),
        readiness=('Historical / Excluded' if exclusion else 'Prepared' if decision['documents'] else 'Manual Completion' if manual else
                   'Automatic Preparation' if automatic else 'Eligible for Preparation' if eligible_for_preparation
                   else 'Needs Verification' if has_fit or job.source == 'job_alert' and posting_status == UNVERIFIED else 'Review'),
        excluded=bool(exclusion), manual_completion=manual, automatic_preparation=automatic,
        reviewed_blocker=blocker, posting_status=posting_status,
        qualification_status='Qualification gaps recorded' if insufficient else '',
        exclusion_status='Previously applied or excluded' if exclusion and exclusion != UNAVAILABLE else '',
        actionable=eligible_for_preparation,
        attribution_url=public_link(job.provenance.get('discovery_url') or job.job_url) if himalayas_link(job) else '',
        duplicate=decision['duplicate'],
        processed=bool(decision['duplicate'] or decision['reason']=='Existing application or document package from an earlier run'),
        manual_review=(decision['fit'] == 'Review' and bool(qualification)
                       or insufficient and not exclusion
                       or decision['reason'] == 'Archived or held for manual review'),
        deferred=bool(decision['reason'] or queue in {'GATED', 'FAILED'}),
        screened=bool(qualification and assessed), eligible=decision['eligible'] and (assessed or documents_first),
        authorized_qualified=(assessed or documents_first) and decision['authorized_qualified'] and not exclusion and not blocker,
        complete=job.description_quality == 'full', verified=posting_status in {VERIFIED, MANUAL_VERIFIED}, queued=decision['queued'],
        verified_direct=posting_status == VERIFIED, verified_manual=posting_status == MANUAL_VERIFIED,
        documents=decision['documents'], forms=decision['forms'])


def _matches_view(row, view):
    if view == 'actionable':
        return row['actionable']
    if view == 'manual':
        return row['manual_completion']
    if view == 'verification':
        return row['readiness'] == 'Needs Verification' or row['status'] in {'Posting changed', 'Needs posting verification'}
    if view == 'excluded':
        return row['excluded']
    if view == 'processed':
        return row['processed']
    if view == 'prepared':
        return row['documents']
    if view == 'queued':
        return row['queued']
    if view == 'strong-target':
        return row['fit'] in {'Strong', 'Target'}
    if view in {'strong', 'target', 'reach', 'super-reach'}:
        return row['fit'].casefold().replace(' ', '-') == view
    if view == 'deferred':
        return row['deferred']
    if view == 'review':
        return row['manual_review']
    return True


class SearchResults:
    def __init__(self, engine, owner, *, review_rows=lambda: (), stamp=None, protection=None):
        self.engine, self.owner = engine, owner
        self.db = engine.db
        self.review_rows = review_rows
        self.stamp, self.protection = stamp, protection
        self.lock = Lock()
        # Short-lived compact projections let sorting, paging and search share one ledger read.
        self.cache = OrderedDict()

    def _scope(self, history):
        boundary = self.engine.workspace.operational_since()
        return ('', boundary) if history else (boundary, '')

    def batches(self, offset, *, history=False):
        since, before = self._scope(history)
        if history and not before:
            return {'batches': [], 'page': _page([], 0, HISTORY_SIZE)}
        filters = "applicant_id=? AND created_at>=? AND (?='' OR created_at<?)"
        args = self.owner, since, before, before
        with self.db.connect() as conn:
            total = max(0, conn.execute('SELECT COUNT(*) FROM discovery_batches WHERE ' + filters,
                                        args).fetchone()[0] - 1)
            offset = _offset(offset, total, HISTORY_SIZE)
            rows = conn.execute('SELECT id,status,created_at,updated_at,error,mode FROM discovery_batches WHERE ' +
                                filters + ' ORDER BY created_at DESC,rowid DESC LIMIT ? OFFSET ?',
                                (*args, HISTORY_SIZE, 1 + offset)).fetchall()
        return {'batches': [_batch_header(row) for row in rows], 'page': _page(rows, offset, HISTORY_SIZE, total)}

    def _snapshot(self, batch, coverage=False):
        key = batch['id'], batch['updated_at'], self.stamp() if self.stamp else None
        with self.lock:
            snapshot = self.cache.get(key)
            ttl = 8 if self.stamp and batch['status'] in {'COMPLETED', 'FAILED', 'STOPPED'} else 2
            if not snapshot or monotonic() - snapshot['read_at'] >= ttl:
                raw = {row['job_id']: row for row in self.db.discovery_rows(batch['id'], self.owner)}
                decisions = list(preparation_decisions(self.engine, self.owner, batch, raw,
                                    protection=self.protection() if self.protection else None))
                rows = [_job_row(*args) for args in decisions]
                ready = {row['job_id']: row for row in self.review_rows() if row.get('review_level')}
                for row in rows:
                    if not row['excluded'] and (application := ready.get(row['id'])):
                        row.update(status=application['review_level'], readiness='Ready for My Review',
                                   reason=application['next_copy'], review_level=application['review_level'],
                                   review_destination=application['review_destination'] if application['review_level']=='Documents Ready' else None,
                                   actionable=False, automatic_preparation=False, deferred=False)
                summary = {name: sum(row[name] for row in rows) for name in
                           ('screened', 'eligible', 'authorized_qualified', 'complete', 'verified', 'verified_direct', 'verified_manual', 'queued', 'documents', 'forms',
                            'actionable', 'manual_completion', 'automatic_preparation', 'excluded')}
                summary['needs_verification'] = sum(row['readiness'] == 'Needs Verification' for row in rows)
                summary['ready_for_review'] = sum(bool(row.get('review_level')) for row in rows)
                summary['discovered'] = len(rows)
                summary['fits'] = dict(Counter(row['fit'] for row in rows if row['eligible']))
                summary['unqueued_reasons'] = dict(Counter(
                    row['reviewed_blocker'] or row['gate'] or row['reason'] or 'No preparation decision was saved'
                    for row in rows if row['eligible'] and not row['queued'] and not row['actionable']).most_common())
                # Provider snapshots for finished batches have their own update stamp.
                providers = snapshot.get('providers') if snapshot and batch['status'] in {'COMPLETED', 'FAILED', 'STOPPED'} else None
                snapshot = {'read_at': monotonic(), 'rows': rows, 'summary': summary, 'providers': providers,
                            'by_id': {row['id']: row for row in rows},
                            'details': {row['job_id']: (job, qualification, decision) for row, job, qualification, decision in decisions},
                            'revisions': {key: row.get('qualification_revision_id', batch['revision_id']) for key, row in raw.items()}}
                self.cache[key] = snapshot
            if coverage and snapshot['providers'] is None:
                diagnostics = self.db.discovery_summary(batch['id'], self.owner)['provider_diagnostics']
                snapshot['providers'] = [
                    {**row, 'provider': SOURCE_NAMES.get(row['provider'], row['provider']),
                     'duplicates': row['intake'].get('Duplicate source observations', 0) if row['intake_recorded'] else None}
                    for row in diagnostics]
            self.cache.move_to_end(key)
            while len(self.cache) > 2:
                self.cache.popitem(last=False)
            return snapshot

    def page(self, batch_id, view, query, sort, descending, offset, *, history=False):
        since, before = self._scope(history)
        batch = (self.db.discovery_batch(batch_id, self.owner) if batch_id
                 else self.db.latest_discovery_batch(self.owner, since=since, before=before))
        if (not batch or batch['created_at'] < since or
                (history and (not before or batch['created_at'] >= before))):
            return {'batch': None, 'rows': [], 'summary': {}, 'page': _page([], 0, PAGE_SIZE)}
        snapshot = self._snapshot(batch, coverage=view == 'providers')
        query = query.casefold().strip()
        if view == 'providers':
            rows = snapshot['providers']
            rows = [row for row in rows if query in ' '.join(
                (row['provider'], row['board'], row['query'], row['location'], row['category'],
                 *row['states'], *row['errors'])).casefold()]
            if sort in {'returned', 'retained', 'duplicates', 'requests', 'error_count', 'retry_at'}:
                rows = sorted(rows, key=lambda row: (row[sort] or ('' if sort == 'retry_at' else 0)), reverse=descending)
            elif sort in {'provider', 'outcome'}:
                field = 'states' if sort == 'outcome' else 'provider'
                rows = sorted(rows, key=lambda row: row[field], reverse=descending)
        else:
            rows = [row for row in snapshot['rows'] if _matches_view(row, view) and query in ' '.join(
                row[field] for field in ('company', 'title', 'location', 'salary', 'source', 'fit', 'readiness', 'status', 'reason')).casefold()]
            sort = sort if sort in SORT_COLUMNS else 'fit'
            if sort == 'fit':
                key = lambda row: (FIT_ORDER[row['fit']], row['company'].casefold(), row['title'].casefold())
            elif sort == 'company':
                key = lambda row: (row['company'].casefold(), row['title'].casefold())
            else:
                key = lambda row: row[sort].casefold()
            rows.sort(key=key, reverse=descending)
        offset = _offset(offset, len(rows), PAGE_SIZE)
        return {'batch': _batch_header(batch), 'rows': rows[offset:offset + PAGE_SIZE],
                'summary': snapshot['summary'], 'page': _page(rows, offset, PAGE_SIZE)}

    def detail(self, batch_id, job_id, *, evidence_mode='full'):
        batch = self.db.discovery_batch(batch_id, self.owner)
        snapshot = self._snapshot(batch)
        row = snapshot['by_id'].get(job_id)
        if row is None:
            raise ValueError('Saved job not found in this batch.')
        job, qualification, decision = snapshot['details'][job_id]
        review = decision['review']
        fact_ids = {key for requirement in qualification.requirements for key in requirement.fact_ids} if qualification else set()
        evidence, evidence_unavailable = [], False
        if fact_ids:
            try:
                revision = snapshot['revisions'][job_id]
                if revision not in snapshot.setdefault('facts', {}):
                    _, facts = load_facts(self.engine.workspace, self.db, self.owner, revision)
                    snapshot['facts'][revision] = facts
                facts = snapshot['facts'][revision]
                fields = {'id', 'employer', 'project', 'personal', 'status'}
                if evidence_mode != 'summary':
                    fields.add('text')
                evidence = [fact.model_dump(include=fields)
                            for fact in facts if fact.id in fact_ids]
                evidence_unavailable = len(evidence) != len(fact_ids)
            except (OSError, ValueError):
                evidence_unavailable = True
        if evidence_mode == 'only':
            return {'evidence': evidence, 'evidence_unavailable': evidence_unavailable}
        with self.db.connect() as conn:
            observation = conn.execute('''SELECT b.qualification_json historical_qualification,
                a.id application_id,a.status application_status,s.status confirmation,t.state attempt_state
                FROM batch_jobs b
                LEFT JOIN applications a ON a.applicant_id=? AND a.job_id=b.job_id
                LEFT JOIN confirmed_submissions s ON s.application_id=a.id
                LEFT JOIN supervised_submission_attempts t ON t.application_id=a.id
                WHERE b.batch_id=? AND b.job_id=?''', (self.owner, batch_id, job_id)).fetchone()
        if observation is None:
            raise ValueError('Saved job not found in this batch.')
        original = (json.loads(observation['historical_qualification'])
                    if row.get('qualification_checked_at') and observation['historical_qualification'] else {})
        return {**row, 'description': job.description, 'description_quality': job.description_quality,
                'qualification': qualification.model_dump() if qualification and job.description_quality == 'full' else None,
                'original_assessment': {key: original[key] for key in ('outcome','score','version')
                                        if key in original and job.description_quality == 'full'},
                'evidence': evidence, 'evidence_unavailable': evidence_unavailable,
                'destination': (row.get('review_destination') if row.get('review_level') else
                                _destination(decision['effective_job'], review, excluded=row['excluded'])),
                'verification': {name: review[name] for name in
                                 ('availability', 'full_time', 'employment', 'checked_at', 'route', 'salary_note', 'finding',
                                  'reused_from', 'verification_reason', 'code', 'endpoint_label', 'http_status', 'retry_at')
                                 if name in review},
                'provider_verification': {field.removeprefix('official_verification').lstrip('_') or 'status': value
                                          for field, value in job.provenance.items()
                                          if field.startswith('official_verification')},
                'employer_reference': employer_link(review.get('official_url')) if row['verified'] else '',
                'verification_reference': public_link(review.get('evidence_url')),
                'source_url': public_link(job.provenance.get('discovery_url') or job.job_url),
                'application': {name: observation[name] for name in
                                ('application_id', 'application_status', 'confirmation', 'attempt_state')},
                'duplicate_reason': duplicate_reason(self.engine, self.owner, job_id,
                                                      protection=self.protection() if self.protection else None)}
