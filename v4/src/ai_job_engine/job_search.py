"""Targeted public search and read-only verification of supported ATS postings."""
from datetime import datetime, time, timezone
from html import unescape
import os
import re
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener
from uuid import UUID

from .discovery import (DiscoveryError, PublicSource, canonical_url, employment, normalize_greenhouse,
                        normalize_lever, normalize_posting, plain_description, source_date)
from .models import DiscoveredJob, SourceSpec
from .manual_opportunity import public_link
from .qualification_policy import clearly_unrelated_title, normalize


DATA_SEARCH_TERMS = (
    'data engineer', 'analytics engineer', 'ETL engineer', 'ELT engineer', 'data pipeline engineer',
    'data integration engineer', 'Python SQL engineer', 'data platform engineer',
    'data automation engineer', 'Python backend engineer',
)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def adzuna_credentials():
    return os.getenv('ADZUNA_APP_ID', '').strip(), os.getenv('ADZUNA_APP_KEY', '').strip()


def search_plan(preferences, *, now=None, adzuna=None, operational=False):
    """Build a small plan from the saved preferences without changing the profile."""
    from .job_intake import JOB_BOARDS
    alerts = ([SourceSpec(source='job_alert',board=board,company=JOB_BOARDS[board],max_pages=1)
               for board in sorted(set(preferences.job_alert_providers))] if preferences.discover_job_alerts else [])
    if operational:
        sources = list(alerts)
        if any(city.casefold() in {'nyc','new york','new york city'} for group in preferences.location_priorities for city in group):
            sources.append(SourceSpec(source='nyc',board='external-data',company='NYC Open Data',max_pages=1))
        return preferences.model_copy(update={'sources':[spec for spec in sources if spec.source not in preferences.disabled_sources]})
    if preferences.career_focus != 'engineering_transition':
        sources = alerts + [spec for spec in preferences.sources if spec.source != 'job_alert']
        return preferences.model_copy(update={'sources':[s for s in sources if s.source not in preferences.disabled_sources][:60]})
    now = now or datetime.now(timezone.utc)
    day = int(now.timestamp()) // 86400
    sources = []
    if any(city.casefold() in {'nyc','new york','new york city'} for group in preferences.location_priorities for city in group):
        sources.append(SourceSpec(source='nyc',board='external-data',company='NYC Open Data',max_pages=1))
    if preferences.include_us_remote:
        skill_queries=('ETL data integration','Python SQL pipelines','data automation engineer',
                       'backend data engineer','data pipeline engineer','ELT engineer')
        for board, query, seniority in (
            ('data-engineering','data engineer','Entry-level,Mid-level'),
            ('analytics-engineering','analytics engineer','Entry-level,Mid-level'),
            ('data-platform','data platform engineer',''),
            ('data-skills',skill_queries[day % len(skill_queries)],''),
        ):
            sources.append(SourceSpec(source='himalayas',board=board,company='Himalayas',query=query,
                category='full-time',seniority=seniority,max_pages=2))
        sources.extend([
            SourceSpec(source='jobicy',board='search-us',company='Jobicy',query='data engineer',category='engineering'),
            SourceSpec(source='remotive',board='search-us',company='Remotive',query='data engineer',category='software-dev'),
        ])
    enabled = adzuna if adzuna is not None else all(adzuna_credentials())
    if enabled:
        locations = {
            'arlington':'Arlington, VA','atlanta':'Atlanta, GA','austin':'Austin, TX','boston':'Boston, MA',
            'chicago':'Chicago, IL','denver':'Denver, CO','hoboken':'Hoboken, NJ','jersey city':'Jersey City, NJ',
            'los angeles':'Los Angeles, CA','northern virginia':'Northern Virginia','nyc':'New York, NY',
            'philadelphia':'Philadelphia, PA','san francisco':'San Francisco, CA','seattle':'Seattle, WA',
            'washington dc':'Washington, DC',
        }
        for tier, group in enumerate(preferences.location_priorities):
            selected = [locations.get(city.casefold(),city) for city in group if city.casefold() in locations or not city.casefold().startswith('northern ')]
            for position, location in enumerate(selected):
                term=DATA_SEARCH_TERMS[(day+tier+position) % len(DATA_SEARCH_TERMS)]
                sources.append(SourceSpec(source='adzuna',board=f'search-{tier}-{position}',company='Adzuna',
                                          query=term,location=location,max_pages=1))
            if tier==1 and preferences.include_us_remote:
                sources.append(SourceSpec(source='adzuna',board='search-remote',company='Adzuna',
                                          query=DATA_SEARCH_TERMS[day % len(DATA_SEARCH_TERMS)]+' remote',max_pages=1))
    sources[0:0] = alerts
    for platform, size in (('greenhouse',8),('lever',5),('ashby',6),('smartrecruiters',5)):
        boards=[board for board in preferences.sources if board.source==platform]
        if platform == 'smartrecruiters':
            registered = {board.board.casefold() for board in boards}
            boards += [SourceSpec(source=platform,board=board,company=company,query='data engineer',max_pages=1)
                       for board,company in [('Visa','Visa'),('NBCUniversal3','NBCUniversal'),('BoschGroup','Bosch Group'),
                                             ('AECOM2','AECOM'),('Experian','Experian')] if board.casefold() not in registered]
        if boards:
            start=(day*size) % len(boards)
            sources.extend(board.model_copy(update={'max_pages':1}) for board in (boards[start:]+boards[:start])[:size])
    if preferences.include_us_remote:
        sources.extend(board for board in preferences.sources if board.source=='remoteok')
    return preferences.model_copy(update={'sources':[s for s in sources if s.source not in preferences.disabled_sources][:60]})


def official_identity(value):
    """Accept an exact official supported posting, never an aggregator redirect."""
    try:
        parsed=urlsplit(canonical_url(value))
        if parsed.hostname=='job-boards.greenhouse.io':
            found=re.fullmatch(r'/([\w-]{1,80})/jobs/([0-9]{1,25})',parsed.path,re.ASCII)
            if found:return 'greenhouse',found[1],found[2]
        if parsed.hostname=='jobs.lever.co':
            found=re.fullmatch(r'/([\w-]{1,80})/([a-fA-F0-9-]{36})',parsed.path,re.ASCII)
            if found:return 'lever',found[1],str(UUID(found[2]))
        if identity := _ashby_identity(value):
            return 'ashby', *identity
        if parsed.hostname=='jobs.smartrecruiters.com':
            found=re.fullmatch(r'/([\w-]{1,80})/(\d{5,25})(?:-[^/]+)?',parsed.path,re.ASCII)
            if found:return 'smartrecruiters',found[1],found[2]
    except (ValueError,AttributeError,TypeError):
        pass
    return None


def _company_key(name):
    name=re.sub(r'(?:[ .,-]+(?:inc|llc|ltd|corp|corporation|limited|plc)[.]?)$', '', name.casefold())
    return re.sub(r'[^a-z0-9]','',name)


def manual_source(url, approved_boards):
    identity=official_identity(url)
    if not identity:
        raise ValueError('Paste the posting details and confirm its application route for sites without a supported public lookup.')
    source,board,posting_id=identity
    known=next((spec for spec in approved_boards if (spec.source,spec.board)==(source,board)),None)
    company=known.company if known else board
    return SourceSpec(source=source,board=board,company=company,posting_id=posting_id,max_pages=1)


def _application_hint(posting):
    for key in ('application_url','apply_url','applicationLink','employer_url'):
        identity=official_identity(posting.get(key))
        if identity:
            return canonical_url(posting[key])
    return ''


def _publisher_application(posting):
    for key in ('application_url','apply_url','applicationLink','employer_url'):
        url=public_link(posting.get(key))
        if url and urlsplit(url).hostname not in {'jobicy.com','remotive.com','adzuna.com','www.adzuna.com'}:
            return url
    return ''


def _description(raw, *, snippet=False):
    body=plain_description({'descriptionHtml':raw}) if isinstance(raw,str) else ''
    if len(body)<30:
        return 'Complete job description is unavailable from this source.', 'unavailable'
    return body, 'snippet' if snippet else 'full'


def normalize_jobicy(posting,spec,fetched_at):
    listing=canonical_url(posting['url'])
    if urlsplit(listing).hostname not in {'jobicy.com','www.jobicy.com'}:
        raise ValueError('Expected the canonical Jobicy listing URL.')
    body,quality=_description(posting.get('jobDescription'))
    geo=posting.get('jobGeo') or ''
    country=re.fullmatch(r'us(?:a)?|united states(?: of america)?(?: only)?',geo.strip(),re.I)
    location='Remote - United States' if country else geo
    kinds=posting.get('jobType')
    if not isinstance(kinds,list):kinds=[kinds]
    types={employment(kind) for kind in kinds}
    salary=''
    if posting.get('salaryCurrency')=='USD' and (posting.get('salaryPeriod') or '').casefold() in {'yearly','annual','year'}:
        salary=' - '.join(f'${int(x):,}' for x in (posting.get('salaryMin'),posting.get('salaryMax')) if isinstance(x,(int,float)) and x>0)
    apply=_publisher_application(posting)
    return DiscoveredJob(source='jobicy',source_id=str(posting['id']),board=spec.board,company=posting['companyName'],
        title=posting['jobTitle'],description=body,description_quality=quality,location=location,locations=[location],
        countries=['US'] if country else [],workplace='Remote',
        remote_scope='Worldwide' if normalize(geo) in {'anywhere','worldwide'} else 'Countries' if country else 'Unknown',
        employment_type=types.pop() if len(types)==1 else 'Unknown',job_url=listing,apply_url=apply or listing,
        published_at=source_date(posting.get('pubDate')),publication_basis='Jobicy board publication, not employer original',
        fetched_at=fetched_at,salary=salary,source_attribution='Jobicy · '+listing,
        provenance={'discovery_source':'Jobicy','discovery_url':listing,'official_hint':_application_hint(posting),
                    **({'manual_application':'publisher supplied'} if apply else {})})


def normalize_adzuna(posting,spec,fetched_at):
    listing=canonical_url(posting['redirect_url'])
    if urlsplit(listing).hostname not in {'adzuna.com','www.adzuna.com'}:
        raise ValueError('Expected an Adzuna US listing link.')
    body,quality=_description(posting.get('description'),snippet=True)
    location=(posting.get('location') or {}).get('display_name') or ''
    salary=''
    if posting.get('salary_is_predicted') in (0,'0',False):
        salary=' - '.join(f'${int(x):,}' for x in (posting.get('salary_min'),posting.get('salary_max')) if isinstance(x,(int,float)) and x>0)
    return DiscoveredJob(source='adzuna',source_id=str(posting['id']),board=spec.board,
        company=posting['company']['display_name'],title=unescape(posting['title']),description=body,
        description_quality=quality,location=location,locations=[location],workplace='Unknown',
        employment_type=employment(posting.get('contract_time')),job_url=listing,apply_url=listing,
        published_at=source_date(posting.get('created')),publication_basis='Adzuna listing date, not employer original',
        fetched_at=fetched_at,salary=salary,source_attribution='Jobs by Adzuna · '+listing,
        provenance={'discovery_source':'Jobs by Adzuna','discovery_url':listing,'official_hint':_application_hint(posting)})


class JobicySource(PublicSource):
    def fetch_slice(self,spec,offset,limit,prioritize):
        params={'count':limit,'geo':'usa','tag':spec.query}
        if spec.category:params['industry']=spec.category
        endpoint='https://jobicy.com/api/jobs?'+urlencode(params)
        payload=self.get_json(endpoint,'Jobicy search',max_bytes=524_288,bounded=True)
        postings=payload.get('jobs') if isinstance(payload,dict) and payload.get('success') is not False else None
        if not isinstance(postings,list) or len(postings)>limit:
            raise DiscoveryError('Jobicy returned an invalid or oversized result.')
        return self.result(postings,spec,endpoint,normalize_jobicy)


class AdzunaSource(PublicSource):
    def __init__(self, *, transport=None, **options):
        super().__init__(transport=transport or build_opener(NoRedirect()).open, **options)

    def fetch_slice(self,spec,offset,limit,prioritize):
        app_id,app_key=adzuna_credentials()
        if not app_id or not app_key:
            return self.result([],spec,'https://api.adzuna.com',normalize_adzuna).model_copy(update={'status':'not configured'})
        endpoint='https://api.adzuna.com/v1/api/jobs/us/search/1'
        params={'what':spec.query,'results_per_page':limit,'full_time':1,'max_days_old':14}
        if spec.location:params['where']=spec.location
        try:
            payload=self.get_json(endpoint+'?'+urlencode({**params,'app_id':app_id,'app_key':app_key}),
                                  'Adzuna search',max_bytes=262_144,bounded=True)
        except ValueError:
            raise DiscoveryError('Adzuna search could not be read.') from None
        postings=payload.get('results') if isinstance(payload,dict) else None
        if not isinstance(postings,list) or len(postings)>limit:
            raise DiscoveryError('Adzuna returned an invalid or oversized result.')
        # Credential-bearing query strings are never written to observations.
        return self.result(postings,spec,endpoint+'?'+urlencode(params),normalize_adzuna)


NYC_DATA = 'https://data.cityofnewyork.us/resource/kpav-sd4t.json'


def _nyc_date(value, end=False):
    if not value:
        return None
    try:
        calendar=datetime.fromisoformat(value).date()
    except ValueError:
        try:
            calendar=datetime.strptime(value,'%d-%b-%Y').date()
        except ValueError:
            return None
    return datetime.combine(calendar,time.max if end else time.min,tzinfo=timezone.utc)


def _nyc_sections(text):
    """Restore paragraph boundaries in NYC's plain-text bullet and heading fields."""
    text=re.sub(r'[ \t]*[•▪●][ \t]*','\n',text)
    return re.sub(r'\b((?:key|primary) responsibilities|(?:minimum|required|preferred) qualifications|mandatory skills|preferred skills)(?:[ \t]*:[ \t]*|[ \t]*(?=\n|$))',
                  r'\n\1\n',text,flags=re.I)


def normalize_nyc(row,spec,fetched_at):
    identifier=str(row['job_id'])
    if not identifier.isdecimal() or row.get('posting_type','').casefold()!='external':
        raise ValueError('Expected an external NYC job record.')
    listing=NYC_DATA+'?'+urlencode({'job_id':identifier})
    duties,quality=_description(_nyc_sections(row.get('job_description') or ''))
    description='\n'.join([duties,'Qualifications',_nyc_sections(row.get('minimum_qual_requirements') or ''),
                           'Preferred qualifications',_nyc_sections(row.get('preferred_skills') or ''),
                           row.get('residency_requirement') or ''])
    work_locations=list(dict.fromkeys(filter(None,[row.get('work_location'),row.get('work_location_1')])))
    published_location='; '.join(work_locations)
    location=published_location
    if re.search(r'\b(?:New York(?:,?\s+NY|\s+City)|NYC|Manhattan|Brooklyn|Queens|Bronx|Staten Island|10[0-4]\d{2}|11[2346]\d{2})\b',location,re.I):
        location='New York, NY'
    elif work_locations and all(re.match(r'^\s*\d+(?:-\d+)?\s', address) for address in work_locations):
        # Keep address-only records for location verification without assigning a borough.
        location=''
    full=str(row.get('full_time_part_time_indicator','')).casefold() in {'f','full-time','full time'}
    directions=row.get('to_apply') or ''
    residency=row.get('residency_requirement') or ''
    obligation=re.search(r'\bresidenc\w+\b.{0,50}\b(?:required|mandatory)\b',residency,re.I)
    exception=re.search(r'\bresidenc\w+\b.{0,24}\bnot required\b',residency,re.I)
    apply=next((url for item in re.findall(r'https://[^\s<>"\']+',directions)
                if (url:=public_link(item.rstrip('.,);'))) and urlsplit(url).hostname=='cityjobs.nyc.gov'
                and urlsplit(url).path.startswith('/job/') and re.search(r'/job/[^/?]+',urlsplit(url).path)), '')
    salary=''
    if str(row.get('salary_frequency','')).casefold()=='annual':
        salary=' - '.join(f'${float(row[key]):,.0f}' for key in ('salary_range_from','salary_range_to') if row.get(key))
    posted=_nyc_date(row.get('posting_date'))
    return DiscoveredJob(source='nyc',source_id=identifier,board=spec.board,company=row['agency'],
        title=row['business_title'],description=description,description_quality=quality,location=location,
        locations=[location],employment_type='FullTime' if full else 'Unknown',
        job_url=listing,apply_url=apply,employer_url=apply or listing,employer_requisition_id=identifier,
        published_at=posted,original_posted_at=posted,original_posting_evidence='City of New York public posting date' if posted else '',
        expires_at=_nyc_date(row.get('post_until'),end=True),fetched_at=fetched_at,salary=salary,
        source_attribution='NYC Open Data · '+listing,provenance={'discovery_source':'NYC Open Data','discovery_url':listing,
        'official_record':'NYC Open Data','application_instructions':directions[:1200],
        'published_work_location':published_location,
        **({'residency_review':'Verify the employer residency condition before applying.'} if obligation and not exception else {})})


class NYCJobsSource(PublicSource):
    def fetch_slice(self,spec,offset,limit,prioritize):
        titles=('data engineer','analytics engineer','etl','data integration','data platform','database developer')
        roles=' OR '.join("lower(business_title) like '%"+term+"%'" for term in titles)
        pipeline="lower(job_description) like '%data pipeline%' AND (lower(job_description) like '%sql%' OR lower(job_description) like '%python%')"
        where="posting_type='External' AND full_time_part_time_indicator='F' AND ("+roles+" OR ("+pipeline+"))"
        endpoint=NYC_DATA+'?'+urlencode({'$where':where,'$order':'posting_date DESC, job_id DESC','$offset':offset,'$limit':limit})
        rows=self.get_json(endpoint,'NYC jobs search',max_bytes=524_288,bounded=True)
        if not isinstance(rows,list) or len(rows)>limit:
            raise DiscoveryError('NYC returned an invalid or oversized result.')
        return self.result(rows,spec,endpoint,normalize_nyc)


def _greenhouse_endpoint(spec):
    return f'https://boards-api.greenhouse.io/v1/boards/{spec.board}'


def _ashby_identity(value):
    try:
        parsed=urlsplit(canonical_url(value))
        found=re.fullmatch(r'/([\w-]{1,80})/([a-fA-F0-9-]{36})(?:/application)?',parsed.path,re.ASCII)
        if parsed.hostname=='jobs.ashbyhq.com' and found:
            return found[1],str(UUID(found[2]))
    except (ValueError,AttributeError,TypeError):
        pass
    return None


def verification_failure(job, reason, error=None):
    provenance = {**job.provenance, 'official_verification': reason}
    if error is not None:
        if error.status:
            provenance['official_verification_http'] = str(error.status)
        if error.endpoint_label:
            provenance['official_verification_endpoint'] = error.endpoint_label
        if error.retry_at:
            provenance['official_verification_retry_at'] = error.retry_at.isoformat()
    return job.model_copy(update={'provenance': provenance})


def _verify_ashby(source,job,approved):
    identity=_ashby_identity(job.apply_url)
    adapter=source.adapters.get('ashby')
    if not identity or not adapter:return verification_failure(job, 'official lookup unavailable')
    board,_=identity
    if _company_key(board)!=_company_key(job.company) and not any(
        spec.source=='ashby' and spec.board==board and _company_key(spec.company)==_company_key(job.company) for spec in approved
    ):
        return verification_failure(job, 'employer board did not match')
    adapter.checkpoint=source.checkpoint
    adapter.observed_at=None
    try:
        page=adapter.get_json(f'https://api.ashbyhq.com/posting-api/job-board/{board}',
                              'Ashby official posting lookup',max_bytes=524_288,bounded=True)
        rows=page.get('jobs') if isinstance(page,dict) else None
        if not isinstance(rows,list):return verification_failure(job, 'invalid official job list')
        matches=[row for row in rows if isinstance(row,dict) and row.get('isListed') is not False
                 and _ashby_identity(row.get('jobUrl'))==identity
                 and _ashby_identity(row.get('applyUrl'))==identity
                 and normalize(row.get('title') or '')==normalize(job.title)]
        if len(matches)!=1:return verification_failure(job, 'exact listed posting could not be matched')
        spec=SourceSpec(source='ashby',board=board,company=job.company)
        official=normalize_posting(matches[0],spec,adapter.observed_at or adapter.clock())
    except DiscoveryError as error:
        return verification_failure(job, error.kind, error)
    except (ValueError,AttributeError,TypeError,KeyError):
        return verification_failure(job, 'invalid official posting metadata')
    return official.model_copy(update={'apply_url':job.apply_url,'employer_url':official.job_url,
        'source_attribution':job.source_attribution,'expires_at':job.expires_at,
        'provenance':{**official.provenance,'discovery_url':job.job_url,'official_metadata':'Ashby posting API',
            'discovery_source':job.provenance.get('discovery_source',''),'manual_application':'publisher supplied',
            'verified_manual_platform':'Ashby'}})


def official_posting(adapter,spec):
    """Fetch one posting from the provider's official public JSON endpoint."""
    if spec.source == 'smartrecruiters':
        return adapter.exact_posting(spec)
    if spec.source == 'ashby':
        page = adapter.get_json('https://api.ashbyhq.com/posting-api/job-board/'+spec.board+'?includeCompensation=true',
                                'Ashby exact posting lookup',max_bytes=8_000_000,bounded=True)
        jobs = page.get('jobs') if isinstance(page,dict) else None
        match = [job for job in jobs or [] if isinstance(job,dict) and job.get('isListed') is not False
                 and _ashby_identity(job.get('jobUrl'))==(spec.board,spec.posting_id)
                 and _ashby_identity(job.get('applyUrl'))==(spec.board,spec.posting_id)]
        if len(match) != 1:
            raise DiscoveryError('Ashby could not verify the exact public posting.',kind='posting unavailable')
        if spec.company == spec.board:
            # The board slug alone is not an employer name for a new import.
            org = match[0].get('companyName') or page.get('name')
            if not org:
                raise DiscoveryError('Supply the employer name and posting details for this unregistered Ashby board.',
                                     kind='employer identity unverified')
            spec = spec.model_copy(update={'company':org})
        job = normalize_posting(match[0],spec,adapter.observed_at or adapter.clock())
        return job.model_copy(update={'employer_url':job.job_url,
                                     'provenance':{**job.provenance,'official_metadata':'Ashby posting API'}})
    if spec.source=='greenhouse':
        base=_greenhouse_endpoint(spec)
        if spec.company==spec.board:
            board=adapter.get_json(base,'Greenhouse board identity',max_bytes=262_144,bounded=True)
            company=board.get('name') if isinstance(board,dict) else None
            if not company:raise DiscoveryError('Greenhouse did not identify the employer board.')
            spec=spec.model_copy(update={'company':company})
        endpoint=f'{base}/jobs/{spec.posting_id}'
        normalizer=normalize_greenhouse
    else:
        endpoint=f'https://api.lever.co/v0/postings/{spec.board}/{spec.posting_id}?mode=json'
        normalizer=normalize_lever
    payload=adapter.get_json(endpoint,'Official posting details',max_bytes=262_144,bounded=True)
    if not isinstance(payload,dict) or str(payload.get('id'))!=spec.posting_id:
        raise DiscoveryError('The official posting ID could not be verified.', kind='posting identity mismatch',
                             endpoint_label='Official posting details')
    if spec.source=='greenhouse' and 'internal_job_id' in payload and payload['internal_job_id'] is None:
        raise DiscoveryError('The employer posting is no longer listed.', kind='posting unavailable',
                             endpoint_label='Official posting details')
    try:
        job=normalizer(payload,spec,adapter.observed_at or adapter.clock())
    except (ValueError,TypeError,AttributeError,KeyError):
        raise DiscoveryError('The official posting description or application URL is unavailable.',
                             kind='invalid official posting metadata', endpoint_label='Official posting details') from None
    if official_identity(job.job_url)!=(spec.source,spec.board,spec.posting_id) or official_identity(job.apply_url)!=(spec.source,spec.board,spec.posting_id):
        raise DiscoveryError('The official posting and application identities do not match.',
                             kind='posting identity mismatch', endpoint_label='Official posting details')
    provenance = {**job.provenance, 'official_metadata': 'Official posting details'}
    organization = payload.get('hiringOrganization')
    organization = organization if isinstance(organization, dict) else {}
    parent = organization.get('parentOrganization')
    parent = parent if isinstance(parent, dict) else {}
    names = {'organization': organization.get('name') or payload.get('companyName'), 'parent': parent.get('name')}
    provenance.update({'recruiting_' + key: value.strip() for key, value in names.items()
                       if isinstance(value, str) and 0 < len(value.strip()) <= 200})
    return job.model_copy(update={'employer_url':job.job_url,'source_attribution':job.source.title()+' · '+job.job_url,
                                  'provenance':provenance})


def resolve_official(source,job,approved_boards):
    """Find one exact official posting. Keep ambiguous results as market leads."""
    if job.source=='nyc' or clearly_unrelated_title(job.title):return job
    if _ashby_identity(job.apply_url):
        return _verify_ashby(source,job,approved_boards)
    company=_company_key(job.company)
    known=[spec for spec in approved_boards if spec.source in {'greenhouse','lever'} and _company_key(spec.company)==company]
    hint=official_identity(job.provenance.get('official_hint',''))
    if job.source=='himalayas':
        hint=official_identity(job.apply_url)
        if not hint:
            return verification_failure(job, 'publisher listing supplied no exact employer link')
    if hint:
        platform,board,posting_id=hint
        registered=next((spec for spec in known if (spec.source,spec.board)==(platform,board)),None)
        if not registered and platform=='lever' and _company_key(board)!=company:
            return verification_failure(job, 'employer board did not match')
        spec=SourceSpec(source=platform,board=board,posting_id=posting_id,
                        company=registered.company if registered else board if platform=='greenhouse' else job.company)
    elif len(known)==1:
        spec=known[0]
    elif not known and 2<=len(company)<=80:
        # Probe only this result's employer. The board must independently
        # identify the same company before we read its posting index.
        spec=SourceSpec(source='greenhouse',board=company,company=company)
    else:
        return verification_failure(job, 'employer board could not be matched uniquely')
    adapter=source.adapters.get(spec.source)
    if not adapter:return verification_failure(job, 'official lookup unavailable')
    adapter.checkpoint=source.checkpoint
    adapter.observed_at=None
    try:
        if not spec.posting_id:
            if not known:
                board_info=adapter.get_json(_greenhouse_endpoint(spec),'Greenhouse board identity',max_bytes=262_144,bounded=True)
                company_name=board_info.get('name','') if isinstance(board_info,dict) else ''
                if _company_key(company_name)!=company:
                    return verification_failure(job, 'employer board did not match')
                spec=spec.model_copy(update={'company':company_name})
            if spec.source=='lever':
                records=adapter.get_json(f'https://api.lever.co/v0/postings/{spec.board}?mode=json&skip=0&limit=5',
                                         'Lever title lookup',max_bytes=524_288,bounded=True)
                # A partial sample cannot establish title uniqueness.
                if not isinstance(records,list) or len(records)>=5:
                    return verification_failure(job, 'bounded board lookup could not establish a unique match')
            else:
                page=adapter.get_json(_greenhouse_endpoint(spec)+'/jobs','Greenhouse title index',max_bytes=1_048_576,bounded=True)
                records=page.get('jobs') if isinstance(page,dict) else None
            if not isinstance(records,list):return verification_failure(job, 'invalid official job list')
            if spec.source=='lever':
                ids={identity[2] for row in records if isinstance(row,dict)
                     and normalize(row.get('text') or '')==normalize(job.title)
                     and (identity:=official_identity(row.get('hostedUrl'))) and identity[:2]==('lever',spec.board)}
            else:
                ids={str(row['id']) for row in records if isinstance(row,dict) and str(row.get('id','')).isdigit()
                     and ('internal_job_id' not in row or row['internal_job_id'] is not None)
                     and normalize(row.get('title') or '')==normalize(job.title)}
            if len(ids)!=1:return verification_failure(job, 'exact listed posting could not be matched')
            spec=spec.model_copy(update={'posting_id':ids.pop()})
        verified=official_posting(adapter,spec)
    except DiscoveryError as error:
        reason = error.kind
        if hint and registered and error.endpoint_label == 'Official posting details' and error.status in {404, 410}:
            reason = 'posting unavailable'
        elif reason == 'posting unavailable' and not (hint and registered):
            reason = 'exact listed posting could not be matched'
        return verification_failure(job, reason, error)
    if _company_key(verified.company)!=company or normalize(verified.title)!=normalize(job.title):
        return verification_failure(job, 'employer or title did not match')
    if not hint and not market_identity_matches(job,verified):
        return verification_failure(job, 'posting location or material details did not match')
    # Use the official text, geography and employment terms. Market attribution
    # and the original listing URL remain available and deduplicate both routes.
    publisher_route = ({'required_application_link': job.apply_url, 'verified_reviewed_manual': verified.job_url}
                       if job.source == 'himalayas' else {})
    return verified.model_copy(update={'source_attribution':job.source_attribution,
        **({'apply_url':job.apply_url} if publisher_route else {}),
        'provenance':{**verified.provenance,'discovery_source':job.source_attribution.split(' · ')[0],
                      'discovery_url':job.job_url, **publisher_route}})


def market_identity_matches(job, official):
    if job.employer_requisition_id and official.employer_requisition_id:
        return job.employer_requisition_id == official.employer_requisition_id
    if job.location and official.location:
        market_geo = set(normalize(job.location).split())
        official_geo = set(normalize(official.location).split())
        if not (market_geo & official_geo):
            return False
    if job.employment_type != 'Unknown' and official.employment_type != 'Unknown' and job.employment_type != official.employment_type:
        return False
    old = set(re.findall(r'\b[a-z]{4,}\b',job.description.casefold()))
    new = set(re.findall(r'\b[a-z]{4,}\b',official.description.casefold()))
    if job.description_quality == 'full':
        return len(old & new) >= 12 and len(old & new)/max(1,min(len(old),len(new))) >= .55
    return bool(job.location and official.location and normalize(job.location)==normalize(official.location))
