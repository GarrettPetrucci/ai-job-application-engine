"""Read-only public market/ATS adapters sharing bounded HTTP and normalization."""
from datetime import datetime, timedelta, timezone
from html import unescape
from html.parser import HTMLParser
import json
import hashlib
from pathlib import Path
import re
import time
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request
from .offline import disabled_transport
from uuid import UUID
from uuid import uuid4

from .models import DiscoveredJob, Model, SourceSpec


class DiscoveryError(RuntimeError):
    def __init__(self, message, *, kind='provider error', status=None, retry_at=None, endpoint_label='', redirect_url=''):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.retry_at = retry_at
        self.endpoint_label = endpoint_label
        self.redirect_url = redirect_url


class JobSource(Protocol):
    is_live: bool
    def fetch(self, specification: SourceSpec) -> "FetchResult": ...


class FetchResult(Model):
    jobs: list[DiscoveredJob]
    raw_count: int
    skipped_unlisted: int = 0
    malformed: int = 0
    warnings: list[str] = []
    endpoint: str
    endpoint_label: str = ''
    truncated: bool = False
    total_available: int | None = None
    cache_hits: int = 0
    network_requests: int = 0
    next_offset: int | None = None
    status: str = ''
    http_status: int | None = None
    retry_at: datetime | None = None
    intake: dict[str, int] = {}


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        if tag in {"p", "li", "br", "div", "h1", "h2", "h3", "h4", "h5", "h6", "section"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)
        if tag in {"p", "li", "div", "h1", "h2", "h3", "h4", "h5", "h6", "section"}:
            self.parts.append("\n")

    def handle_data(self, value):
        if not self.hidden:
            self.parts.append(value)


def plain_description(posting):
    text = posting.get("descriptionPlain")
    if not text:
        parser = PlainText()
        html = posting.get("descriptionHtml") or ""
        # Greenhouse can entity-encode its entire HTML document.
        for _ in range(2):
            if "<" in html or unescape(html) == html:
                break
            html = unescape(html)
        parser.feed(html)
        text = "".join(parser.parts)
    return "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())


def canonical_url(value, *, allow_http=False):
    parsed = urlsplit(value.strip())
    if parsed.scheme not in ({"https", "http"} if allow_http else {"https"}) or not parsed.hostname or parsed.username or parsed.password or parsed.port:
        raise ValueError("Job links must be credential-free HTTPS URLs.")
    path = parsed.path.rstrip("/")
    if parsed.hostname.casefold() in {"jobs.ashbyhq.com", "jobs.lever.co", "jobs.eu.lever.co"} and path.endswith("/apply"):
        path = path[:-6]
    query = [(k, v) for k, v in parse_qsl(parsed.query) if not k.casefold().startswith("utm_")
             and k.casefold() not in {"source", "ashby_source", "ref", "referrer", "gh_src", "lever-source", "lever-origin"}]
    host = parsed.hostname.casefold()
    if host == "boards.greenhouse.io":
        host = "job-boards.greenhouse.io"
    return urlunsplit((parsed.scheme, host, path, urlencode(sorted(query)), ""))


def identity_aliases(job):
    """Only proven URLs/requisitions merge sites; similar titles never merge jobs."""
    values = {"source:" + job.source + ":" + job.source_id}
    for url in (job.job_url, job.employer_url):
        if url:
            values.add("url:" + canonical_url(url, allow_http=job.source == "greenhouse"))
    if discovery_url := job.provenance.get('discovery_url'):
        values.add('url:' + canonical_url(discovery_url))
    if job.source in {'manual','job_alert'}:
        from .job_intake import board_posting_key, listing_identity
        if identity := listing_identity(job.job_url):
            values.add('job-board:'+board_posting_key(identity))
    if job.source=='himalayas' or job.provenance.get('manual_application'):
        from .manual_opportunity import manual_posting_identity
        if identity:=manual_posting_identity(job):
            values.add('url:'+identity)
    if job.employer_requisition_id:
        employer = " ".join(job.company.casefold().split())
        values.add("employer-requisition:" + employer + ":" + job.employer_requisition_id)
    if job.source == "greenhouse" and job.requisition_id:
        values.add(f"requisition:greenhouse:{job.board}:{job.requisition_id}")
    return values


def identity_key(source, board, url, requisition_id=""):
    if source == "greenhouse" and requisition_id:
        return f"requisition:{source}:{board}:{requisition_id}"
    return "url:" + canonical_url(url, allow_http=source == "greenhouse")


def normalize_posting(posting, spec, fetched_at):
    job_url = canonical_url(posting.get("jobUrl") or "")
    if urlsplit(job_url).hostname != "jobs.ashbyhq.com":
        raise ValueError("Ashby posting lacks its public ATS job URL.")
    # The public ATS posting ID, not a title-generated surrogate, identifies it.
    source_id = posting.get("id") or urlsplit(job_url).path.rsplit("/", 1)[-1]
    try:
        source_id = str(UUID(str(source_id)))
    except ValueError:
        raise ValueError("Posting has no valid ATS source identifier.")
    apply_url = posting.get("applyUrl") or posting.get("jobUrl")
    canonical_url(apply_url)
    warnings = []
    published = None
    if posting.get("publishedAt"):
        try:
            published = datetime.fromisoformat(posting["publishedAt"].replace("Z", "+00:00"))
            if published.tzinfo is None:
                raise ValueError("Timestamp has no offset")
            if published > fetched_at:
                warnings.append("Source publication timestamp is in the future; freshness is unknown.")
        except (TypeError, ValueError):
            warnings.append("Invalid source publication timestamp; no date inferred.")
            published = None
    else:
        warnings.append("Publication date not supplied by the source.")
    workplace = posting.get("workplaceType", "Unknown")
    if workplace not in {"Remote", "Hybrid", "OnSite"}:
        workplace = "Unknown"
        warnings.append("Workplace type not supplied. isRemote alone does not distinguish hybrid from remote.")
    locations = [posting.get("location") or ""]
    countries = []
    address = (posting.get("address") or {}).get("postalAddress") or {}
    def location_detail(label, postal):
        city = postal.get("addressLocality")
        geography = ", ".join(filter(None, (city, postal.get("addressRegion")))) if city else label
        return {"location": geography, "country": postal.get("addressCountry", "")}
    details = [location_detail(locations[0], address)]
    if address.get("addressCountry"):
        countries.append(address["addressCountry"])
    for secondary in posting.get("secondaryLocations") or []:
        if secondary.get("location"):
            locations.append(secondary["location"])
        address = secondary.get("address") or {}
        address = address.get("postalAddress") or address
        details.append(location_detail(secondary.get("location", ""), address))
        if address.get("addressCountry"):
            countries.append(address["addressCountry"])
    compensation = posting.get("compensation") or {}
    salary = compensation.get("scrapeableCompensationSalarySummary") or compensation.get("compensationTierSummary") or ""
    return DiscoveredJob(source_id=str(source_id).lower(), board=spec.board, company=spec.company,
                         title=posting.get("title") or "", description=plain_description(posting),
                         location="; ".join(dict.fromkeys(v for v in locations if v)),
                         locations=list(dict.fromkeys(v for v in locations if v)), countries=list(dict.fromkeys(countries)), location_details=details,
                         workplace=workplace, employment_type=posting.get("employmentType") or "Unknown",
                         job_url=job_url, apply_url=apply_url, published_at=published,
                         publication_basis="Last published" if published else "Not supplied",
                         fetched_at=fetched_at, salary=salary, warnings=warnings)


class PublicSource:
    """Bounded public reads without credentials, applicant data, or application writes."""
    def __init__(self, *, transport=disabled_transport, sleep=time.sleep, clock=lambda: datetime.now(timezone.utc),
                 timeout=25, retries=1, is_live=True, checkpoint=lambda: True, cache_dir=None, cache_seconds=0,
                 minimum_interval=0, minimum_refresh_interval=0):
        self.transport, self.sleep, self.clock = transport, sleep, clock
        self.timeout, self.retries, self.is_live = timeout, retries, is_live
        self.checkpoint = checkpoint
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.cache_seconds = cache_seconds
        self.observed_at = None
        self.http_status = None
        self.cache_hits = self.network_requests = 0
        self.minimum_interval, self.last_network = minimum_interval, 0
        self.cooldown_until = None
        self.minimum_refresh_interval = minimum_refresh_interval

    def get_json(self, endpoint, label, *, max_bytes=16_000_000, bounded=False, validate=None):
        return self._get(endpoint, label, json.loads, 'application/json', max_bytes, bounded, validate)

    def get_text(self, endpoint, label, *, max_bytes=1_048_576):
        return self._get(endpoint, label, str, 'text/html, text/plain', max_bytes, True, None)

    def _get(self, endpoint, label, parse, accept, max_bytes, bounded, validate, *, search_body=None):
        self.http_status = None
        if not self.checkpoint():
            raise InterruptedError("Discovery stopped before reading a public snapshot.")
        cache_key = endpoint if parse is json.loads else 'text:' + endpoint
        if search_body is not None:
            cache_key += ':public-search:'+hashlib.sha256(search_body).hexdigest()
        cache = self.cache_dir / (hashlib.sha256(cache_key.encode()).hexdigest()+'.json') if self.cache_dir else None
        cooldown_file = self.cache_dir / ('cooldown-'+urlsplit(endpoint).hostname+'.json') if self.cache_dir else None
        if cooldown_file and cooldown_file.exists():
            try:self.cooldown_until=datetime.fromisoformat(json.loads(cooldown_file.read_bytes())['until'])
            except (ValueError,TypeError,KeyError):pass
        if cache and cache.exists():
            try:
                if cache.stat().st_size > max_bytes * 2 + 1024:
                    raise ValueError('Cached payload exceeds the retrieval budget.')
                retained = json.loads(cache.read_bytes())
                observed = datetime.fromisoformat(retained['retrieved_at'])
                if 0 <= (self.clock()-observed).total_seconds() < self.cache_seconds:
                    self.observed_at = min(self.observed_at, observed) if self.observed_at else observed
                    self.cache_hits += 1
                    if validate is not None:
                        validate(retained['payload'])
                    return retained['payload']
            except (ValueError, KeyError, TypeError):
                pass  # Invalid cache is never accepted as source evidence.
        if self.cooldown_until and self.cooldown_until>self.clock():
            raise DiscoveryError(label+': public allowance cooling down until '+self.cooldown_until.isoformat(),
                                 kind='cooldown',retry_at=self.cooldown_until,endpoint_label=label)
        headers={"User-Agent": "AIJobEngine/0.3 public-job-discovery", "Accept": accept}
        if search_body is not None:
            headers['Content-Type']='application/json'
        request = Request(endpoint, data=search_body, headers=headers)
        payload = None
        retries = 0 if bounded else self.retries
        for attempt in range(retries + 1):
            if attempt and not self.checkpoint():
                raise InterruptedError("Discovery stopped between public requests.")
            try:
                self.sleep(max(0,self.minimum_interval-(time.monotonic()-self.last_network)))
                self.last_network=time.monotonic()
                if self.minimum_refresh_interval:
                    # Persist a conservative allowance even when the request
                    # fails. Repeated Start/Resume must not hammer a free feed.
                    self.cooldown_until = self.clock() + timedelta(seconds=self.minimum_refresh_interval)
                    if cooldown_file:
                        cooldown_file.parent.mkdir(parents=True, exist_ok=True)
                        cooldown_file.write_text(json.dumps({'until':self.cooldown_until.isoformat()}), encoding='utf-8')
                self.network_requests += 1
                timeout = min(self.timeout, 8) if bounded else self.timeout
                with self.transport(request, timeout=timeout) as response:
                    self.http_status = getattr(response, 'status', None)
                    if bounded:
                        raw = bytearray()
                        deadline = time.monotonic() + timeout
                        read_chunk = getattr(response, 'read1', response.read)
                        while len(raw) <= max_bytes:
                            if time.monotonic() >= deadline:
                                raise TimeoutError('Public board response exceeded its time budget.')
                            chunk = read_chunk(min(65536, max_bytes + 1 - len(raw)))
                            if not chunk:
                                break
                            raw.extend(chunk)
                    else:
                        raw = response.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise DiscoveryError('Public response exceeded the byte limit.', kind='response size limit',
                                         status=self.http_status, retry_at=self.cooldown_until, endpoint_label=label)
                if bounded and not self.checkpoint():
                    raise InterruptedError("Discovery stopped after the current public request.")
                payload = parse(raw.decode("utf-8-sig"))
                if validate is not None:
                    validate(payload)
                break
            except InterruptedError:
                raise
            except HTTPError as error:
                if error.code == 429:
                    # Do not immediately retry a shared public allowance, or try
                    # another endpoint to evade it. A later user search can retry.
                    retry = error.headers.get('Retry-After', 'later') if error.headers else 'later'
                    try:seconds=max(60,int(retry))
                    except (TypeError,ValueError):seconds=3600
                    self.cooldown_until=self.clock()+timedelta(seconds=max(seconds,self.minimum_refresh_interval))
                    if cooldown_file:
                        cooldown_file.parent.mkdir(parents=True,exist_ok=True)
                        cooldown_file.write_text(json.dumps({'until':self.cooldown_until.isoformat()}),encoding='utf-8')
                    raise DiscoveryError(f"{label}: rate limited; Retry-After {retry}. Cached results remain available.",
                                         kind='rate limited',status=429,retry_at=self.cooldown_until,endpoint_label=label) from None
                if error.code not in {408, 429, 500, 502, 503, 504} or attempt == retries:
                    raise DiscoveryError(f"{label}: HTTP {error.code}.",kind='HTTP error',status=error.code,
                                         retry_at=self.cooldown_until,endpoint_label=label,
                                         redirect_url=error.headers.get('Location', '') if error.headers else '') from None
            except (URLError, TimeoutError, ConnectionError, OSError):
                if attempt == retries:
                    raise DiscoveryError(f"{label}: connection failed or timed out.",kind='network failure',
                                         retry_at=self.cooldown_until,endpoint_label=label) from None
            except (ValueError, UnicodeError):
                raise DiscoveryError(f"{label}: malformed public response.", kind='malformed JSON' if parse is json.loads else 'malformed text',
                                     status=self.http_status,retry_at=self.cooldown_until,endpoint_label=label) from None
            self.sleep(min(2 ** attempt, 4))
        observed = self.clock()
        self.observed_at = min(self.observed_at, observed) if self.observed_at else observed
        if cache:
            cache.parent.mkdir(parents=True, exist_ok=True)
            temporary = cache.with_suffix('.'+uuid4().hex+'.tmp')
            temporary.write_text(json.dumps(dict(retrieved_at=observed.isoformat(),payload=payload)),encoding='utf-8')
            temporary.replace(cache)
        return payload

    def result(self, postings, spec, endpoint, normalizer):
        fetched_at = self.observed_at or self.clock()
        jobs, unlisted, malformed = [], 0, 0
        for posting in postings:
            if not isinstance(posting, dict):
                malformed += 1
                continue
            if posting.get("isListed") is False or (spec.source == "greenhouse" and "internal_job_id" in posting and posting["internal_job_id"] is None):
                unlisted += 1
                continue
            try:
                job = normalizer(posting, spec, fetched_at)
                if job.expires_at and job.expires_at <= fetched_at:
                    unlisted += 1
                    continue
                direct = job.source in {'ashby','greenhouse','lever'}
                jobs.append(job.model_copy(update={
                    'employer_url': job.employer_url or (job.job_url if direct else ''),
                    'source_attribution': job.source_attribution or (job.source.title()+' · '+job.job_url),
                    'provenance': {'endpoint':endpoint,'collected_at':fetched_at.isoformat(),**job.provenance}}))
            except (ValueError, TypeError, AttributeError, KeyError):
                malformed += 1
        warnings = [f"{malformed} malformed postings excluded."] if malformed else []
        return FetchResult(jobs=jobs, raw_count=len(postings), skipped_unlisted=unlisted,
                           malformed=malformed, warnings=warnings, endpoint=endpoint,cache_hits=self.cache_hits,network_requests=self.network_requests)


class AshbySource(PublicSource):
    def fetch(self, specification: SourceSpec):
        spec = SourceSpec.model_validate(specification)
        endpoint = "https://api.ashbyhq.com/posting-api/job-board/" + spec.board + "?includeCompensation=true"
        payload = self.get_json(endpoint, "Ashby board " + spec.board)
        if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
            raise DiscoveryError(f"Ashby board {spec.board}: response has no job list.")
        return self.result(payload["jobs"], spec, endpoint, normalize_posting)

    def fetch_slice(self, spec, offset, limit, prioritize):
        endpoint = 'https://api.ashbyhq.com/posting-api/job-board/'+spec.board+'?includeCompensation=true'
        payload = self.get_json(endpoint,'Ashby public job board',max_bytes=8_000_000,bounded=True)
        jobs = payload.get('jobs') if isinstance(payload,dict) else None
        if not isinstance(jobs,list):
            raise DiscoveryError('Invalid Ashby posting list.', kind='invalid job list')
        listed = [job for job in jobs if isinstance(job,dict) and job.get('isListed') is not False]
        listed.sort(key=lambda job:prioritize(job.get('title') or '',str(job.get('jobUrl') or ''),job.get('location') or ''))
        chunk = listed[offset:offset+limit]
        return self.result(chunk,spec,endpoint,normalize_posting).model_copy(update={'total_available':len(listed),
            'next_offset':offset+len(chunk) if chunk and offset+len(chunk)<len(listed) else None})


def source_date(value, *, milliseconds=False):
    if not value:
        return None
    try:
        date = datetime.fromtimestamp(value / 1000, timezone.utc) if milliseconds else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return date if date.tzinfo else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def employment(value):
    value = re.sub(r"[-_\s]", "", str(value)).casefold()
    return {"fulltime": "FullTime", "permanentfulltime": "FullTime", "parttime": "PartTime",
            "contract": "Contract", "contractor": "Contract", "temporary": "Temporary", "intern": "Intern", "internship": "Intern"}.get(value, "Unknown")


def explicit_metadata(description, location, fields):
    """Only affirmative posting fields/role statements establish eligibility."""
    notes, job_type, workplace = [], "Unknown", "Unknown"
    for name, value in fields:
        normalized = re.sub(r"[_-]", " ", name).casefold()
        if re.search(r"employment|commitment|job type|position type|employee type|time type", normalized):
            kind = employment(value)
            if kind != "Unknown":
                job_type = kind
                notes.append(f"Employment field: {name} = {value}")
        if re.search(r"remote|workplace|work arrangement|work environment", normalized):
            choices = {"remote": "Remote", "hybrid": "Hybrid", "on-site": "OnSite", "onsite": "OnSite", "on site": "OnSite"}
            kind = choices.get(str(value).casefold())
            if kind or ("remote" in normalized and value is True):
                workplace = kind or "Remote"
                notes.append(f"Work arrangement field: {name} = {value}")
    if workplace == "Unknown":
        for term, kind in ((r"\bhybrid\b", "Hybrid"), (r"\bremote\b", "Remote"), (r"\bon[- ]site\b", "OnSite")):
            if re.search(term, location, re.I):
                workplace = kind
                notes.append("Work arrangement explicitly included in posting location: " + location)
                break
    for raw in description.splitlines():
        line = raw.strip()
        if re.search(r"\b(?:for|eligible)\b.{0,35}\bfull[- ]time employees|benefits|insurance|equal opportunity", line, re.I):
            continue
        if job_type == "Unknown" and (re.fullmatch(r"(?:permanent[ ,/-]*)?full[- ]time", line, re.I) or
                re.search(r"(?:employment|job|position|role|schedule|type)\s*(?:type)?\s*[:\-]\s*(?:permanent\s+)?full[- ]time|\b(?:this|the) (?:role|position|job) is (?:a )?(?:permanent )?full[- ]time|\bfull[- ]time (?:position|role|job)\b", line, re.I)):
            job_type = "FullTime"
            notes.append("Employment statement: " + line[:350])
        if workplace == "Unknown":
            match = re.search(r"\b(?:this|the) (?:role|position|job) (?:is|will be) (?:a |fully |primarily )?(remote|hybrid|on[- ]site)\b", line, re.I)
            if match:
                workplace = {"remote": "Remote", "hybrid": "Hybrid"}.get(match[1].casefold(), "OnSite")
                notes.append("Work arrangement statement: " + line[:350])
    return job_type, workplace, notes


def normalize_greenhouse(posting, spec, fetched_at):
    source_id = str(posting["id"])
    if not source_id.isdigit():
        raise ValueError("Invalid Greenhouse posting identifier.")
    # Some real Greenhouse boards supply employer URLs with an HTTP scheme.
    # Preserve the supplied URL rather than inventing an HTTPS application URL.
    url = canonical_url(posting["absolute_url"], allow_http=True)
    description = plain_description({"descriptionHtml": posting.get("content")})
    locations = list(dict.fromkeys(filter(None, [(posting.get("location") or {}).get("name", ""),
                 *(office.get("location", "") for office in posting.get("offices", []))])))
    location = "; ".join(locations)
    fields = [(m.get("name", ""), m.get("value")) for m in posting.get("metadata") or []]
    kind, workplace, notes = explicit_metadata(description, location, fields)
    location_details=[]
    nationwide=re.search(r'^Position will be remote \(residing anywhere in the United States and authorized to work in the U\.S\.\)\.?$',description,re.I|re.M)
    if location.strip().casefold()=='anywhere' and nationwide:
        workplace='Remote'
        location_details=[{'location':'Remote - United States','country':'US'}]
        notes.append('Explicit nationwide residence statement: '+nationwide[0])
    published = source_date(posting.get("first_published"))
    updated = source_date(posting.get("updated_at"))
    warnings = [] if published else ["First publication date not supplied; updated_at is not a publication date."]
    if published and published > fetched_at:
        warnings.append("Source publication timestamp is in the future; freshness is unknown.")
    salary = "; ".join(name + ": " + json.dumps(value) for name, value in fields if value and re.search(r"salary|pay range", name, re.I))
    return DiscoveredJob(source="greenhouse", source_id=source_id, board=spec.board, company=spec.company,
        requisition_id=str(posting.get("internal_job_id") or ""), employer_requisition_id=str(posting.get("requisition_id") or ""),
        title=posting["title"], description=description, location=location, locations=locations,location_details=location_details,
        workplace=workplace, employment_type=kind, job_url=url, apply_url=posting["absolute_url"],
        published_at=published, publication_basis="First published" if published else "Not supplied",
        original_posted_at=published, original_posting_evidence="Greenhouse first_published" if published else "",
        source_updated_at=updated, fetched_at=fetched_at, salary=salary, metadata_notes=notes, warnings=warnings)


def normalize_lever(posting, spec, fetched_at):
    source_id = str(UUID(posting["id"]))
    url = canonical_url(posting["hostedUrl"])
    if urlsplit(url).hostname not in {"jobs.lever.co", "jobs.eu.lever.co"}:
        raise ValueError("Lever posting lacks a public ATS URL.")
    apply_url = posting.get("applyUrl") or posting["hostedUrl"]
    canonical_url(apply_url)
    parts = [plain_description({"descriptionPlain": posting.get("descriptionPlain"), "descriptionHtml": posting.get("description")})]
    for section in posting.get("lists") or []:
        parts.extend([plain_description({"descriptionHtml": section.get("text", "")}), plain_description({"descriptionHtml": section.get("content", "")})])
    parts.append(plain_description({"descriptionPlain": posting.get("additionalPlain"), "descriptionHtml": posting.get("additional")}))
    description = "\n".join(filter(None, parts))
    categories = posting.get("categories") or {}
    locations = list(dict.fromkeys(filter(None, [categories.get("location", ""), *(categories.get("allLocations") or [])])))
    location = "; ".join(locations)
    kind, workplace, notes = explicit_metadata(description, location,
        [("commitment", categories.get("commitment")), ("workplaceType", posting.get("workplaceType"))])
    return DiscoveredJob(source="lever", source_id=source_id, board=spec.board, company=spec.company,
        title=posting["text"], description=description, location=location, locations=locations,
        countries=[posting["country"]] if posting.get("country") else [], workplace=workplace, employment_type=kind,
        job_url=url, apply_url=apply_url, fetched_at=fetched_at, source_created_at=source_date(posting.get("createdAt"), milliseconds=True),
        salary=posting.get("salaryDescriptionPlain") or json.dumps(posting.get("salaryRange") or {}) if posting.get("salaryDescriptionPlain") or posting.get("salaryRange") else "",
        metadata_notes=notes, warnings=["Publication date not supplied. Source createdAt is retained separately, not treated as publication."])


class GreenhouseSource(PublicSource):
    def fetch_slice(self, spec, offset, limit, prioritize):
        endpoint = f"https://boards-api.greenhouse.io/v1/boards/{spec.board}/jobs"
        payload = self.get_json(endpoint, "Greenhouse job index", max_bytes=1_048_576, bounded=True)
        jobs = payload.get("jobs") if isinstance(payload, dict) else None
        if not isinstance(jobs, list) or payload.get("meta", {}).get("total", len(jobs)) != len(jobs):
            raise DiscoveryError("Greenhouse job index is missing or incomplete.")
        index = sorted((job for job in jobs if isinstance(job, dict) and str(job.get("id", "")).isdigit()
                        and ("internal_job_id" not in job or job["internal_job_id"] is not None)),
                       key=lambda job: prioritize(str(job.get("title", "")), str(job["id"]),
                                                   str((job.get('location') or {}).get('name',''))))
        details = []
        selected = index[offset:offset + limit]
        for item in selected:
            try:
                job = self.get_json(endpoint + '/' + str(item["id"]), "Greenhouse job detail",
                                    max_bytes=262_144, bounded=True)
            except DiscoveryError as error:
                # A posting may close between reading the index and its detail.
                if not str(error).endswith("HTTP 404."):
                    raise
                continue
            if not isinstance(job, dict) or str(job.get("id")) != str(item["id"]):
                raise DiscoveryError("Greenhouse returned a different posting than requested.")
            details.append({**item, **job})
        end = offset + len(selected)
        return self.result(details, spec, endpoint, normalize_greenhouse).model_copy(update={
            "raw_count": len(selected), "total_available": len(index), "truncated": end < len(index),
            "next_offset": end if end < len(index) else None})

    def fetch(self, specification):
        spec = SourceSpec.model_validate(specification)
        endpoint = f"https://boards-api.greenhouse.io/v1/boards/{spec.board}/jobs?content=true"
        payload = self.get_json(endpoint, "Greenhouse board " + spec.board)
        if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
            raise DiscoveryError(f"Greenhouse board {spec.board}: response has no job list.")
        if payload.get("meta", {}).get("total", len(payload["jobs"])) != len(payload["jobs"]):
            raise DiscoveryError(f"Greenhouse board {spec.board}: incomplete public response.")
        return self.result(payload["jobs"], spec, endpoint, normalize_greenhouse)


class LeverSource(PublicSource):
    def fetch_slice(self, spec, offset, limit, prioritize):
        endpoint = f"https://api.lever.co/v0/postings/{spec.board}?mode=json&skip={offset}&limit={limit}"
        postings = self.get_json(endpoint, "Lever job page", max_bytes=524_288, bounded=True)
        if not isinstance(postings, list) or len(postings) > limit:
            raise DiscoveryError("Lever returned an invalid or oversized page.")
        return self.result(postings, spec, endpoint, normalize_lever).model_copy(update={
            "truncated": len(postings)==limit, "next_offset": offset+limit if len(postings)==limit else None})

    def fetch(self, specification):
        spec = SourceSpec.model_validate(specification)
        endpoint = f"https://api.lever.co/v0/postings/{spec.board}?mode=json"
        postings, seen = [], set()
        for page in range(100):
            payload = self.get_json(endpoint + f"&skip={page * 100}&limit=100", "Lever board " + spec.board)
            if not isinstance(payload, list):
                raise DiscoveryError(f"Lever board {spec.board}: response has no job list.")
            ids = {str(j.get("id")) for j in payload if isinstance(j, dict)}
            if payload and ids and ids <= seen:
                raise DiscoveryError(f"Lever board {spec.board}: pagination repeated a page; results are incomplete.")
            seen |= ids
            postings.extend(payload)
            if len(payload) < 100:
                return self.result(postings, spec, endpoint, normalize_lever)
        raise DiscoveryError(f"Lever board {spec.board}: pagination limit reached; results are incomplete.")


def normalize_market(posting, spec, fetched_at):
    """Source contracts differ: listing/update dates never become employer originals."""
    source = spec.source
    if source == 'himalayas':
        listing = canonical_url(posting['guid'])
        apply = posting['applicationLink']  # Mandatory source-provided application route.
        canonical_url(apply)
        restrictions = posting.get('locationRestrictions')
        countries = [(r.get('name') or r.get('alpha2') or '') if isinstance(r, dict) else str(r) for r in restrictions or []]
        scope = 'Worldwide' if restrictions == [] else 'Countries' if countries else 'Unknown'
        location = '; '.join(countries) or ('Worldwide' if scope == 'Worldwide' else 'Remote eligibility unknown')
        updated = source_date(posting.get('pubDate'), milliseconds=False) if isinstance(posting.get('pubDate'),str) else None
        if isinstance(posting.get('pubDate'),(float,int)):
            updated = datetime.fromtimestamp(posting['pubDate'],timezone.utc)
        expiry = datetime.fromtimestamp(posting['expiryDate'],timezone.utc) if posting.get('expiryDate') else None
        salary = ''
        amounts=[str(value) for key in ('minSalary','maxSalary')
                 if isinstance(value:=posting.get(key),(int,float)) and value>0]
        if amounts:
            salary=' '.join(filter(None,[posting.get('currency'), ' - '.join(amounts),posting.get('salaryPeriod')]))
        description=plain_description({'descriptionHtml':posting['description']})
        return DiscoveredJob(source=source,source_id=listing,board=spec.board,company=posting['companyName'],title=posting['title'],
            description=description,description_quality='full' if len(description)>=30 else 'unavailable',
            location=location,locations=[location],countries=countries,
            workplace='Remote',employment_type=employment(posting.get('employmentType')),job_url=listing,apply_url=apply,
            remote_scope=scope,timezone_restrictions=posting.get('timezoneRestrictions') or [],source_updated_at=updated,expires_at=expiry,
            fetched_at=fetched_at,salary=salary,source_attribution='Himalayas · '+listing,
            provenance={'pubDate':'Source last updated; not original publication','description':'Himalayas full description HTML',
                'geography':'locationRestrictions: empty means worldwide; timezoneRestrictions retained','application':'Himalayas applicationLink must be retained',
                'discovery_url':listing,'discovery_source':'Himalayas','application_link_basis':'Himalayas Job API'},
            warnings=['Original employer posting date not supplied. Himalayas pubDate is last updated, not posted.'])
    if source == 'remotive':
        from .job_search import _application_hint, _publisher_application

        listing=canonical_url(posting['url'])
        apply=_publisher_application(posting)
        location=posting.get('candidate_required_location') or ''
        return DiscoveredJob(source=source,source_id=str(posting['id']),board=spec.board,company=posting['company_name'],title=posting['title'],
            description=plain_description({'descriptionHtml':posting['description']}),location=location,locations=[location],workplace='Remote',
            remote_scope='Worldwide' if location.casefold() in {'worldwide','anywhere'} else 'Unknown',
            employment_type=employment(posting.get('job_type')),job_url=listing,apply_url=apply or posting['url'],
            published_at=source_date(posting.get('publication_date')),publication_basis='Remotive board publication, not employer original',
            fetched_at=fetched_at,salary=posting.get('salary') or '',source_attribution='Remotive · '+listing,
            provenance={'publication_date_raw':str(posting.get('publication_date') or ''),'publication_date':'Board publication; no timezone/original date inferred',
                'description':'Remotive full HTML description','geography':'candidate_required_location',
                'discovery_source':'Remotive','discovery_url':listing,'official_hint':_application_hint(posting),
                **({'manual_application':'publisher supplied'} if apply else {})},
            warnings=['Remotive public listings are delayed by 24 hours; original employer date requires verification.'])
    listing=canonical_url(posting['url'])
    location=posting.get('location') or ''
    apply=posting.get('apply_url') or posting['url']
    canonical_url(apply)
    # A real explicitly supplied employer URL can support cross-source identity.
    direct=canonical_url(apply) if urlsplit(apply).hostname and not urlsplit(apply).hostname.casefold().endswith('remoteok.com') else ''
    return DiscoveredJob(source=source,source_id=str(posting['id']),board=spec.board,company=posting['company'],title=posting['position'],
        description=plain_description({'descriptionHtml':posting['description']}),location=location,locations=[location],workplace='Remote',
        remote_scope='Worldwide' if location.casefold() in {'worldwide','anywhere'} else 'Unknown',
        employment_type='Unknown',job_url=listing,apply_url=apply,employer_url=direct,
        published_at=source_date(posting.get('date')),publication_basis='Remote OK board publication, not employer original',
        fetched_at=fetched_at,salary=' - '.join(str(posting.get(k)) for k in ['salary_min','salary_max'] if posting.get(k)),
        source_attribution='Remote OK · '+listing,
        provenance={'date':'Source-board date, not verified employer original','description':'Remote OK full HTML description','geography':'Source location label'},
        warnings=['Original employer date and permanent full-time status require verification.'])


class HimalayasSource(PublicSource):
    """Permitted cross-employer keyword/country search, with an explicit page budget."""
    def fetch_slice(self, spec, offset, limit, prioritize):
        if not spec.query:
            raise DiscoveryError('Himalayas requires an applicant-specific search query.')
        page, start = divmod(offset, 20)
        params={'q':spec.query,'country':spec.country,'sort':'recent','page':page+1}
        targeted=spec.category=='full-time'
        if targeted:params.update(sort='relevant',employment_type='Full Time')
        if spec.seniority:params['seniority']=spec.seniority
        endpoint = 'https://himalayas.app/jobs/api/search?' + urlencode(params)
        payload = self.get_json(endpoint, "Himalayas search page", max_bytes=1_048_576, bounded=True)
        jobs = payload.get('jobs') if isinstance(payload,dict) else None
        if not isinstance(jobs,list) or len(jobs)>20 or payload.get('limit',20)!=20:
            raise DiscoveryError("Himalayas returned an invalid or oversized page.")
        total = int(payload.get('totalCount',offset-start+len(jobs)))
        chunk = jobs[start:start+limit]
        end = offset+len(chunk)
        more=bool(chunk) and (start+len(chunk)<len(jobs) or len(jobs)==20 and page+1<spec.max_pages)
        return self.result(chunk,spec,endpoint,normalize_market).model_copy(update={
            'total_available':total,'truncated':end<total,'next_offset':end if more else None,
            'raw_count':(len(jobs) if start==0 or self.network_requests else 0) if targeted else len(chunk)})

    def fetch(self, specification):
        spec=SourceSpec.model_validate(specification)
        if not spec.query:
            raise DiscoveryError('Himalayas requires an applicant-specific search query.')
        endpoint='https://himalayas.app/jobs/api/search'
        postings,seen,total=[],set(),0
        for page in range(1,spec.max_pages+1):
            params={'q':spec.query,'country':spec.country,'sort':'recent','page':page}
            payload=self.get_json(endpoint+'?'+urlencode(params),'Himalayas '+spec.query)
            if not isinstance(payload,dict) or not isinstance(payload.get('jobs'),list):
                raise DiscoveryError('Himalayas response has no job list.')
            chunk=payload['jobs'];total=int(payload.get('totalCount',len(chunk)))
            ids={p.get('guid') for p in chunk if isinstance(p,dict)}
            if chunk and ids and ids<=seen:
                raise DiscoveryError('Himalayas pagination repeated a page; no complete search claimed.')
            seen|=ids;postings.extend(chunk)
            if not chunk or page*int(payload.get('limit',20))>=total:
                break
        result=self.result(postings,spec,endpoint,normalize_market)
        truncated=bool(chunk) and page*int(payload.get('limit',20))<total
        return result.model_copy(update={'total_available':total,'truncated':truncated,
            'warnings':result.warnings+([f'Bounded search: {page} pages of {total} matching listings; increase the configured page budget for more.'] if truncated else [])})


class RemotiveSource(PublicSource):
    def _validate_jobs(self, payload, label, limit=None):
        jobs = payload.get('jobs') if isinstance(payload,dict) else None
        if not isinstance(jobs,list):
            raise DiscoveryError('Remotive response has no valid jobs array.', kind='invalid job list',
                                 status=self.http_status, retry_at=self.cooldown_until, endpoint_label=label)
        if limit is not None and len(jobs)>limit:
            raise DiscoveryError('Remotive jobs array exceeded the requested limit.', kind='job count limit',
                                 status=self.http_status, retry_at=self.cooldown_until, endpoint_label=label)

    def fetch_slice(self, spec, offset, limit, prioritize):
        params = {'limit': limit}
        if spec.query:
            params['search'] = spec.query
        if spec.category:
            params['category'] = spec.category
        endpoint = 'https://remotive.com/api/remote-jobs?' + urlencode(params)
        label = 'Remotive bounded search'
        payload = self.get_json(endpoint,label,max_bytes=524_288,bounded=True,
                                validate=lambda value: self._validate_jobs(value, label, limit))
        return self.result(payload['jobs'],spec,endpoint,normalize_market)

    def fetch(self,specification):
        spec=SourceSpec.model_validate(specification)
        endpoint='https://remotive.com/api/remote-jobs'
        label = 'Remotive public feed'
        payload=self.get_json(endpoint,label,validate=lambda value: self._validate_jobs(value, label))
        return self.result(payload['jobs'],spec,endpoint,normalize_market)


class RemoteOKSource(PublicSource):
    def fetch_slice(self,spec,offset,limit,prioritize):
        endpoint='https://remoteok.com/api'
        payload=self.get_json(endpoint,'Remote OK public feed',max_bytes=4_000_000,bounded=True)
        if not isinstance(payload,list):
            raise DiscoveryError('Remote OK response has no job list.',kind='invalid job list')
        postings=[row for row in payload if isinstance(row,dict) and row.get('id') and row.get('position')]
        postings.sort(key=lambda row:prioritize(str(row['position']),str(row['id']),str(row.get('location') or '')))
        return self.result(postings[offset:offset+limit],spec,endpoint,normalize_market).model_copy(
            update={'total_available':len(postings)})

    def fetch(self,specification):
        spec=SourceSpec.model_validate(specification)
        endpoint='https://remoteok.com/api'
        payload=self.get_json(endpoint,'Remote OK public feed')
        if not isinstance(payload,list):
            raise DiscoveryError('Remote OK response has no job list.')
        # First entry is the feed's legal/attribution notice, never a fake job.
        return self.result([p for p in payload if isinstance(p,dict) and 'id' in p],spec,endpoint,normalize_market)


class PublicJobSources:
    """One adapter dispatch; ingestion, recovery, qualification and queues stay shared."""
    is_live = True

    def __init__(self, adapters=None, *, cache_dir=None, alert_source=None):
        from .job_search import AdzunaSource, JobicySource, NYCJobsSource
        from .smartrecruiters_source import SmartRecruitersSource
        shared=dict(cache_dir=cache_dir,cache_seconds=6*3600)
        self.cache_dir = cache_dir
        self.adapters = adapters or {"ashby": AshbySource(**shared), "greenhouse": GreenhouseSource(**shared), "lever": LeverSource(**shared),
            'himalayas':HimalayasSource(cache_dir=cache_dir,cache_seconds=24*3600,minimum_interval=1),
            'remotive':RemotiveSource(**shared,retries=0,minimum_refresh_interval=6*3600),'remoteok':RemoteOKSource(**shared),
            'jobicy':JobicySource(cache_dir=cache_dir,cache_seconds=3600,minimum_refresh_interval=3600),
            'adzuna':AdzunaSource(**shared,minimum_interval=1),
            'smartrecruiters':SmartRecruitersSource(**shared,minimum_interval=1),
            'nyc':NYCJobsSource(cache_dir=cache_dir,cache_seconds=24*3600)}
        if alert_source is not None:
            self.adapters['job_alert'] = alert_source
        self.is_live = all(adapter.is_live for adapter in self.adapters.values())
        self.checkpoint = lambda: True

    def fetch(self, specification):
        adapter = self.adapters[specification.source]
        adapter.checkpoint = self.checkpoint
        if isinstance(adapter,PublicSource):
            adapter.observed_at=None
            adapter.cache_hits=adapter.network_requests=0
        return adapter.fetch(specification)

    def fetch_slice(self, specification, offset, limit, prioritize):
        adapter = self.adapters[specification.source]
        adapter.checkpoint = self.checkpoint
        adapter.observed_at = None
        adapter.cache_hits = adapter.network_requests = 0
        if specification.posting_id:
            from .job_search import official_posting
            job=official_posting(adapter,specification)
            return FetchResult(jobs=[job],raw_count=1,endpoint=job.job_url,cache_hits=adapter.cache_hits,
                               network_requests=adapter.network_requests)
        provider = getattr(adapter,'fetch_slice',None)
        if not provider:
            return FetchResult(jobs=[],raw_count=0,endpoint='',warnings=[
                'Bulk-only feed skipped in bounded discovery.'],status='unsupported bounded search')
        try:
            return provider(specification,offset,limit,prioritize)
        except DiscoveryError as error:
            if error.kind in {'cooldown','rate limited'}:
                return FetchResult(jobs=[],raw_count=0,endpoint='',warnings=['Public source is cooling down.'],
                    status=error.kind,http_status=error.status,retry_at=error.retry_at,
                    endpoint_label=error.endpoint_label,
                    network_requests=adapter.network_requests,cache_hits=adapter.cache_hits)
            raise

    def resolve_market_job(self, job, approved_boards):
        from .job_search import resolve_official
        return resolve_official(self,job,approved_boards)
