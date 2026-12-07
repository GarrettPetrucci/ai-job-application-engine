"""V3 posting normalization and identity rules for local fixture payloads."""
from datetime import datetime, timezone
from html import unescape
from html.parser import HTMLParser
import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID

from .models import DiscoveredJob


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
