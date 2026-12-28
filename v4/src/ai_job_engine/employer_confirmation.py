"""Record an applicant-witnessed confirmation against an existing manual attempt."""
from hashlib import sha256
import json
from pathlib import Path
import re
import struct
from uuid import uuid4

from .database import now
from .documents import export_excel
from .greenhouse_submission import supported_posting
from .lever_submission import posting as lever_posting


def confirmation_routes(url, company, title):
    greenhouse = supported_posting(url, company, title)
    if greenhouse:
        return 'greenhouse', greenhouse['requisition'], greenhouse['post'], greenhouse['confirmation']
    lever = lever_posting(url if url.endswith('/apply') else url + '/apply')
    if lever:
        return 'lever', lever['requisition'], lever['post_url'], lever['confirmation_url']
    return None


def _acknowledgments(workspace, attempt_id, provider, requisition, post_url, expected_count):
    directory = workspace.path('submission-receipts', 'acknowledgments')
    stages = {}
    for path in directory.glob(attempt_id + '.*.json'):
        match = re.fullmatch(re.escape(attempt_id) + r'\.manual-([1-9][0-9]?)\.json', path.name)
        if not match or path.stat().st_size > 16_384:
            raise ValueError('Saved responses are incomplete or do not identify one manual attempt.')
        raw = path.read_bytes()
        try:
            ack = json.loads(raw)
        except (ValueError, UnicodeError):
            raise ValueError('A saved employer response could not be read.') from None
        if not isinstance(ack, dict) or type(ack.get('http_status')) is not int or any(ack.get(key) != value for key, value in {
            'attempt_id': attempt_id, 'phase': 'manual-' + match[1], 'provider': provider,
            'requisition': requisition, 'post_url': post_url, 'confirmation_required': True,
        }.items()):
            raise ValueError('A saved response does not match this application and attempt.')
        if ack.get('applicant_identity_mismatch') is True:
            raise ValueError('The saved submission has an applicant identity conflict. Keep it uncertain.')
        stages[int(match[1])] = {**ack, 'acknowledgment_sha256': sha256(raw).hexdigest()}
    if type(expected_count) is not int or expected_count != len(stages) or not stages or set(stages) != set(range(1, len(stages) + 1)):
        raise ValueError('The full employer response sequence is unavailable. Keep this application uncertain.')
    sequence = [stages[index] for index in sorted(stages)]
    for ack in sequence[:-1]:
        status, code = ack['http_status'], ack.get('provider_code')
        rejected = (status == 428 and code == 'captcha-retry') or (status in {400, 403, 422, 428} and code in {
            'captcha-failed', 'invalid-security-code', 'expired-security-code', 'security-code-error', 'invalid-attributes'})
        if provider != 'greenhouse' or not rejected:
            raise ValueError('An earlier application response is ambiguous. Keep this application uncertain.')
    final = sequence[-1]
    if provider == 'greenhouse':
        accepted = (final.get('http_status') == 200 and final.get('provider_code') is None and
                    bool(re.fullmatch(r'[a-f0-9]{64}', final.get('response_body_sha256') or '')))
    else:
        accepted = final.get('http_status') in {302, 303} and final.get('matching_confirmation_redirect') is True
    if not accepted or final.get('accepted_response') is False:
        raise ValueError('The saved response does not support employer acceptance. Keep this application uncertain.')
    return [{key: ack.get(key) for key in ('phase', 'http_status', 'provider_code',
             'response_body_sha256', 'acknowledgment_sha256')} for ack in sequence]


def _png(path):
    if isinstance(path, bytes):
        image = path
    else:
        with Path(path).open('rb') as stream:
            image = stream.read(12_000_001)
    if (len(image) > 12_000_000 or len(image) < 45 or not image.startswith(b'\x89PNG\r\n\x1a\n\0\0\0\rIHDR')
        or not image.endswith(b'\0\0\0\0IEND\xaeB`\x82')):
        raise ValueError('Choose a PNG screenshot under 12 MB.')
    width, height = struct.unpack('>II', image[16:24])
    if not width or not height or width * height > 24_000_000:
        raise ValueError('Choose a screenshot with at most 24 million pixels.')
    return image


def record_confirmation(engine, owner, application_id, url, *, witnessed, screenshot=None):
    """Record evidence only. The workflow has no browser or network access."""
    db = engine.db
    app = db.application(application_id, owner)
    attempt = db.submission_attempt(application_id, owner)
    if not attempt or attempt['state'] != 'UNKNOWN':
        raise ValueError('An existing uncertain submission attempt is required for this action.')
    if not witnessed:
        raise ValueError('Review the exact application and confirm you witnessed the employer’s success page.')
    routes = confirmation_routes(app['url'], app['company'], app['title'])
    session = db.employer_session(attempt['session_id'], owner)
    if (not routes or routes != confirmation_routes(attempt['destination'], app['company'], app['title'])
        or session['application_id'] != application_id or session['document_run_id'] != attempt['document_run_id']
        or session['destination_url'] != attempt['destination']):
        raise ValueError('The saved application and submission response do not identify the same official posting.')
    provider, requisition, post_url, expected_url = routes
    if url.strip() != expected_url:
        raise ValueError('Enter the official confirmation URL for this exact position and requisition.')
    handoff = json.loads(session['details_json']).get('human_handoff', {})
    if not handoff.get('passive_observation'):
        raise ValueError('The original attempt lacks a manual handoff record. Keep this application uncertain.')
    stages = _acknowledgments(engine.workspace, attempt['id'], provider, requisition, post_url,
                              handoff.get('application_stages_observed'))
    image = _png(screenshot) if screenshot else None
    reviewer = db.profile(owner).name
    directory = engine.workspace.path('submission-receipts', 'applicant-evidence', attempt['id'], uuid4().hex)
    directory.mkdir(parents=True, exist_ok=False)
    evidence_path = directory / 'review.json'
    stamp = now()
    receipt = {'receipt_id': 'client-' + attempt['id'], 'reference_type': 'Client correlation ID',
               'attempt_id': attempt['id'], 'application_id': application_id, 'applicant_id': owner,
               'company': app['company'], 'title': app['title'], 'requisition': requisition, 'provider': provider,
               'session_id': attempt['session_id'], 'document_run_id': attempt['document_run_id'],
               'destination': attempt['destination'], 'form_fingerprint': attempt['fingerprint'],
               'confirmation_url': expected_url, 'confirmation_source': 'applicant-witnessed employer page',
               'confirmation_document_status': None, 'response_and_dom_verified': False,
               'applicant_witnessed_acceptance': True, 'reviewed_by': reviewer, 'confirmed_at': stamp,
               'prior_attempt_state': attempt['state'], 'request_first_observed_at': attempt['created_at'],
               'evidence_path': str(evidence_path.relative_to(engine.workspace.root)),
               'acknowledgments': stages, 'http_status': stages[-1]['http_status']}
    if image:
        screenshot_path = directory / 'confirmation.png'
        screenshot_path.write_bytes(image)
        receipt.update(screenshot_path=str(screenshot_path.relative_to(engine.workspace.root)), screenshot_sha256=sha256(image).hexdigest())
    evidence_path.write_text(json.dumps(receipt, indent=2), encoding='utf-8')
    db.confirm_applicant_reviewed_submission(application_id, owner, receipt)
    try:
        export_excel(engine.workspace, db, owner)
        db.submission_exported(application_id, owner)
    except Exception:
        pass  # Keep the confirmed ledger and durable evidence if Excel is locked.
    return db.submission_attempt(application_id, owner)
