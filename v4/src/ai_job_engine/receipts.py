"""Record confirmed applications for any employer, and list them. Nothing here submits or retries."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import re
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

from .database import normalized
from .discovery import canonical_url
from .email_confirmation import INCOMPLETE_APPLICATION, _export, _later_decision, _png, _sync_copy
from .models import JobInput
from .posting_review import employer_link
from .receipt_platform import posting_identity

NO_POSTING_TEXT = 'Added to record a manual application. No posting text was saved.'


def _instant(value, what):
    try:
        instant = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    except (ValueError, AttributeError):
        raise ValueError(f'Enter the {what} as an ISO time with its timezone.') from None
    if not instant.tzinfo or instant > datetime.now(timezone.utc) + timedelta(minutes=1):
        raise ValueError(f'The {what} needs a timezone and cannot be in the future.')
    return instant


def _saved_links(conn, app_id):
    """(job_id, company, title, urls) for one application."""
    job = conn.execute('SELECT j.* FROM applications a JOIN jobs j ON j.id=a.job_id WHERE a.id=?', (app_id,)).fetchone()
    urls = [job['url']]
    urls += [r[0] for r in conn.execute('SELECT destination FROM supervised_submission_attempts WHERE application_id=?', (app_id,))]
    urls += [r[0] for r in conn.execute("""SELECT json_extract(payload_json,'$.apply_url') FROM job_observations
        WHERE job_id=?""", (job['id'],))]
    return job['id'], job['company'], job['title'], [u for u in urls if u]


SHARED_HOSTS = ('greenhouse.io', 'lever.co', 'ashbyhq.com', 'smartrecruiters.com', 'workable.com')


def _posting(url, company, title):
    """Identify a posting from its own address or its success page."""
    try:
        parts = urlsplit(canonical_url(url, allow_http=True))
    except (ValueError, AttributeError, TypeError):
        return None
    path = re.sub(r'/(?:confirmation|thanks|apply)$', '', parts.path)
    if parts.hostname == 'boards.greenhouse.io':
        parts = parts._replace(netloc='job-boards.greenhouse.io')
    return posting_identity(parts._replace(scheme='https', path=path, query='').geturl(), company, title)


def _site(url):
    """The employer's host, with the account name where many employers share one host."""
    parts = urlsplit(url)
    host = (parts.hostname or '').removeprefix('www.')
    if host.endswith(SHARED_HOSTS):
        return host.removeprefix('boards.').removeprefix('job-boards.'), parts.path.strip('/').split('/')[0].casefold()
    return host, ''


def _same(url, wanted):
    try:
        return canonical_url(url, allow_http=True) == wanted
    except ValueError:
        return False


def _check_destination(conn, job_id, company, title, urls, destination, other_address=False):
    wanted = canonical_url(destination)
    if any(_same(url, wanted) for url in urls):
        return
    route = _posting(destination, company, title)
    known = {found for url in urls if (found := _posting(url, company, title))}
    if route and known:
        if route not in known:
            raise ValueError('That address is a different posting from this application.')
        return
    if any(_same(row['url'], wanted) for row in conn.execute("SELECT url FROM jobs WHERE id<>? AND url<>''", (job_id,))):
        raise ValueError('That address belongs to another saved job.')
    sites = {_site(url) for url in urls if employer_link(url)}
    if sites and _site(destination) not in sites and not other_address:
        raise ValueError('That address is not on the site saved for this application. Check it, then use '
                         'record-receipt with --other-address if it really is this employer.')


def _existing_posting(conn, link, company, title):
    route = _posting(link, company, title)
    rows = conn.execute("""SELECT id AS job_id,url,company,title FROM jobs WHERE url<>''
        UNION ALL SELECT j.id,t.destination,j.company,j.title FROM supervised_submission_attempts t
            JOIN applications a ON a.id=t.application_id JOIN jobs j ON j.id=a.job_id
        UNION ALL SELECT j.id,json_extract(o.payload_json,'$.apply_url'),j.company,j.title
            FROM job_observations o JOIN jobs j ON j.id=o.job_id""")
    for row in rows:
        if row['url'] and (_same(row['url'], link) or route and _posting(row['url'], row['company'], row['title']) == route):
            return row['job_id']
    return None


def record_receipt(engine, owner, *, application_id=None, job_id=None, kind, submitted_at, observed_at=None,
                   destination, evidence, screenshot=None, submitted_again=None, preview=False,
                   other_address=False):
    if bool(application_id) == bool(job_id):
        raise ValueError('Name exactly one application or one saved job.')
    submitted = _instant(submitted_at, 'submission time')
    observed = _instant(observed_at, 'time you saw the evidence') if observed_at else datetime.now(timezone.utc)
    if observed < submitted - timedelta(minutes=5):
        raise ValueError('A receipt cannot be earlier than the submission.')
    link = employer_link(destination)
    if not link:
        raise ValueError("Use the employer's own HTTPS posting or success page, not a job board.")
    text = (evidence or '').strip()
    if not 10 <= len(text) <= 1000:
        raise ValueError('Quote what the page or email said, in 10 to 1000 characters.')
    if _later_decision(text) or INCOMPLETE_APPLICATION.search(text):
        raise ValueError('A later decision or an unfinished application is not a receipt.')
    image = _png(screenshot) if screenshot else b''
    existing = True
    if job_id:
        application_id = str(uuid5(NAMESPACE_URL, 'ai-job-engine:application:' + owner + ':' + job_id))
        with engine.db.connect() as conn:
            found = conn.execute('SELECT id FROM applications WHERE applicant_id=? AND job_id=?', (owner, job_id)).fetchone()
            job = conn.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
            if not job:
                raise ValueError('Unknown saved job.')
            if found:
                application_id = found['id']
            else:
                existing = False
                _check_destination(conn, job_id, job['company'], job['title'], [job['url']] if job['url'] else [], link, other_address)
    if existing:
        engine.db.application(application_id, owner)
        with engine.db.connect() as conn:
            _check_destination(conn, *_saved_links(conn, application_id), link, other_address)
    elif preview:
        return {'result': 'preview: confirmed', 'application_id': application_id, 'company': job['company'],
                'title': job['title'], 'relation': 'first_submission', 'creates_record': True,
                'submitted_at': submitted.isoformat(), 'destination': link}
    else:
        engine.db.create_application_for_job(owner, job_id)
    digest = sha256(image).hexdigest() if image else ''
    if image and not preview:
        directory = engine.workspace.path('submission-receipts', 'recorded', application_id)
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / (digest + '.png')
        if not target.exists():
            with target.open('xb') as stream:
                stream.write(image)
    summary = engine.db.record_receipt(application_id, owner, kind=kind, submitted_at=submitted.isoformat(),
        observed_at=observed.isoformat(), destination=link, evidence=text, screenshot_sha256=digest,
        submitted_again=submitted_again, preview=preview)
    if not preview and summary['result'] != 'unchanged':
        _sync_copy(engine, owner, application_id)
        summary['export_pending'] = _export(engine, owner)
    return summary


def add_application(engine, owner, *, company, title, url, description='', different_posting=False):
    """Create the record for a job Claude handled, without documents. Never a second record for one posting."""
    link = employer_link(url)
    if not link:
        raise ValueError("Use the employer's own HTTPS posting, not a job board.")
    link = canonical_url(link)
    same_url, same_role = None, []
    with engine.db.connect() as conn:
        alias = conn.execute("SELECT job_id FROM job_identity_aliases WHERE alias=? AND ambiguous=0", ('url:' + link,)).fetchone()
        same_url = alias['job_id'] if alias else _existing_posting(conn, link, company, title)
        for row in conn.execute('SELECT id,company,title FROM jobs'):
            if normalized(row['company']) == normalized(company) and normalized(row['title']) == normalized(title):
                same_role.append(row['id'])
    if same_url:
        app_id, created = engine.db.create_application_for_job(owner, same_url)
        return {'application_id': app_id, 'job_id': same_url, 'created': created, 'existing_job': True}
    if same_role and not different_posting:
        raise ValueError('This employer and title are already saved as job ' + ', '.join(same_role[:5])
                         + '. Use that job, or confirm this is a different posting.')
    app_id, created = engine.db.create_application(owner, JobInput(company=company, title=title, url=link,
        description=description.strip() if len(description.strip()) >= 30 else NO_POSTING_TEXT))
    with engine.db.connect(transaction=True) as conn:
        job_id = conn.execute('SELECT job_id FROM applications WHERE id=?', (app_id,)).fetchone()[0]
        engine.db._save_alias(conn, 'url:' + link, job_id)
    return {'application_id': app_id, 'job_id': job_id, 'created': created, 'existing_job': False}


def applied_rows(engine, owner, *, since=None):
    """Confirmed applications for the daily spreadsheet batch. Reads only."""
    floor = _instant(since, 'start time') if since else None
    with engine.db.connect() as conn:
        rows = conn.execute("""SELECT s.application_id,j.company,j.title,s.submitted_at,s.destination,s.confirmed_by,
                s.status,s.updated_at FROM confirmed_submissions s JOIN applications a ON a.id=s.application_id
            JOIN jobs j ON j.id=a.job_id LEFT JOIN supervised_submission_attempts t ON t.application_id=a.id
            WHERE a.applicant_id=? AND (t.id IS NULL OR t.state='CONFIRMED' OR EXISTS(SELECT 1 FROM submission_receipts x
                WHERE x.application_id=a.id AND x.relation='later_submission'))
            ORDER BY s.submitted_at""", (owner,)).fetchall()
    return [dict(row) for row in rows
            if not floor or datetime.fromisoformat(row['updated_at']) >= floor]
