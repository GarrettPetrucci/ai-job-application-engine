"""Opt-in job-alert discovery. Only normalized job leads and ID hashes are retained."""
from base64 import urlsafe_b64decode
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from hashlib import sha256
from html.parser import HTMLParser
import re

from .discovery import FetchResult, employment, source_date
from .email_confirmation import _authenticated, _headers
from .gmail import GmailError
from .job_intake import JOB_BOARDS, board_posting_key, listing_identity
from .models import DiscoveredJob

LINKEDIN_ALERT_SENDER = 'jobalerts-noreply@linkedin.com'
SUBJECT_PHRASES = ('job alert', 'new jobs', 'jobs for', 'jobs near', 'jobs in', 'jobs like', 'jobs match')
ALERT_SUBJECT = re.compile(r'\b(?:jobs? alert|new jobs?|jobs? (?:for|you|in|match|like|near))\b', re.I)


def _listing_evidence(job):
    return (bool(job.provenance.get('official_hint')),
            sum(map(bool, (job.location, job.employment_type != 'Unknown', job.salary, job.published_at))),
            len(job.description))


class AlertLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.parts = []
        self.url = ''
        self.following = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style'}:
            self.hidden += 1
        elif self.hidden:
            return
        elif tag == 'a':
            self.flush()
            self.url = dict(attrs).get('href') or ''
            self.parts = []
        elif tag in {'p','br','div','tr','td','li'} and not self.url:
            self.following.append('\n')

    def handle_endtag(self, tag):
        if tag in {'script', 'style'} and self.hidden:
            self.hidden -= 1
        elif self.hidden:
            return
        elif tag == 'a' and self.url:
            self.links.append([self.url, ' '.join(' '.join(self.parts).split()), ''])
            self.url = ''
        elif tag in {'p','div','tr','td','li'} and not self.url:
            self.following.append('\n')

    def handle_data(self, data):
        if self.hidden:
            return
        if self.url:
            self.parts.append(data)
        elif self.links and sum(map(len,self.following))<1200:
            self.following.append(data)

    def flush(self):
        if self.links and self.following:
            self.links[-1][2] = ''.join(self.following)[:1200]
        self.following.clear()


def _links(part):
    if not part.get('filename') and part.get('mimeType') in {'text/html','text/plain'}:
        encoded = part.get('body', {}).get('data','')
        if len(encoded) <= 240_000:
            try:
                body = urlsafe_b64decode(encoded+'===').decode('utf-8', errors='replace')
            except (TypeError, ValueError):
                return
            parser = AlertLinks()
            if part['mimeType'] == 'text/html':
                parser.feed(body)
                parser.flush()
                yield from parser.links
            else:
                yield from ((link.rstrip('.,)'), title.strip(), '') for title,link in
                            re.findall(r'^([^\r\n]{5,340})\r?\n\s*(https://[^\s<>]+)',body,re.M))
    for child in part.get('parts', [])[:24]:
        yield from _links(child)


def extract_alert(message, spec, now, days):
    headers = _headers(message)
    sender = parseaddr(next(iter(headers.get('from', [])), ''))[1]
    domain = sender.rpartition('@')[2].casefold()
    subject = next(iter(headers.get('subject', [])), '')
    publisher = spec.board + '.com'
    if (domain != publisher and not domain.endswith('.'+publisher)
            or not (sender.casefold() == LINKEDIN_ALERT_SENDER or ALERT_SUBJECT.search(subject))
            or not _authenticated(headers,domain)):
        return []
    try:
        received = datetime.fromtimestamp(int(message['internalDate']) / 1000, timezone.utc)
    except (ValueError, KeyError, TypeError, OverflowError, OSError):
        return []
    if not now-timedelta(days=days) <= received <= now:
        return []
    jobs = []
    for url, caption, context in _links(message['payload']):
        identity = listing_identity(url)
        # Parse only employer and role explicitly associated with the same link.
        # A generic "Apply" link or unpaired employer is not enough evidence.
        parts = re.split(r'\s+[·|]\s+',caption,maxsplit=4)
        match = re.fullmatch(r'(.{3,160}?)\s+at\s+(.{2,160})',parts[0],re.I)
        labels = {key.casefold():value.strip() for key,value in re.findall(
            r'^\s*(company|employer|location|employment type|workplace|work arrangement|salary|description|excerpt|posted on|employer posting)\s*:\s*([^\r\n]{2,900})$',context,re.M|re.I)}
        if not identity or identity[0] != spec.board:
            continue
        company = labels.get('company') or labels.get('employer')
        location = parts[1] if len(parts)>1 else labels.get('location','')
        lines = [line.strip() for line in context.splitlines() if line.strip()]
        if not match and not company and lines:
            pair = re.split(r'\s+·\s+',lines[0],maxsplit=1)
            if len(pair)==1:
                pair = lines[:2]
            if (len(pair)==2 and re.search(r',|\b(?:remote|metropolitan area)\b',pair[1],re.I)
                    and not re.search(r':|https?\b|\b(?:view|apply|see jobs|unsubscribe)\b',pair[0],re.I)):
                company, location = pair
        title, company = match.groups() if match else (parts[0],company)
        if not company or not 2<=len(company)<=160 or not 3<=len(title)<=160 or re.fullmatch(r'(?:view|see|apply)(?:\s.*)?',title,re.I):
            continue
        link = identity[1]
        key = board_posting_key(identity)
        provenance = {'discovery_url':link,'discovery_source':JOB_BOARDS[spec.board]+' job alert','authenticated_job_alert':'Gmail'}
        if spec.board == 'linkedin':
            provenance['linkedin_job_id'] = key.split(':',1)[1]
        if labels.get('employer posting'):
            from .job_search import official_identity
            if official_identity(labels['employer posting']):
                provenance['official_hint'] = labels['employer posting']
        posted = labels.get('posted on','')
        published = source_date(posted+'T00:00:00+00:00') if re.fullmatch(r'\d{4}-\d\d-\d\d',posted) else None
        if published and published > received:
            published = None
        excerpt = labels.get('description') or labels.get('excerpt','')
        workplace_text = labels.get('workplace') or labels.get('work arrangement') or location
        workplace_terms = {name for name, pattern in (
            ('Remote', r'\bremote\b'), ('Hybrid', r'\bhybrid\b'), ('OnSite', r'\bon[-\s]?site\b'))
            if re.search(pattern, workplace_text, re.I)}
        workplace = next(iter(workplace_terms)) if len(workplace_terms) == 1 else 'Unknown'
        jobs.append(DiscoveredJob(source='job_alert',source_id=sha256(key.encode()).hexdigest(),
            board=spec.board,company=company,title=title,description=excerpt if len(excerpt)>=30 else 'Complete posting description needed from the original job listing.',
            description_quality='snippet',location=location[:200],locations=[location[:200]] if location else [],
            employment_type=employment(parts[2] if len(parts)>2 else labels.get('employment type')), workplace=workplace,
            salary=parts[3] if len(parts)>3 else labels.get('salary',''),
            published_at=published, fetched_at=now,job_url=link,apply_url='',source_attribution=JOB_BOARDS[spec.board]+' job alert',
            provenance=provenance))
    return jobs


class JobAlertSource:
    is_live = True

    def __init__(self, *, reader, days, enabled, processed, remember):
        self.reader, self.days, self.enabled = reader, days, enabled
        self.processed, self.remember = processed, remember
        self.pending = {}

    def fetch_slice(self, spec, offset, limit, prioritize):
        enabled = lambda: self.enabled(spec.board) and self.checkpoint()
        if not enabled():
            return FetchResult(jobs=[],raw_count=0,endpoint='',status='disabled')
        reader = self.reader()
        try:
            if not reader.status().get('connected'):
                return FetchResult(jobs=[],raw_count=0,endpoint='',status='authentication required')
            now = datetime.now(timezone.utc)
            days = self.days()
            subject_terms = ' '.join(f'subject:"{term}"' for term in SUBJECT_PHRASES)
            query = f'newer_than:{days}d from:{spec.board}.com {{{subject_terms}}}'
            if spec.board == 'linkedin':
                # This address only sends job alerts, usually with a job title as the subject.
                query = (f'newer_than:{days}d {{from:{LINKEDIN_ALERT_SENDER} '
                         f'(from:linkedin.com {{{subject_terms}}})}}')
            jobs, done, counts = {}, [], Counter()
            for identifier, message in reader.job_alert_messages(query,self.processed,enabled=enabled):
                counts['Alert emails inspected'] += 1
                leads = extract_alert(message,spec,now,days)
                if not leads:
                    counts['Alerts missing paired posting details'] += 1
                    continue
                incoming = {job.job_url for job in leads} - jobs.keys()
                if len(incoming) + len(jobs) > limit:
                    counts['Alert emails deferred by budget'] += 1
                    continue  # Leave the complete alert for a later bounded search.
                counts['Individual alert listings extracted'] += len(leads)
                counts['Duplicate alert listings'] += len(leads)-len(incoming)
                counts['Alert emails processed'] += 1
                for job in leads:
                    prior = jobs.get(job.job_url)
                    if prior is None or _listing_evidence(job) > _listing_evidence(prior):
                        jobs[job.job_url] = job
                done.append(identifier)
            self.pending[spec.cache_key] = done
            return FetchResult(jobs=list(jobs.values()),raw_count=len(jobs),endpoint='',
                status='retrieved' if jobs else 'alerts need review' if counts else 'no fresh job alerts',
                intake=dict(counts))
        except GmailError:
            return FetchResult(jobs=[],raw_count=0,endpoint='',status='mailbox unavailable')

    def commit(self, key):
        for identifier in self.pending.pop(key, []):
            self.remember(identifier)
