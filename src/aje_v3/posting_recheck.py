"""Explicit public metadata recheck of a single saved ATS posting."""
from datetime import datetime, timezone
import json
from urllib.request import HTTPRedirectHandler

from .offline import disabled_transport
from .database import digest
from .discovery import DiscoveryError, PublicSource
from .job_search import official_identity, official_posting
from .models import DiscoveredJob, SourceSpec
from .posting_review import PostingReviews, UNAVAILABLE, UNVERIFIED, VERIFIED, posting_text, save_posting_recheck


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _material(job):
    return (job.company, job.title, job.requisition_id, job.employer_requisition_id, job.description_quality,
            posting_text(job), job.location, sorted(job.locations), job.location_details, sorted(job.countries),
            job.workplace, job.remote_scope, job.timezone_restrictions, job.employment_type, job.salary,
            job.original_posted_at, job.expires_at)


def posting_fingerprint(job):
    return digest(json.dumps(_material(job), default=str, ensure_ascii=False, separators=(',', ':')))


def recheck_posting(db, workspace, owner, batch_id, job_id, *, transport=None,
                    clock=lambda: datetime.now(timezone.utc)):
    row = next((row for row in db.discovery_rows(batch_id, owner) if row['job_id'] == job_id), None)
    if row is None:
        raise ValueError('Saved job not found in this batch.')
    job = DiscoveredJob.model_validate_json(row['payload_json'])
    identity = official_identity(job.job_url)
    if identity == (job.source, job.board, job.source_id):
        baseline = posting_fingerprint(job)
        result = {'official_url': job.job_url}
    else:
        saved = PostingReviews(db, workspace, owner, now=clock()).review(row, job)
        identity = official_identity(saved.get('official_url'))
        baseline = saved.get('official_fingerprint')
        if not (identity and baseline and saved.get('same_requisition') is True and saved.get('manual_ready') is True):
            raise ValueError('This posting needs an exact saved employer match before public metadata can recheck it.')
        result = {key: saved[key] for key in ('official_url', 'evidence_url', 'full_time', 'manual_ready', 'same_requisition')}
        result['official_fingerprint'] = baseline
    if identity[0] not in {'greenhouse', 'lever'}:
        raise ValueError('Public metadata recheck supports exact Greenhouse and Lever postings.')
    platform, board, posting_id = identity
    source = PublicSource(transport=transport or disabled_transport, clock=clock, retries=0,
                          cache_dir=workspace.path('source_cache'))
    spec = SourceSpec(source=platform, board=board, company=job.company, posting_id=posting_id)
    try:
        current = official_posting(source, spec)
    except DiscoveryError as error:
        if error.kind == 'posting unavailable' or error.endpoint_label == 'Official posting details' and error.status in {404, 410}:
            result.update(availability='Closed', status=UNAVAILABLE)
        else:
            result.update(availability='Unknown', status=UNVERIFIED, requires_recheck=True,
                          verification_reason='Public metadata could not verify the saved employer posting.')
        result.update(code=error.kind, endpoint_label=error.endpoint_label, http_status=error.status)
        if error.retry_at:
            result['retry_at'] = error.retry_at.isoformat()
    else:
        if baseline != posting_fingerprint(current):
            result.update(availability='Changed', status=UNVERIFIED, requires_recheck=True,
                          verification_reason='Official posting details changed. Review the current requirements and terms.')
        else:
            result.update(availability='Open', status=VERIFIED)
    observed = clock()
    checked = source.observed_at or observed
    result['checked_at'] = checked.isoformat()
    return save_posting_recheck(workspace, owner, row, result, now=observed)
