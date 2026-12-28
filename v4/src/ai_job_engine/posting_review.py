"""Reviewed public posting evidence tied to saved discovery observations."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import re
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from .discovery import canonical_url
from .models import DiscoveredJob


VERIFIED = 'Official posting verified'
MANUAL_VERIFIED = 'Manual application route verified'
UNVERIFIED = 'Official posting unverified'
UNAVAILABLE = 'Posting no longer available'
REVIEW_TTL = timedelta(days=1)
POSTING_HOLDS = ('Posting closed', 'Posting changed', 'Needs posting verification')
_PUBLISHERS = ('himalayas.app', 'remotive.com', 'remoteok.com', 'remoteok.io', 'jobicy.com',
               'adzuna.com', 'adzuna.co.uk', 'indeed.com', 'linkedin.com', 'ziprecruiter.com', 'glassdoor.com')


def reviewed_postings(workspace, owner):
    path = workspace.path('posting_reviews.json')
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding='utf-8'))
    return data.get('observations', {}) if data.get('applicant_id') == owner else {}


def observation_review(reviews, row, job):
    record = reviews.get(row['observation_id'], {})
    return record if (record.get('job_id') == row['job_id'] and record.get('source_url') == job.job_url) else {}


def employer_link(value):
    from .manual_opportunity import public_link

    url = public_link(value)
    host = urlsplit(url).hostname or ''
    return '' if any(host == publisher or host.endswith('.' + publisher) for publisher in _PUBLISHERS) else url


def _requisition_link(record):
    from .job_search import official_identity

    url = employer_link(record.get('official_url'))
    parsed = urlsplit(url)
    host = parsed.hostname or ''
    return bool(url and (record.get('same_requisition') is True or official_identity(url)
        or host.endswith('.pinpointhq.com') and re.fullmatch(
            r'/(?:en/)?postings/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/?', parsed.path, re.I)
        or host == 'apply.workable.com' and re.fullmatch(r'/[\w-]+/j/[A-Z0-9]+/?', parsed.path, re.I)))


def posting_text(job):
    text = job.description
    if job.source == 'himalayas':
        text = re.sub(r'\n\s*Originally posted on Himalayas\s*$', '', text, flags=re.I)
    return ' '.join(text.split())


def material_details(job):
    return (job.source, job.source_id, job.job_url, job.apply_url, job.employer_url,
            job.requisition_id, job.employer_requisition_id, job.company, job.title,
            job.description_quality, posting_text(job), job.location, sorted(job.locations),
            sorted(job.countries), job.location_details, job.workplace, job.remote_scope,
            sorted(job.timezone_restrictions), job.employment_type, job.salary, job.expires_at,
            job.original_posted_at, job.published_at, job.source_created_at, job.source_updated_at,
            job.provenance.get('required_application_link'), job.provenance.get('official_hint'))


def review_time(record):
    try:
        stamp = datetime.fromisoformat(record['checked_at'])
        return stamp if stamp.tzinfo else None
    except (KeyError, TypeError, ValueError):
        return None


def _rechecks(workspace, owner):
    try:
        directory = workspace.path('posting_rechecks', str(UUID(owner)))
    except (TypeError, ValueError):
        return
    for path in directory.glob('*.json'):
        try:
            entry = json.loads(path.read_text(encoding='utf-8'))
            if review_time(entry['review']):
                yield entry['observation_id'], entry['review']
        except (KeyError, TypeError, ValueError):
            continue


def save_posting_recheck(workspace, owner, row, evidence, *, now=None):
    """Append public evidence for an applicant-owned saved observation."""
    job = DiscoveredJob.model_validate_json(row['payload_json'])
    record = {**evidence, 'job_id': row['job_id'], 'source_url': job.job_url, 'metadata_recheck': True}
    checked = review_time(record)
    if not checked or not job.fetched_at <= checked <= (now or datetime.now(timezone.utc)):
        raise ValueError('The posting check requires its original, timezone-aware observation time.')
    availability = record.get('availability')
    if availability == 'Open':
        valid = (_publisher_route(job, record) if record.get('publisher_listing_verified') else
                 employer_link(record.get('official_url')))
        if not valid:
            raise ValueError('Open evidence requires an exact public application route.')
    elif availability not in {'Closed', 'Changed', 'Unknown'}:
        raise ValueError('Invalid posting verification outcome.')
    directory = workspace.path('posting_rechecks', str(UUID(owner)))
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (str(uuid4()) + '.json')
    temporary = path.with_suffix('.tmp')
    try:
        temporary.write_text(json.dumps({'observation_id': row['observation_id'], 'review': record}, indent=2) + '\n', encoding='utf-8')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return record


def _fresh(job, record, now):
    checked = review_time(record)
    return bool(checked and checked >= job.fetched_at and timedelta(0) <= now - checked < REVIEW_TTL)


def _publisher_route(job, record):
    from .manual_opportunity import himalayas_link, public_link

    route, evidence = himalayas_link(job), public_link(record.get('evidence_url'))
    if (job.source == 'himalayas' and record.get('publisher_listing_verified') is True and route and evidence
            and re.fullmatch(r'https://(?:www\.)?himalayas\.app/companies/[\w-]+/jobs/[\w-]+', job.job_url)
            and canonical_url(route) == canonical_url(evidence) == job.job_url):
        return route
    return ''


class PostingReviews:
    """Resolve applicant-owned saved evidence without altering observations or decisions."""

    def __init__(self, db, workspace, owner, *, now=None):
        self.now = now or datetime.now(timezone.utc)
        self.by_job = defaultdict(list)
        self.latest = {}
        reviews = reviewed_postings(workspace, owner)
        rechecks = defaultdict(list)
        for observation, record in _rechecks(workspace, owner):
            rechecks[observation].append(record)
        if not reviews and not rechecks:
            return
        with db.connect() as conn:
            for row in conn.execute('''SELECT DISTINCT b.job_id,b.observation_id,o.payload_json
                FROM batch_jobs b JOIN job_observations o ON o.id=b.observation_id
                JOIN discovery_batches d ON d.id=b.batch_id WHERE d.applicant_id=?
                AND b.job_id IN (SELECT json_extract(value,'$.job_id') FROM json_each(?))''',
                (owner, json.dumps([*reviews.values(), *(review for items in rechecks.values() for review in items)]))):
                job = DiscoveredJob.model_validate_json(row['payload_json'])
                key = (row['job_id'], job.source, job.source_id)
                if key not in self.latest or job.fetched_at > self.latest[key].fetched_at:
                    self.latest[key] = job
                record = observation_review(reviews, row, job)
                if record:
                    self.by_job[key].append((row['observation_id'], job, record))
                for recheck in rechecks.get(row['observation_id'], ()):
                    if recheck['job_id'] == row['job_id'] and recheck['source_url'] == job.job_url:
                        self.by_job[key].append((row['observation_id'], job, recheck))

    def review(self, row, job):
        key = (row['job_id'], job.source, job.source_id)
        entries = self.by_job.get(key, ())
        if not entries:
            return {}
        entries = sorted(entries, key=lambda entry: (
            review_time(entry[2]) or datetime.min.replace(tzinfo=timezone.utc), entry[1].fetched_at,
            entry[0] == row['observation_id']), reverse=True)
        observation, saved, record = entries[0]
        if record.get('availability') == 'Unknown' and record.get('code'):
            last_known = next((entry for entry in entries if entry[2].get('availability') in {'Open', 'Closed', 'Changed'}), None)
            if last_known and last_known[2]['availability'] in {'Closed', 'Changed'}:
                observation, saved, record = last_known
        current = self.latest[key]
        if material_details(saved) != material_details(job) or material_details(saved) != material_details(current):
            if not (record.get('metadata_recheck') or employer_link(record.get('official_url'))):
                return {}
            return {'requires_recheck': True, 'verification_reason': 'The posting details changed. Recheck the exact employer posting.'}
        reused = observation != row['observation_id']
        if reused and not _requisition_link(record):
            return {}
        result = dict(record)
        if record.get('metadata_recheck'):
            for _, old_job, old in entries:
                if not old.get('metadata_recheck') and material_details(saved) == material_details(old_job):
                    result['blocker'] = old.get('blocker', '')
                    break
        if reused:
            # Earlier qualification and document decisions are scoped to their observation.
            for field in ('manual_ready', 'qualification_evidence', 'application_url'):
                result.pop(field, None)
            result['reused_from'] = observation
        if record.get('availability') == 'Open' and (employer_link(record.get('official_url')) or _publisher_route(job, record)) and not _fresh(saved, record, self.now):
            result.update(requires_recheck=True, verification_reason='Saved employer verification has expired. Recheck the exact posting.')
        return result


def employer_confirmed_open(job, review, now):
    """A fresh employer-page check outranks the expiry date on a saved listing."""
    return bool(review.get('availability') == 'Open' and not review.get('requires_recheck')
                and employer_link(review.get('official_url')) and _fresh(job, review, now))


def posting_verification(job, review, *, now=None):
    from .discovery_pipeline import OFFICIAL_SOURCES
    from .manual_opportunity import public_link

    current = now or datetime.now(timezone.utc)
    expired = job.expires_at and job.expires_at <= current and not employer_confirmed_open(job, review, current)
    if (expired or review.get('availability') == 'Closed'
            or job.provenance.get('official_verification') in {'posting unavailable', 'Posting closed'}):
        return UNAVAILABLE
    if review.get('requires_recheck') or review.get('availability') in {'Changed', 'Unknown'} and review.get('metadata_recheck'):
        return UNVERIFIED
    if review.get('availability') == 'Open' and _publisher_route(job, review) and _fresh(job, review, current):
        return MANUAL_VERIFIED
    if review.get('availability') == 'Open' and employer_link(review.get('official_url')):
        return VERIFIED if not review.get('metadata_recheck') or _fresh(job, review, current) else UNVERIFIED
    projected = job.provenance.get('posting_recheck') or {}
    if projected:
        if not _fresh(job, projected, current):
            return UNVERIFIED
        return MANUAL_VERIFIED if _publisher_route(job, projected) else VERIFIED
    if provider_evidence_stale(job, current):
        return UNVERIFIED
    if job.source in OFFICIAL_SOURCES and employer_link(job.employer_url or job.job_url):
        return VERIFIED
    if job.source == 'nyc' and job.provenance.get('official_record') == 'NYC Open Data' and employer_link(job.job_url):
        return VERIFIED
    if employer_link(job.provenance.get('verified_reviewed_manual')) or (
            job.provenance.get('verified_manual_platform') and employer_link(job.employer_url)):
        return VERIFIED
    if (job.source == 'manual' and job.description_quality == 'full'
            and job.provenance.get('applicant_confirmed_manual_route') == job.apply_url
            and public_link(job.apply_url) and job.fetched_at.tzinfo
            and timedelta(0) <= current - job.fetched_at < REVIEW_TTL):
        return MANUAL_VERIFIED
    if (job.source == 'himalayas' and job.description_quality == 'full'
            and job.provenance.get('discovery_source') == 'Himalayas' and job.expires_at
            and job.fetched_at.tzinfo and timedelta(0) <= current - job.fetched_at < REVIEW_TTL):
        link = job.provenance.get('required_application_link') or job.apply_url
        if public_link(link) and public_link(job.job_url):
            listing = canonical_url(job.job_url)
            if (canonical_url(link) == listing
                    and re.fullmatch(r'https://(?:www\.)?himalayas\.app/companies/[\w-]+/jobs/[\w-]+', listing)):
                # The documented API applicationLink may intentionally return to
                # the individual Himalayas posting, where the candidate applies.
                return MANUAL_VERIFIED
    return UNVERIFIED


def provider_evidence_stale(job, now):
    from .discovery_pipeline import OFFICIAL_SOURCES

    if (job.source in OFFICIAL_SOURCES or job.provenance.get('official_verification') == 'Exact posting found'
            ) and (job.provenance.get('collected_at') or job.provenance.get('official_metadata')):
        return not job.fetched_at.tzinfo or not timedelta(0) <= now - job.fetched_at < REVIEW_TTL
    return False


def review_qualification_note(review):
    """Recognize the saved qualification-only note without dropping mixed or unknown holds."""
    if review.get('blocker_kind') == 'qualifications':
        return review.get('blocker', '')
    legacy = set()   # older free-text notes are private
    return review['blocker'] if review.get('blocker') in legacy else ''


def posting_hold(job, review):
    current = datetime.now(timezone.utc)
    status = posting_verification(job, review, now=current)
    if status == UNAVAILABLE:
        return UNAVAILABLE
    if review.get('requires_recheck') or review.get('metadata_recheck') and review.get('availability') in {'Changed', 'Unknown'}:
        return review.get('verification_reason') or 'Recheck the exact employer posting.'
    if status == UNVERIFIED and provider_evidence_stale(job, current):
        return 'Saved employer verification has expired. Recheck the exact posting.'
    return '' if review_qualification_note(review) else review.get('blocker') or ''


def posting_review_status(job, review):
    if posting_verification(job, review) == UNAVAILABLE:
        return POSTING_HOLDS[0]
    if review.get('availability') == 'Changed':
        return POSTING_HOLDS[1]
    if (review.get('requires_recheck') or review.get('metadata_recheck') and
            (review.get('availability') == 'Unknown' or review.get('blocker') and not review_qualification_note(review))):
        return POSTING_HOLDS[2]
    return ''


def possible_submitted_copies(db, owner, protected):
    """Hold exact syndicated descriptions for reconciliation without binding identities."""
    from .job_search import _company_key, official_identity

    if not protected:
        return {}
    official = defaultdict(dict)
    market = defaultdict(list)
    with db.connect() as conn:
        employers = {_company_key(row[0]) for row in conn.execute('''SELECT DISTINCT json_extract(o.payload_json,'$.company')
            FROM batch_jobs b JOIN job_observations o ON o.id=b.observation_id
            JOIN discovery_batches d ON d.id=b.batch_id WHERE d.applicant_id=?
            AND b.job_id IN (SELECT value FROM json_each(?))
            AND json_extract(o.payload_json,'$.source') IN ('greenhouse','lever')''', (owner, json.dumps(list(protected))))}
        if not employers:
            return {}
        conn.create_function('posting_company_key', 1, _company_key, deterministic=True)
        rows = conn.execute('''SELECT DISTINCT b.job_id,o.payload_json
            FROM batch_jobs b JOIN job_observations o ON o.id=b.observation_id
            JOIN discovery_batches d ON d.id=b.batch_id WHERE d.applicant_id=?
            AND posting_company_key(json_extract(o.payload_json,'$.company')) IN (SELECT value FROM json_each(?))
            AND json_extract(o.payload_json,'$.source') IN ('himalayas','greenhouse','lever')''', (owner, json.dumps(list(employers))))
        for row in rows:
            job = DiscoveredJob.model_validate_json(row['payload_json'])
            text = posting_text(job)
            complete = job.description_quality == 'full' and len(text.split()) >= 150
            signature = (_company_key(job.company), ' '.join(job.title.casefold().split()), text) if complete else None
            if job.source == 'himalayas':
                market[row['job_id']].append((signature, job))
            elif signature and (identity := official_identity(job.job_url)):
                official[signature][identity] = (row['job_id'], job)
    holds = {}
    for job_id, copies in market.items():
        # Only the latest collection can establish a possible duplicate for a publisher identity.
        signature, copy = max(copies, key=lambda entry: entry[1].fetched_at)
        matches = official.get(signature, {})
        if len(matches) != 1:
            continue
        identity, (original, job) = next(iter(matches.items()))
        hint = copy.provenance.get('official_hint')
        if (original not in protected or hint and official_identity(hint) != identity
                or copy.employer_requisition_id and copy.employer_requisition_id not in {identity[2], job.employer_requisition_id}
                or copy.requisition_id and copy.requisition_id not in {identity[2], job.requisition_id}
                or job.employment_type != 'Unknown' and copy.employment_type != job.employment_type
                or job.workplace != 'Unknown' and copy.workplace != job.workplace
                or job.countries and set(copy.countries) != set(job.countries)
                or job.location not in {'', 'Anywhere', copy.location}
                or job.salary and copy.salary != job.salary):
            continue
        with db.connect() as conn:
            newer = conn.execute('''SELECT 1 FROM batch_jobs b JOIN discovery_batches d ON d.id=b.batch_id
                JOIN job_observations o ON o.id=b.observation_id WHERE b.job_id=? AND d.applicant_id=?
                AND json_extract(o.payload_json,'$.source')='himalayas'
                AND julianday(json_extract(o.payload_json,'$.fetched_at'))>julianday(?) LIMIT 1''',
                (job_id, owner, copy.fetched_at.isoformat())).fetchone()
        if not newer:
            holds[job_id] = f'Possible duplicate of {protected[original]} posting'
    return holds


def reviewed_manual_job(job, review, *, now=None):
    """Use verified facts for preparation without rewriting an observation or its fit."""
    from .manual_opportunity import himalayas_link, public_link

    current = now or datetime.now(timezone.utc)
    official = employer_link(review.get('official_url'))
    if job.expires_at and job.expires_at <= current and employer_confirmed_open(job, review, current):
        job = job.model_copy(update={'expires_at': None, 'provenance': {
            **job.provenance, 'listing_expired_at': job.expires_at.isoformat()}})
    if (review.get('metadata_recheck') and review.get('availability') == 'Open' and not review.get('requires_recheck')
            and not (job.expires_at and job.expires_at <= current) and _fresh(job, review, current)):
        if (route := _publisher_route(job, review)) and review.get('full_time') is True:
            return job.model_copy(update={'apply_url': route, 'provenance': {**job.provenance, 'posting_recheck': review}})
        if official and not review.get('manual_ready'):
            return job.model_copy(update={'provenance': {**job.provenance, 'posting_recheck': review}})
    qualification_only = bool(review_qualification_note(review))
    manual_route = review.get('manual_ready') is True or (_requisition_link(review) and qualification_only)
    if not (manual_route and review.get('availability') == 'Open'
            and review.get('full_time') is True and official and
            public_link(review.get('evidence_url')) and (not review.get('blocker') or qualification_only)
            and not review.get('requires_recheck')):
        return job
    checked = review_time(review)
    if not checked or not timedelta(0) <= (now or datetime.now(timezone.utc)) - checked < REVIEW_TTL:
        return job
    if job.expires_at and job.expires_at <= (now or datetime.now(timezone.utc)):
        return job
    provider_link = himalayas_link(job)
    if (job.source == 'himalayas' or job.provenance.get('discovery_source') == 'Himalayas') and not provider_link:
        return job
    application = public_link(review.get('application_url'))
    if application:
        listing, target = urlsplit(official), urlsplit(application)
        path = listing.path.rstrip('/')
        if (target.scheme != listing.scheme or target.netloc != listing.netloc or target.query or target.fragment
            or target.path.rstrip('/') not in {path, path+'/apply', path+'/application'}):
            application = ''
    provenance = {**job.provenance, 'verified_reviewed_manual': official,
                  'verified_reviewed_application': application, 'required_application_link': provider_link}
    if review.get('metadata_recheck'):
        provenance['posting_recheck'] = review
    return job.model_copy(update={'employment_type': 'FullTime', 'apply_url': provider_link or official,
                                 'provenance': provenance})


def reviewed_application_links(db, owner, workspace):
    """An exact employer requisition can protect a differently sourced observation."""
    entries = [(key, value) for key, value in (*reviewed_postings(workspace, owner).items(), *_rechecks(workspace, owner))
               if value.get('same_requisition') is True]
    if not entries:
        return set()
    links = set()
    with db.connect() as conn:
        for observation, record in entries:
            matched = conn.execute('''SELECT 1 FROM batch_jobs b
                JOIN discovery_batches d ON d.id=b.batch_id JOIN job_observations o ON o.id=b.observation_id
                WHERE d.applicant_id=? AND b.observation_id=? AND b.job_id=?
                AND json_extract(o.payload_json,'$.job_url')=? LIMIT 1''',
                (owner, observation, record.get('job_id'), record.get('source_url'))).fetchone()
            if matched and employer_link(record.get('official_url')):
                links.add((record['job_id'], canonical_url(record['official_url'], allow_http=True)))
    return links
