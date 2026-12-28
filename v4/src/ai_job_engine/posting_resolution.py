"""Resolve LinkedIn leads through public employer sources before qualification."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html.parser import HTMLParser
from ipaddress import ip_address
import json
import re
from socket import getaddrinfo, gaierror
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import build_opener
from urllib.robotparser import RobotFileParser

from .discovery import DiscoveryError, PublicSource, canonical_url, explicit_metadata, plain_description
from .job_intake import board_posting_key, listing_identity
from .job_search import NoRedirect, _company_key, _greenhouse_endpoint, official_identity, official_posting
from .manual_opportunity import public_link
from .models import DiscoveredJob, SourceSpec
from .qualification_policy import normalize


ATS = {'greenhouse', 'lever', 'ashby', 'smartrecruiters'}
DESTINATION_UNRESOLVED = 'Employer destination unresolved'
MULTIPLE = 'Multiple possible matches'
DESCRIPTION_UNAVAILABLE = 'Description unavailable'
CLOSED = 'Posting closed'
RATE_LIMITED = 'Rate limited'
AUTH_REQUIRED = 'Authentication required'
FOUND = 'Exact posting found'
AGENT = 'AIJobEngine'
LINKEDIN_RESOLUTION_LIMIT = 32
RESOLVER_VERSION = '3'


def linkedin_lead(job):
    return job.source == 'job_alert' and job.board == 'linkedin'


def description_fingerprint(text):
    words = normalize(text).split()
    return {sha256(' '.join(words[index:index + 6]).encode()).hexdigest()[:20]
            for index in range(len(words) - 5)}


def supplied_lead(data, *, now=None):
    """Import metadata from an exact listing without asserting an employer match."""
    identity = listing_identity(data.get('url', ''))
    if not identity or identity[0] != 'linkedin':
        raise ValueError('Supply the exact LinkedIn listing URL for this lead.')
    key = board_posting_key(identity)
    provenance = {'discovery_url': identity[1], 'discovery_source': 'LinkedIn job alert',
                  'linkedin_job_id': key.split(':')[1]}
    if data.get('candidate_url'):
        if not public_link(data['candidate_url']):
            raise ValueError('Supply a public HTTPS employer candidate URL.')
        provenance['resolution_candidate'] = data['candidate_url']
    signatures = data.get('description_fingerprints', [])
    if not isinstance(signatures, list) or len(signatures) > 40 or any(
            not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{20}', value) for value in signatures):
        raise ValueError('Invalid listing description fingerprints.')
    if signatures:
        provenance['resolution_fingerprints'] = ' '.join(sorted(set(signatures)))
    if requisition := data.get('requisition'):
        provenance['resolution_requisition'] = requisition
    return DiscoveredJob(source='job_alert', source_id=sha256(key.encode()).hexdigest(), board='linkedin',
        company=data['company'], title=data['title'], location=data.get('location', ''),
        workplace=data.get('workplace', 'Unknown'), employment_type=data.get('employment_type', 'Unknown'),
        salary=data.get('salary', ''), description='Complete posting description needed from the original job listing.',
        description_quality='snippet', job_url=identity[1], apply_url='', provenance=provenance,
        source_attribution='LinkedIn job alert', fetched_at=now or datetime.now(timezone.utc))


def _outcome(job, status, now, *, reason='', error=None, attempts=0, cache_hits=0, errors=()):
    provenance = {k: v for k, v in job.provenance.items() if not k.startswith('official_verification')}
    wait = timedelta(hours=24 if status == CLOSED else 6 if status in {AUTH_REQUIRED, MULTIPLE} else 1)
    if status == DESTINATION_UNRESOLVED and errors and all(item.kind == 'network failure' for _, item in errors):
        wait = timedelta(minutes=2)
    retry = error.retry_at if error and error.retry_at and error.retry_at > now else now + wait
    provenance.update(official_verification=status, official_verification_reason=reason or status,
                      official_verification_checked_at=now.isoformat(), official_verification_requests=str(attempts),
                      official_verification_cache_hits=str(cache_hits), official_verification_version=RESOLVER_VERSION,
                      official_verification_retry_at=retry.isoformat())
    if errors:
        provenance['official_verification_errors'] = json.dumps([
            {'status': state, 'kind': item.kind, 'http': item.status, 'endpoint': item.endpoint_label,
             'retry_at': item.retry_at.isoformat() if item.retry_at else None} for state, item in errors])
    if error:
        if error.status:
            provenance['official_verification_http'] = str(error.status)
        if error.endpoint_label:
            provenance['official_verification_endpoint'] = error.endpoint_label
    return job.model_copy(update={'provenance': provenance})


def retry_due(job, now):
    # A resolver upgrade may revisit an unresolved match once. Existing
    # provider rate limits and posting availability holds remain binding.
    if (job.provenance.get('official_verification_version') != RESOLVER_VERSION
            and job.provenance.get('official_verification') == DESTINATION_UNRESOLVED
            and not job.provenance.get('official_verification_errors')):
        return True
    try:
        due = datetime.fromisoformat(job.provenance['official_verification_retry_at'])
    except (KeyError, ValueError, TypeError):
        return True
    if job.provenance.get('official_verification') != DESTINATION_UNRESOLVED:
        return due <= now
    try:
        errors = json.loads(job.provenance.get('official_verification_errors', '[]'))
        if isinstance(errors, list) and errors and all(
                isinstance(item, dict) and item.get('kind') == 'network failure' for item in errors):
            due = min(due, datetime.fromisoformat(job.provenance['official_verification_checked_at']) + timedelta(minutes=2))
    except (KeyError, ValueError, TypeError):
        pass
    return due <= now


class CareerPage(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.links = []
        self.data = []
        self.search_forms = []
        self._link = None
        self._json = None
        self._form = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'a' and attrs.get('href'):
            self._link = [attrs['href'], attrs.get('aria-label') or '', []]
        if tag in {'iframe', 'script'} and attrs.get('src'):
            self.links.append((attrs['src'], ''))
        if tag == 'script' and attrs.get('type', '').casefold() == 'application/ld+json':
            self._json = []
        if tag == 'form' and (attrs.get('method') or 'get').casefold() == 'get':
            self._form = (attrs.get('action') or '', {})
        if tag == 'input' and self._form and (name := attrs.get('name')):
            kind = (attrs.get('type') or 'text').casefold()
            if kind in {'text', 'search'}:
                self._form[1][name.casefold()] = name

    def handle_data(self, data):
        if self._link is not None:
            self._link[2].append(data.strip())
        if self._json is not None:
            self._json.append(data)

    def handle_endtag(self, tag):
        if tag == 'form' and self._form:
            self.search_forms.append(self._form)
            self._form = None
        if tag == 'a' and self._link is not None:
            url, label, fragments = self._link
            self.links.append((url, label or ' '.join(filter(None, fragments))))
            self._link = None
        if tag == 'script' and self._json is not None:
            try:
                parsed = json.loads(''.join(self._json))
                self.data.extend(parsed if isinstance(parsed, list) else parsed.get('@graph', [parsed]))
            except (AttributeError, TypeError, ValueError):
                pass
            self._json = None


def _origin(url):
    return urlsplit(url).hostname.removeprefix('www.')


def _same_location(job, posting):
    def parts(value):
        cleaned = re.sub(r'\([^)]*\)', '', value)
        return [normalize(part) for part in cleaned.split(',') if normalize(part)]
    original = parts(job.location)
    if not original or original[0].startswith('remote'):
        return False
    for value in posting.locations or [posting.location]:
        other = parts(value)
        if not other or original[0].removesuffix(' city') != other[0].removesuffix(' city'):
            continue
        if len(original) < 2 or len(other) < 2:
            return True
        left, right = original[1], other[1]
        if left == right or (len(left) == 2 and left == ''.join(word[0] for word in right.split())
                             or len(right) == 2 and right == ''.join(word[0] for word in left.split())):
            return True
    return False


def _match(job, posting, *, exact_link=False):
    if _company_key(job.company) != _company_key(posting.company) or normalize(job.title) != normalize(posting.title):
        return ''
    if (job.workplace != 'Unknown' and posting.workplace != 'Unknown' and job.workplace != posting.workplace
            or job.employment_type != 'Unknown' and posting.employment_type != 'Unknown'
            and job.employment_type != posting.employment_type):
        return ''
    requisition = job.provenance.get('resolution_requisition') or job.employer_requisition_id
    if requisition and requisition.casefold() not in {value.casefold() for value in
            (posting.employer_requisition_id, posting.requisition_id, posting.source_id) if value}:
        return ''
    if exact_link or requisition:
        return 'Employer link from the alert' if exact_link else 'Matching employer requisition'
    fingerprints = set(job.provenance.get('resolution_fingerprints', '').split())
    if job.description_quality == 'snippet' and not job.description.startswith('Complete posting description needed'):
        fingerprints.update(description_fingerprint(job.description))
    if len(fingerprints & description_fingerprint(posting.description)) >= 3:
        return 'Matching distinctive listing description'
    if _same_location(job, posting):
        return 'Unique exact employer, title and city in the public employer listings'
    return ''


def _public_site(url):
    return public_link(url) and not any(_origin(url) == host or _origin(url).endswith('.' + host)
        for host in ('linkedin.com', 'indeed.com', 'glassdoor.com', 'ziprecruiter.com'))


def _board_identity(url):
    parsed = urlsplit(url)
    platform = {'boards.greenhouse.io': 'greenhouse', 'job-boards.greenhouse.io': 'greenhouse',
                'jobs.lever.co': 'lever', 'jobs.ashbyhq.com': 'ashby',
                'jobs.smartrecruiters.com': 'smartrecruiters', 'careers.smartrecruiters.com': 'smartrecruiters'}.get(parsed.hostname)
    board = parsed.path.strip('/')
    if platform == 'greenhouse' and board in {'embed/job_board', 'embed/job_board/js'}:
        board = dict(parse_qsl(parsed.query)).get('for', '')
    return (platform, board) if platform and re.fullmatch(r'[\w-]{1,80}', board, re.ASCII) else None


def _workday_route(url):
    """Parse only public external site and exact posting routes."""
    parsed = urlsplit(url)
    host = re.fullmatch(r'([a-z0-9-]+)\.wd\d+\.myworkdayjobs\.com', parsed.netloc)
    if parsed.scheme != 'https' or not host:
        return None
    path = re.fullmatch(r'/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]{1,80})(/job/(?:[^/?#]+/)*[^/?#]+)?/?', parsed.path)
    if not path or any(segment in {'.','..'} for segment in parsed.path.split('/')) or re.search(r'%2f|%5c|%2e|\\',parsed.path,re.I):
        return None
    root = f'https://{parsed.netloc}'
    return (root, host[1], path[1]), (path[2] or '')


def load_career_sites(workspace):
    path = workspace.path('career_sites.json')
    registry = json.loads(path.read_text(encoding='utf-8-sig')) if path.is_file() else {}
    if not isinstance(registry,dict) or any(not isinstance(urls,list) or len(urls)>6
            or any(not isinstance(url,str) or not public_link(url) for url in urls) for urls in registry.values()):
        raise ValueError('Career sites must map employer names to public HTTPS links.')
    return {_company_key(name):urls for name,urls in registry.items()}


def _job_title_link(label, job):
    title = normalize(job.title)
    label = normalize(label.replace('—', ' '))
    city = normalize(job.location.split(',')[0])
    return label == title or bool(city and ' ' + title + ' ' + city + ' ' in ' ' + label + ' ')


def _apply_label(label):
    return normalize(label) in {'apply', 'apply now', 'apply for this job', 'apply for this role', 'apply for this position'}


def _safe_redirect(url, error):
    target = urljoin(url, error.redirect_url)
    return (target if error.status in {301, 302, 303, 307, 308} and error.redirect_url
            and _public_site(target) and _origin(target) == _origin(url) and target != url else '')


def _search_url(page, url, job):
    for action, fields in page.search_forms:
        target = urljoin(url, action)
        if not _public_site(target) or _origin(target) != _origin(url):
            continue
        if not re.search(r'career|job|recruit|position', urlsplit(target).path, re.I):
            continue
        keyword = next((fields[name] for name in ('keyword', 'keywords', 'searchtext', 'search', 'q', 'query') if name in fields), '')
        if not keyword:
            continue
        scheme, host, path, query, _ = urlsplit(target)
        params = dict(parse_qsl(query))
        params[keyword] = job.title
        if job.location and 'location' in fields:
            params[fields['location']] = job.location
        return urlunsplit((scheme, host, path, urlencode(params), ''))
    return ''


class PostingResolver:
    def __init__(self, sources, *, registry=None, web_factory=None, clock=lambda: datetime.now(timezone.utc)):
        self.sources = sources
        self.registry = registry or {}
        self.clock = clock
        self.check_public_address = web_factory is None
        self.web_factory = web_factory or (lambda: PublicSource(
            transport=build_opener(NoRedirect()).open, cache_dir=sources.cache_dir, cache_seconds=900, minimum_interval=.35))
        self.web = {}
        self.robots = {}
        self.error_priorities = {RATE_LIMITED: 5, AUTH_REQUIRED: 4, DESCRIPTION_UNAVAILABLE: 3, CLOSED: 2}

    def _web(self, host):
        if host not in self.web:
            self.web[host] = self.web_factory()
        adapter = self.web[host]
        adapter.checkpoint = self.sources.checkpoint
        return adapter

    def _requests(self):
        return sum(getattr(adapter, 'network_requests', 0)
                   for adapter in (*self.sources.adapters.values(), *self.web.values()))

    def _cache_hits(self):
        return sum(getattr(adapter, 'cache_hits', 0) for adapter in (*self.sources.adapters.values(), *self.web.values()))

    def _public_endpoint(self, url):
        if not _public_site(url):
            raise DiscoveryError('The career URL is outside public employer sources.', kind='unverified destination')
        parsed = urlsplit(url)
        origin = f'https://{parsed.netloc}'
        if self.check_public_address and origin not in self.robots:
            try:
                addresses = {item[4][0] for item in getaddrinfo(parsed.hostname, 443)}
            except gaierror:
                raise DiscoveryError('The career site hostname could not be resolved.', kind='network failure') from None
            if not addresses or not all(ip_address(value).is_global for value in addresses):
                raise DiscoveryError('The career site does not resolve to a public address.', kind='unverified destination')
        adapter = self._web(parsed.hostname)
        if origin not in self.robots:
            parser = RobotFileParser()
            robots_url = origin + '/robots.txt'
            for _ in range(3):
                try:
                    text = self._web(urlsplit(robots_url).hostname).get_text(
                        robots_url, 'Career site robots policy', max_bytes=65_536)
                    parser.parse(text.splitlines())
                    break
                except DiscoveryError as error:
                    if error.status in {404, 410}:
                        parser.parse([])
                        break
                    target = _safe_redirect(robots_url, error)
                    if not target or urlsplit(target).path != '/robots.txt':
                        raise
                    robots_url = target
            else:
                raise DiscoveryError('Career site robots policy redirected repeatedly.', kind='redirect limit')
            self.robots[origin] = parser
        if not self.robots[origin].can_fetch(AGENT, url):
            raise DiscoveryError('The career site restricts automated access to this page.', kind='restricted public access',
                                 endpoint_label='Career site robots policy')
        delay = self.robots[origin].crawl_delay(AGENT)
        if delay:
            if delay > 8:
                raise DiscoveryError('The career site requires a longer crawl interval.', kind='cooldown',
                                     retry_at=self.clock() + timedelta(seconds=delay))
            adapter.minimum_interval = max(adapter.minimum_interval, delay)
        return adapter

    def _page(self, url, *, redirects=2):
        adapter = self._public_endpoint(url)
        try:
            page = CareerPage(adapter.get_text(url, 'Public employer career page', max_bytes=2_097_152))
        except DiscoveryError as error:
            target = _safe_redirect(url, error)
            if not redirects or not target:
                raise
            return self._page(target, redirects=redirects - 1)
        page.url = url
        return page

    def _workday_candidates(self, site, job):
        root, tenant, board = site
        endpoint = f'{root}/wday/cxs/{tenant}/{board}/jobs'
        adapter = self._public_endpoint(endpoint)
        city = job.location.split(',')[0].strip()
        query = ' '.join(filter(None, (job.title, city))) if city and not city.lower().startswith('remote') else job.title
        limit = 20
        payload = {'appliedFacets':{}, 'limit':limit, 'offset':0, 'searchText':query[:200]}
        response = adapter._get(endpoint,'Workday external job search',json.loads,'application/json',
                                524288,True,None,search_body=json.dumps(payload).encode())
        rows, total = response.get('jobPostings'), response.get('total')
        if not isinstance(rows,list) or type(total) is not int or len(rows)>limit or total<len(rows):
            raise DiscoveryError('Invalid Workday public job index.',kind='invalid job list')
        candidates=[]
        for row in rows:
            if not isinstance(row,dict) or normalize(row.get('title',''))!=normalize(job.title):
                continue
            path = row.get('externalPath','')
            if not isinstance(path,str) or not path.startswith('/job/'):
                continue
            url=f'{root}/{board}{path}'
            if (route := _workday_route(url)) and route[0]==site and route[1]:
                candidates.append(url)
        return set(candidates), total==len(rows)

    def _workday_posting(self, url, site, path, job):
        root, tenant, board = site
        endpoint = f'{root}/wday/cxs/{tenant}/{board}{path}'
        data = self._public_endpoint(endpoint).get_json(endpoint,'Workday external posting',bounded=True,max_bytes=524288)
        post = data['jobPostingInfo']
        title, requisition = post['title'], post['jobReqId']
        exact = post.get('externalUrl') or url
        if (_workday_route(exact)!=(site,path) or not isinstance(requisition,str)
                or not re.fullmatch(r'[A-Za-z0-9-]{1,40}',requisition)
                or not re.search(r'_'+re.escape(requisition)+r'(?:-\d+)?$',path,re.I)
                or normalize(title)!=normalize(job.title)):
            raise DiscoveryError('Workday requisition or title does not match the public posting.',kind='unverified destination')
        if post.get('canApply') is False:
            raise DiscoveryError('This Workday posting currently does not accept applications.',kind='posting unavailable')
        if post.get('canApply') is not True:
            raise DiscoveryError('Workday did not establish that the posting accepts applications.',kind='unverified destination')
        description = plain_description({'descriptionHtml':post.get('jobDescription','')})
        additional = post.get('additionalLocations') or []
        locations = list(dict.fromkeys(value for value in (post.get('location'),*additional)
                                       if isinstance(value,str) and value.strip()))
        location = '; '.join(locations)
        kind, workplace, notes = explicit_metadata(description,location,[
            ('employment type',post.get('timeType')),('workplace',post.get('remoteType'))])
        clean = urlsplit(exact)._replace(query='',fragment='').geturl()
        return DiscoveredJob(source='manual',board='workday',source_id=f'{tenant}:{board}:{requisition}',
            company=job.company,title=title,description=description,location=location,locations=locations,
            job_url=clean,apply_url=clean,employer_url=clean,employer_requisition_id=requisition,
            workplace=workplace,employment_type=kind,metadata_notes=notes,fetched_at=self.clock(),
            provenance={'verified_reviewed_application':clean,'official_metadata':'Workday external posting',
                        'recruiting_provider':'workday','recruiting_tenant':tenant,'recruiting_posting':requisition})

    def _website(self, company):
        # Wikidata's public Action API provides company website claims, not job results.
        adapter = self._web('www.wikidata.org')
        base = 'https://www.wikidata.org/w/api.php?'
        hits = adapter.get_json(base + urlencode({'action': 'wbsearchentities', 'format': 'json',
            'language': 'en', 'search': company, 'limit': 6}), 'Company website directory', bounded=True)
        ids = {entry['id'] for entry in hits.get('search', []) if _company_key(entry.get('label', '')) == _company_key(company)
               and re.fullmatch(r'Q[0-9]+', entry.get('id', ''))}
        if len(ids) != 1:
            return ''
        entity = ids.pop()
        claims = adapter.get_json(base + urlencode({'action': 'wbgetclaims', 'format': 'json', 'entity': entity,
            'property': 'P856'}), 'Company website claim', bounded=True)
        sites = {entry.get('mainsnak', {}).get('datavalue', {}).get('value', '')
                 for entry in claims.get('claims', {}).get('P856', []) if entry.get('rank') != 'deprecated'}
        sites = {url for url in sites if _public_site(url)}
        return sites.pop() if len(sites) == 1 else ''

    def _board(self, spec, job):
        adapter = self.sources.adapters[spec.source]
        adapter.checkpoint = self.sources.checkpoint
        if spec.source == 'greenhouse':
            root = _greenhouse_endpoint(spec)
            company = adapter.get_json(root, 'Greenhouse board identity', bounded=True, max_bytes=262_144)
            if _company_key(company.get('name', '')) != _company_key(job.company):
                return set()
            page = adapter.get_json(root + '/jobs', 'Greenhouse employer title search', bounded=True, max_bytes=1_048_576)
            rows = page.get('jobs', [])
            if page.get('meta', {}).get('total', len(rows)) != len(rows):
                raise DiscoveryError('Incomplete employer title index.', kind='incomplete employer index')
            return {row['absolute_url'] for row in rows if normalize(row.get('title', '')) == normalize(job.title)
                    and row.get('absolute_url') and row.get('internal_job_id', True) is not None}
        if spec.source == 'lever':
            params = {'mode': 'json', 'skip': 0, 'limit': 100}
            if spec.category:
                params['department'] = spec.category
            rows = adapter.get_json(f'https://api.lever.co/v0/postings/{spec.board}?'+urlencode(params),
                                    'Lever employer title search', bounded=True, max_bytes=2_097_152)
            if len(rows) >= 100:
                raise DiscoveryError('Incomplete employer title index.', kind='incomplete employer index')
            return {row['hostedUrl'] for row in rows if normalize(row.get('text', '')) == normalize(job.title)
                    and (not spec.category or _company_key((row.get('categories') or {}).get('department', '')) == _company_key(spec.category))
                    and row.get('hostedUrl')}
        if spec.source == 'ashby':
            response = adapter.get_json('https://api.ashbyhq.com/posting-api/job-board/' + spec.board + '?includeCompensation=true',
                                        'Ashby employer title search', bounded=True, max_bytes=8_000_000)
            return {row['jobUrl'] for row in response.get('jobs', []) if row.get('isListed') is not False
                    and normalize(row.get('title', '')) == normalize(job.title) and row.get('jobUrl')}
        url = adapter.endpoint(spec)+'?'+urlencode({'q': job.title, 'country': 'US', 'offset': 0, 'limit': 24})
        response = adapter.get_json(url, 'SmartRecruiters employer title search', bounded=True, max_bytes=524_288)
        rows = response.get('content')
        if not isinstance(rows, list) or response.get('totalFound', len(rows)) > len(rows) or len(rows) >= 24:
            raise DiscoveryError('Incomplete employer title index.', kind='incomplete employer index')
        return {f'https://jobs.smartrecruiters.com/{spec.board}/{row["id"]}' for row in rows
                if re.fullmatch(r'\d{5,25}', str(row.get('id'))) and _job_title_link(row.get('name', ''), job)}

    def _official(self, identity, company, trusted_board):
        platform, board, identifier = identity
        adapter = self.sources.adapters[platform]
        adapter.checkpoint = self.sources.checkpoint
        adapter.observed_at = None
        if platform == 'greenhouse' and not trusted_board:
            name = adapter.get_json('https://boards-api.greenhouse.io/v1/boards/' + board,
                'Greenhouse board identity', bounded=True, max_bytes=262_144).get('name', '')
            if _company_key(name) != _company_key(company):
                return None
        elif not trusted_board and platform != 'greenhouse':
            return None
        return official_posting(adapter, SourceSpec(source=platform, board=board, company=company, posting_id=identifier))

    def _career_posting(self, url, page, job):
        records = [row for row in page.data if isinstance(row, dict) and row.get('@type') == 'JobPosting']
        if len(records) != 1:
            return None
        row = records[0]
        company = (row.get('hiringOrganization') or {}).get('name', '')
        title = row.get('title', '')
        if _company_key(company) != _company_key(job.company) or normalize(title) != normalize(job.title):
            return None
        expire = row.get('validThrough', '')
        if expire and datetime.fromisoformat(expire.replace('Z', '+00:00')).date() < self.clock().date():
            raise DiscoveryError('The exact job posting has expired.', kind='posting unavailable')
        descriptions = plain_description({'descriptionHtml': row.get('description', '')})
        if len(descriptions) < 100:
            raise DiscoveryError('The public page has no complete job description.', kind='description unavailable')
        identifier = row.get('identifier') or {}
        requisition = str(identifier.get('value', '') if isinstance(identifier, dict) else identifier)
        local = row.get('jobLocation', [])
        details = []
        for item in local if isinstance(local, list) else [local]:
            address = item.get('address') or {}
            if isinstance(address, dict):
                details.append(', '.join(str(address[key]) for key in ('addressLocality', 'addressRegion', 'addressCountry') if address.get(key)))
        remote = row.get('jobLocationType') == 'TELECOMMUTE'
        countries = row.get('applicantLocationRequirements', [])
        countries = [countries] if isinstance(countries, dict) else countries
        if remote:
            details.extend('Remote - ' + item['name'] for item in countries if item.get('name'))
        location = '; '.join(filter(None, details))
        kind, workplace, notes = explicit_metadata(descriptions, location, [
            ('employment type', row.get('employmentType')), ('workplace', 'Remote' if remote else '')])
        apply = next((urljoin(url, href) for href, label in page.links
                   if _apply_label(label)
                   and _public_site(urljoin(url, href)) and _origin(urljoin(url, href)) == _origin(url)
                   and (canonical_url(urljoin(url, href)) == canonical_url(url) or requisition and requisition.casefold() in href.casefold())), '')
        if not apply:
            raise DiscoveryError('The page has no exact public application route.', kind='unverified destination')
        return job.model_copy(update={'company': company, 'title': title, 'description': descriptions, 'description_quality': 'full',
            'location': location, 'locations': list(filter(None, details)), 'workplace': workplace, 'metadata_notes': notes,
            'employment_type': kind, 'job_url': url, 'employer_url': url, 'apply_url': apply, 'employer_requisition_id': requisition,
            'fetched_at': self.clock(), 'provenance': {'verified_reviewed_manual': url, 'official_metadata': 'Public employer JobPosting'}})

    def resolve(self, job, approved_boards):
        now = self.clock()
        if not retry_due(job, now):
            return job
        before = self._requests()
        cached_before = self._cache_hits()
        errors = []
        transient_errors = []
        def outcome(status, *, reason='', error=None):
            return _outcome(job, status, now, reason=reason, error=error, attempts=self._requests() - before,
                            cache_hits=self._cache_hits() - cached_before, errors=transient_errors + errors)
        def attempt(work, *, bound=False, retried=False):
            try:
                return work()
            except DiscoveryError as error:
                status = (RATE_LIMITED if error.kind in {'rate limited', 'cooldown'} else
                          AUTH_REQUIRED if error.status in {401, 403} else
                          CLOSED if bound and (error.status in {404, 410} or error.kind == 'posting unavailable') else
                          DESCRIPTION_UNAVAILABLE if error.kind in {'description unavailable', 'invalid official posting metadata'} else
                          DESTINATION_UNRESOLVED)
                if error.kind == 'network failure' and error.endpoint_label and not retried:
                    transient_errors.append((status, error))
                    return attempt(work, bound=bound, retried=True)
                errors.append((status, error))
            except (ValueError, TypeError, AttributeError, KeyError):
                errors.append((DESTINATION_UNRESOLVED, DiscoveryError('Public employer metadata was incomplete.')))
            return None

        hint = job.provenance.get('official_hint', '')
        supplied = job.provenance.get('resolution_candidate', '')
        career = self.registry.get(_company_key(job.company), [])
        workday_sites = {route[0] for url in career if (route := _workday_route(url))}
        workday_links = {url for url in career if (route := _workday_route(url)) and route[1]}
        departments = {identity: department for url in career if (identity := _board_identity(url))
                       and identity[0] == 'lever' and (department := dict(parse_qsl(urlsplit(url).query)).get('department'))
                       and len(department) <= 80 and _company_key(department) == _company_key(job.company)}
        boards = {(spec.source, spec.board) for spec in approved_boards
                  if spec.source in ATS and _company_key(spec.company) == _company_key(job.company) and not spec.posting_id}
        boards.update(board for url in career if (board := _board_identity(url)))
        candidates = {url for url in (hint, supplied) if _public_site(url) and (official_identity(url)
                      or any(_origin(url) == _origin(root) and not _board_identity(root) for root in career))}
        employer_links = set()
        linked_pages = {}
        pages = [url for url in career if not _board_identity(url) and not _workday_route(url)]
        if not pages and not boards and not candidates and not workday_sites:
            if website := attempt(lambda: self._website(job.company)):
                pages.append(website)
        visited = set()
        for url in pages:
            if url in visited or len(visited) >= 3:
                continue
            visited.add(url)
            page = attempt(lambda: self._page(url))
            if not page:
                continue
            page_url = page.url
            if (search := _search_url(page, url, job)) and search not in pages and not any(
                    urlsplit(candidate).hostname == urlsplit(search).hostname for candidate in visited - {url}):
                pages.insert(pages.index(url) + 1, search)
            for href, label in page.links:
                target = urljoin(page_url, href)
                if not _public_site(target):
                    continue
                if workday := _workday_route(target):
                    if not workday[1] or _job_title_link(label, job):
                        workday_sites.add(workday[0])
                        if workday[1]:
                            workday_links.add(target)
                    continue
                if board := _board_identity(target):
                    boards.add(board)
                elif _job_title_link(label, job) and (_origin(target) == _origin(page_url) or official_identity(target)
                        or any(_origin(target) == _origin(root) for root in career)):
                    candidates.add(target)
                    if identity := official_identity(target):
                        employer_links.add(identity)
                    elif _origin(target) == _origin(page_url) or any(_origin(target) == _origin(root) for root in career):
                        linked_pages[target] = None
                elif (_origin(target) == _origin(page_url) or _origin(target).endswith('.' + _origin(page_url))
                      or any(_origin(target) == _origin(root) for root in career)) and target not in pages and normalize(label) in {
                        'careers', 'jobs', 'view all jobs', 'search jobs', 'search open roles', 'open positions',
                        'view open positions', 'view open roles', 'search open positions', 'see open roles',
                        'search all opportunities', 'apply now'} and len(pages) < 6:
                    pages.append(target)
        for url in list(linked_pages)[:5]:
            page = attempt(lambda: self._page(url))
            if not page:
                continue
            linked_pages[url] = page
            for href, label in page.links:
                target = urljoin(page.url, href)
                if _apply_label(label) and (workday := _workday_route(target)) and workday[1]:
                    workday_sites.add(workday[0])
                    workday_links.add(target)
                if _apply_label(label) and (identity := official_identity(target)):
                    employer_links.add(identity)
                    candidates.add(target)
        for platform, board in sorted(boards)[:3]:
            if platform not in self.sources.adapters:
                continue
            spec = SourceSpec(source=platform, board=board, company=job.company, category=departments.get((platform, board), ''))
            candidates.update(attempt(lambda: self._board(spec, job)) or ())
        incomplete_workday = False
        for url in (hint, supplied):
            if (workday := _workday_route(url)) and workday[0] in workday_sites and workday[1]:
                workday_links.add(url)
        for site in sorted(workday_sites)[:2]:
            if any(_workday_route(url)[0]==site for url in workday_links):
                continue
            result = attempt(lambda: self._workday_candidates(site,job))
            if result:
                urls, complete = result
                workday_links.update(urls)
                incomplete_workday |= not complete
        candidates.update(workday_links)
        identities = {official_identity(url) or _workday_route(url) or canonical_url(url): url
                      for url in sorted(candidates) if _public_site(url)}
        if len(identities) > 5:
            return outcome(MULTIPLE, reason='More than five employer candidates have the same title.')
        matches, nearby = [], []
        for identity, url in identities.items():
            exact_link = bool(hint and (official_identity(hint) or _workday_route(hint)) == identity)
            if workday := _workday_route(url):
                if url not in workday_links:
                    continue
                posting = attempt(lambda: self._workday_posting(url,*workday,job),bound=exact_link)
            elif isinstance(identity, tuple):
                if identity[0] not in self.sources.adapters:
                    continue
                posting = attempt(lambda: self._official(identity, job.company,
                    identity[:2] in boards or identity in employer_links), bound=exact_link)
            else:
                page = linked_pages.get(url)
                if url in linked_pages and page is None:
                    continue
                if page and any(_apply_label(label) and official_identity(urljoin(page.url, href)) in employer_links
                                for href, label in page.links):
                    continue
                posting = attempt(lambda: self._career_posting(url, page or self._page(url), job), bound=False)
            if posting is None:
                continue
            if (_company_key(posting.company) == _company_key(job.company) and normalize(posting.title) == normalize(job.title)
                    and (not posting.location or posting.workplace not in {'OnSite', 'Hybrid'} or _same_location(job, posting))):
                nearby.append(posting)
            if evidence := _match(job, posting, exact_link=exact_link):
                matches.append((posting, evidence))
        linked = [(posting, evidence) for posting, evidence in matches if evidence == 'Employer link from the alert']
        strong = linked or [(posting, evidence) for posting, evidence in matches if not evidence.startswith('Unique exact')]
        if len(strong) == 1 or len(matches) == 1 and len(nearby) == 1 and not errors and not incomplete_workday:
            posting, evidence = (strong or matches)[0]
            if posting.description_quality != 'full' or len(posting.description) < 100:
                return outcome(DESCRIPTION_UNAVAILABLE)
            if not posting.apply_url:
                return outcome(DESTINATION_UNRESOLVED)
            if posting.expires_at and posting.expires_at <= now:
                return outcome(CLOSED)
            provenance = {**posting.provenance, 'discovery_url': job.job_url, 'discovery_source': job.source_attribution,
                'linkedin_job_id': job.provenance.get('linkedin_job_id', ''), 'official_verification': FOUND,
                'official_verification_reason': evidence, 'official_verification_checked_at': now.isoformat(),
                'official_verification_requests': str(self._requests() - before),
                'official_verification_cache_hits': str(self._cache_hits() - cached_before),
                'official_verification_version': RESOLVER_VERSION}
            if (route := official_identity(posting.apply_url)) and route == official_identity(posting.job_url):
                provider, tenant, posting_id = route
                provenance.update(recruiting_brand=job.company, recruiting_provider=provider,
                                  recruiting_tenant=tenant.casefold(), recruiting_posting=posting_id)
            if transient_errors or errors:
                trace = outcome(FOUND).provenance.get('official_verification_errors')
                provenance['official_verification_errors'] = trace
            metadata = {}
            if posting.employment_type == 'Unknown' and job.employment_type != 'Unknown' and (posting, evidence) in strong:
                metadata = {'employment_type': job.employment_type, 'metadata_notes': [
                    *posting.metadata_notes, 'Employment type corroborated by the matched source listing.']}
            return posting.model_copy(update={'source_attribution': job.source_attribution, 'provenance': provenance, **metadata})
        if len(matches) > 1 or len(nearby) > 1 or incomplete_workday and matches:
            return outcome(MULTIPLE, reason='The employer lists several matching titles without enough evidence to distinguish them.')
        status, error = max(errors, key=lambda item: self.error_priorities.get(item[0], 0)) if errors else (DESTINATION_UNRESOLVED, None)
        reason = str(error) if error else 'Public employer sources supplied no posting that could be bound to this alert.'
        return outcome(status, reason=reason, error=error)
