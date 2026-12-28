"""Exact public listing identities and applicant-supplied posting evidence."""
from datetime import datetime, timezone
from hashlib import sha256
import re
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from .discovery import employment
from .manual_opportunity import public_link
from .models import DiscoveredJob


JOB_BOARDS = {'linkedin': 'LinkedIn', 'indeed': 'Indeed', 'glassdoor': 'Glassdoor',
              'ziprecruiter': 'ZipRecruiter'}
_CLOSED = re.compile(r'^\s*(?:this (?:job|posting|position) (?:has expired|is (?:closed|no longer available))|'
                     r'no longer accepting applications)[.!\s]*$', re.I | re.M)


def listing_identity(value):
    """Return only exact listing URLs, omitting tracking and redirect parameters."""
    if not public_link(value):
        return None
    url = urlsplit(value)
    host = url.hostname.removeprefix('www.')
    query = parse_qs(url.query)
    if host == 'linkedin.com':
        match = re.fullmatch(r'/(?:comm/)?jobs/view/(?:[\w-]+-)?(\d+)/?', url.path, re.ASCII)
        if match:
            return 'linkedin', f'https://www.linkedin.com/jobs/view/{match[1]}/'
    elif host == 'indeed.com' and url.path in {'/viewjob', '/rc/clk', '/pagead/clk'}:
        key = (query.get('jk') or query.get('vjk') or [''])[0]
        if re.fullmatch(r'[a-fA-F0-9]{16}', key):
            return 'indeed', 'https://www.indeed.com/viewjob?'+urlencode({'jk': key})
    elif host == 'glassdoor.com' and url.path.startswith('/job-listing/'):
        key = (query.get('jl') or query.get('jobListingId') or [''])[0]
        if re.fullmatch(r'\d{7,25}', key):
            return 'glassdoor', urlunsplit(('https', 'www.glassdoor.com', url.path, urlencode({'jl': key}), ''))
    elif host == 'ziprecruiter.com' and re.fullmatch(r'/(?:c/[^/]+/Job/[^/]+/-(?:in|at)-[^/]+|jobs/[^/]+/[^/]+)/?', url.path):
        key = (query.get('jid') or [''])[0]
        if re.fullmatch(r'[a-fA-F0-9]{12,40}', key):
            return 'ziprecruiter', urlunsplit(('https', 'www.ziprecruiter.com', url.path, urlencode({'jid':key}), ''))
    return None


def board_posting_key(identity):
    provider, url = identity
    parsed = urlsplit(url)
    identifier = (parsed.path.rstrip('/').rsplit('/',1)[-1] if provider=='linkedin'
                  else next(iter(parse_qs(parsed.query).values()))[0])
    return provider+':'+identifier.casefold()


def applicant_posting(data, *, now=None):
    """An explicit firsthand check supplies manual-route evidence, never ATS proof."""
    original = data.get('url', '')
    if not public_link(original):
        raise ValueError('Enter a public HTTPS link to the exact job posting.')
    if data.get('confirmed_open') is not True:
        raise ValueError('Confirm that this exact posting is open and has an application route.')
    names = ('company', 'title', 'location', 'description', 'employment_type', 'salary')
    values = {key: data.get(key) or '' for key in names}
    if any(not isinstance(value, str) for value in values.values()):
        raise ValueError('Enter the posting information as text.')
    values = {key: value.strip() for key, value in values.items()}
    if (not all(values[key] for key in names[:4]) or len(values['description'].split()) < 45
            or len(values['description'])>80_000 or len(values['location']) > 200
            or len(values['salary']) > 100 or _CLOSED.search(values['description'])):
        raise ValueError('Provide the employer, title, location and complete description from a currently open posting.')
    identified = listing_identity(original)
    parsed = urlsplit(original)
    if not identified and (any(parsed.hostname == board+'.com' or parsed.hostname.endswith('.'+board+'.com')
                                for board in JOB_BOARDS) or parsed.path in {'', '/'}):
        raise ValueError('Use the exact job detail page. Search, redirect and company home pages cannot verify the route.')
    board, link = identified or ('employer', original)
    values['employment_type'] = employment(values['employment_type'])
    location = values['location']
    remote_us = bool(re.fullmatch(r'(?:us|u\.s\.|usa|united states)[ -]*remote|remote[ ,–()-]+(?:us|u\.s\.|usa|united states)\)?', location, re.I))
    stable_id = board_posting_key(identified) if identified else link
    return DiscoveredJob(source='manual', source_id=sha256(stable_id.encode()).hexdigest(), board=board,
        **values, locations=[location], workplace='Remote' if remote_us else 'Unknown',
        countries=['US'] if remote_us else [], remote_scope='Countries' if remote_us else 'Unknown',
        job_url=link, apply_url=link, fetched_at=now or datetime.now(timezone.utc),
        source_attribution=JOB_BOARDS.get(board,'Applicant-supplied posting'),
        provenance={'discovery_url':original, 'discovery_source':JOB_BOARDS.get(board,'Applicant import'),
                    'applicant_import':'true', 'applicant_confirmed_manual_route':link})
