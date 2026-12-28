"""Match employer receipts to existing prepared applications and retain minimal evidence."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses, parsedate_to_datetime
from hashlib import sha256
import json
import re
from urllib.parse import urlsplit

from .documents import export_excel
from .email_verification import content
from .employer_confirmation import _png, confirmation_routes
from .gmail import GmailError
from .job_search import _company_key
from .posting_review import employer_link, reviewed_application_links
from .receipt_platform import (employer_mail_hosts, organizational_mail_domain, posting_identity,
                               recruiting_organization, registered_employer_mail_hosts, trusted_sender)


ACCEPTANCE = re.compile(
    r"\b(?:we(?: have|['’]ve)? (?:successfully )?received your application|"
    r"we(?: now| already)? have your application|"
    r"your application (?:has been |was |is )?(?:successfully )?(?:received|submitted)|"
    r"application (?:received|submitted) successfully|"
    r"you(?: have|['’]ve) successfully applied|"
    r"we(?: are|['’]re) (?:excited|pleased|thrilled) to receive your application)\b", re.I)
SUBMISSION_THANKS = re.compile(r'\b(?:thank you|thanks) for (?:applying|(?:submitting )?your application)\b', re.I)
POSITION_RECEIPT = re.compile(r'\byour application for\s+(?:(?:the|our)\s+)?([^\r\n!?;]{1,160}?)'
                              r'(?:\s+(?:position|role))?\s+(?:has been|was) (?:successfully )?(?:received|submitted)\b', re.I)
APPLICATION_REVIEW = re.compile(r'\b(?:(?:we|our (?:hiring |recruiting )?team) will (?:now )?review your application|'
                                r"we(?: are|['’]re) reviewing your application|your application is (?:now )?under review)\b", re.I)
INITIAL_SUBJECT = re.compile(r'^(?:(?:thank you|thanks) for (?:applying|(?:submitting )?your application)|'
                             r'(?:your )?application (?:confirmation|(?:has been )?received|submitted))\b', re.I)
OTHER_MAIL = re.compile(r'^(?:re|fwd?|newsletter|job alert)\s*:|\b(?:interview|job alerts?|verify your (?:email|application)|'
                        r'security code|invitation to apply|complete your application|assessment invitation|'
                        r'job recommendations|new jobs for you|confirm your email|welcome to your account|'
                        r'application status update|update on your application)\b',re.I)
DECISION_MAIL = re.compile(r'\b(?:not moving forward|will not be moving forward|(?:going with|selected|pursuing) other candidates|'
                           r'will not move forward|decided not to move forward|schedule an interview|'
                           r'application (?:is|was|has been) (?:rejected|withdrawn|unsuccessful)|'
                           r'won[\'’]t be moving forward|not (?:selected|shortlisted)|no longer under consideration|'
                           r'regret to inform you|invite you (?:to|for) (?:an? )?interview)\b',re.I)
CONDITIONAL_DECISION = re.compile(r'\b(?:if|unless|in the event that|should(?=\s+(?:you|we|your application)\b))\s+'
                                  r'[^,.;!?]{0,100}\b(?:select\w*|shortlist\w*|move forward|moving forward|'
                                  r'consideration|unsuccessful|other candidates?|interview|accept\w* (?:our|an) offer)\b',re.I)
INCOMPLETE_APPLICATION = re.compile(
    r"\b(?:invit(?:e|ed|ing) you to apply|application (?:is|was) incomplete|"
    r"(?:haven['’]t|have not) (?:yet )?(?:received|submitted) (?:your|an) application|"
    r"your application (?:has|was|is) not (?:yet )?(?:been )?(?:received|submitted)|"
    r"your application (?:hasn['’]t|wasn['’]t) (?:yet )?(?:been )?(?:received|submitted)|"
    r"(?:once|when|until|if) your application (?:is|has been) (?:received|submitted)|"
    r"(?:to apply|to submit your application),? (?:click|visit|log in)|"
    r"(?:please |you must |you still need to )(?:complete|submit|verify) your application)\b", re.I)
BRANDED_THANKS = re.compile(r'(?:thank you|thanks) for (?:your interest in joining|your application to|applying to) (.+)', re.I)
TITLE_THANKS = re.compile(r'(?:thank you|thanks) for applying (?:to|for) (.+)', re.I)
ACKNOWLEDGED_ROLE = re.compile(r'\b(?:received|have|(?:excited|pleased|thrilled) to receive) your application for\s+(?:(?:the|our)\s+)?([^\r\n!?;]{1,160}?)'
                               r'(?:\s+(?:role|position))?(?=,\s+(?:and|but|which)\b|[!?;\n]|\.(?:\s|$)|$)', re.I)
PORTAL_CAPTION = re.compile(r'(?:access|view|track) (?:my|your) application', re.I)
OUTSIDE_SENDER = 'Authenticated sender is outside the verified provider or employer addresses.'
LEGAL_SUFFIX = re.compile(r'[\s,]+(?:incorporated|inc|corporation|corp|limited|ltd|l\.?l\.?c|l\.?l\.?p|p\.?l\.?c)\.?$', re.I)
LEGAL_FORMS = {'incorporated': 'inc', 'corporation': 'corp', 'limited': 'ltd'}
TITLE_WORDS = {'sr':'senior', 'jr':'junior', 'engr':'engineer', 'swe':'software engineer', 'mgr':'manager'}
TITLE_HEADS = {'engineer', 'analyst', 'architect', 'developer', 'scientist', 'manager', 'specialist'}
TITLE_RANKS = {'junior', 'senior', 'staff', 'principal', 'lead', 'associate', 'intern', 'director'}
TITLE_LEVELS = {'1':'i', '2':'ii', '3':'iii', '4':'iv', '5':'v'}
TITLE_LOCATION = re.compile(r'\s*\(([^()]{1,50}?)\s+based\)\s*$', re.I)


def _words(value):
    return re.sub(r'[^\w]+',' ',value.casefold()).strip()


def _title_words(value):
    return ' '.join(TITLE_WORDS.get(word, word) for word in _words(value).split()).split()


def _title_details(value):
    location = TITLE_LOCATION.search(value)
    if location:
        value = value[:location.start()]
    parts = re.split(r',|\s+[–—-]\s+', value, maxsplit=1)
    # A comma can separate a role from its specialization. Keep meaningful
    # qualifiers such as seniority and grade in the normalized title.
    key = _title_words(value)
    if len(parts) == 2:
        core, specialty = map(_title_words, parts)
        if 0 < len(specialty) <= 3 and set(core) & TITLE_HEADS:
            offset = next(index for index, word in enumerate(core) if word not in TITLE_RANKS)
            key = core[:offset] + specialty + core[offset:]
    if len(key) > 1 and key[-2] in TITLE_HEADS:
        key[-1] = TITLE_LEVELS.get(key[-1], key[-1])
    place = _words(location[1]) if location else ''
    return tuple(key), {'nyc':'new york city','new york':'new york city'}.get(place, place)


def _title_relation(observed, saved):
    left, left_place = _title_details(observed)
    right, right_place = _title_details(saved)
    if left_place and right_place and left_place != right_place or not left or not right:
        return 'conflict'
    if left == right:
        return 'equivalent'
    # Shortened titles may omit qualifiers, but never add or exchange them.
    # Only a standalone exact posting identifier can upgrade a partial title.
    observed_words, saved_words = set(left), set(right)
    common_heads = observed_words & saved_words & TITLE_HEADS
    distinctive = (observed_words & saved_words) - TITLE_HEADS - TITLE_RANKS - set(TITLE_LEVELS.values())
    if len(left) < len(right) and observed_words < saved_words and common_heads and distinctive:
        remaining = iter(right)
        if all(word in remaining for word in left):
            return 'partial'
    return 'conflict'


def _includes(value, phrase):
    return ' '+_words(phrase)+' ' in ' '+_words(value)+' ' if _words(phrase) else False


def _employer_name(value):
    base = LEGAL_SUFFIX.sub('', value.strip()).strip()
    return base if _words(base) else value


def _employer_key(value):
    return _words(_employer_name(value))


def _employer_matches(observed, saved):
    if _employer_key(observed) != _employer_key(saved):
        return False
    forms = set()
    for value in (observed, saved):
        if suffix := LEGAL_SUFFIX.search(value.strip()):
            form = re.sub(r'[^a-z]', '', suffix[0].casefold())
            forms.add(LEGAL_FORMS.get(form, form))
    return len(forms) <= 1


def _employer_pattern(value):
    return '(?:' + '|'.join(re.escape(name) for name in dict.fromkeys((value, _employer_name(value)))) + ')'


def _window(report, *, since=None):
    earliest = datetime.fromisoformat(report['earliest_at'])
    current = datetime.now(timezone.utc)
    if report['reported_at'] is None:
        return max(earliest, current-timedelta(days=30), since or earliest), current+timedelta(minutes=1)
    reported = datetime.fromisoformat(report['reported_at'])
    submitted = datetime.fromisoformat(report['submitted_at']) if report['submitted_at'] else None
    start = max(earliest, since or earliest, submitted-timedelta(minutes=5) if submitted else reported-timedelta(days=30))
    end = min(reported+timedelta(days=7),
              submitted+timedelta(days=7) if submitted else current+timedelta(minutes=1))
    return start, end


def _headers(message):
    headers = {}
    for item in message['payload'].get('headers',[])[:150]:
        headers.setdefault(item['name'].casefold(),[]).append(item['value'])
    return headers


def _authentication_evidence(headers, domain):
    """Read only Gmail's own result. Never infer authentication from From."""
    results = [value for value in headers.get('authentication-results',[])
               if re.match(r'^mx\.google\.com\s*;',value,re.I)]
    if len(results)!=1:
        return 'invalid' if results else 'missing'
    aligned = set()
    failed = set()
    organizational_dmarc = subdomain_signed = False
    for section in results[0].casefold().split(';')[1:]:
        result = re.match(r'^\s*(dkim|dmarc)\s*=\s*(pass|fail|permerror|policy)\b', section)
        if not result:
            continue
        method, outcome = result.groups()
        if outcome != 'pass':
            failed.add(method)
            continue
        properties = dict(re.findall(r'\bheader\.(d|i|from)\s*=\s*"?([^"\s()]+)"?', section))
        if method == 'dkim':
            signing_domain = properties.get('d') or properties.get('i', '').rpartition('@')[2]
            subdomain_signed |= signing_domain.endswith('.' + domain)
        else:
            signing_domain = properties.get('from')
            organization = organizational_mail_domain(domain)
            organizational_dmarc |= bool(organization and signing_domain == organization)
        if signing_domain == domain:
            aligned.add(method)
    # DMARC's relaxed alignment: the sender's own subdomain signed, and DMARC passed for the sender.
    if subdomain_signed and 'dmarc' in aligned:
        aligned.add('dkim')
    if organizational_dmarc and 'dkim' in aligned and 'dmarc' not in failed:
        aligned.add('dmarc')
    if aligned == {'dkim', 'dmarc'} and 'dmarc' not in failed:
        return 'aligned'
    if failed - aligned:
        return 'invalid'
    return 'partial' if aligned else 'missing'


def _authenticated(headers, domain):
    return _authentication_evidence(headers, domain) == 'aligned'


def _role_cues(text, company):
    # Compare whole role phrases so a Senior or differently scoped role cannot
    # be accepted simply because it contains words from the saved title.
    labeled = re.findall(r'^\s*(?:position|role|job(?: title)?)\s*:\s*([^\r\n]{1,180})$',text,re.I|re.M)
    phrased = re.findall(r'(?:appl(?:ying|ied) (?:for|to)|application (?:for|to))\s+(?:(?:the|our)\s+)?([^\r\n]{1,160}?)\s+'
                         r'(?:position\s+|role\s+)?at\s+'+_employer_pattern(company)+r'(?=\s*(?:$|[.!?;\n]))',text,re.I)
    positioned = re.findall(r'\byour application for\s+(?:(?:the|our)\s+)?([^\r\n]{1,160}?)\s+'
                            r'(?:position|role)(?=[.!?;\n]|\s+(?:and|at)\b|$)',text,re.I)
    position_of = re.findall(r'\byour application for\s+(?:the\s+)?(?:position|role) of\s+([^\r\n!?;]{1,160}?)'
                             r'(?=[.!?;](?:\s|$)|\s+at\s|\n|$)', text, re.I)
    applied_role = re.findall(r'\b(?:thank you|thanks) for applying for\s+(?:(?:the|our)\s+)?([^\r\n!?;]{1,160}?)\s+'
                              r'(?:position|role)(?=[.!?;\n]|$)', text, re.I)
    received = [] if phrased or positioned or position_of else ACKNOWLEDGED_ROLE.findall(text)
    return {role.strip() for role in [*labeled,*phrased,*positioned,*position_of,*applied_role,*received,*POSITION_RECEIPT.findall(text)] if _words(role)}


def _interest_roles(body, company):
    roles = re.findall(r'\b(?:thank you|thanks) for your interest in\s+(?:(?:the|our)\s+)?'
                       r'([^!?;]{1,160}?)\s+(?:position|role) at\s+' + _employer_pattern(company)
                       + r'(?=$|[.!?;](?:\s|$))', body, re.I)
    return {role.strip() for role in roles}


def _named_role_employers(body):
    return re.findall(r'\b(?:thank you|thanks) for (?:your interest in|applying for)\s+'
                      r'[^!?;]{1,180}?\s+(?:position|role) at\s+(.{1,100}?)(?=$|[.!?;](?:\s|$))',body,re.I)


def _application_portal(provider, links):
    # SmartRecruiters uses an application-specific tracking link in its
    # confirmation. Inspect only the visible label and URL shape in memory.
    if provider != 'smartrecruiters':
        return False
    for label, href in links:
        if PORTAL_CAPTION.fullmatch(label):
            link = urlsplit(href)
            if (link.scheme == 'https' and link.netloc == 'jobs.smartrecruiters.com'
                    and len(link.path.strip('/').split('/')) == 3 and link.query):
                return True
    return False


def _later_decision(text):
    for clause in re.split(r'(?<=[.!?;])\s+|\n+|\b(?:but|however|nevertheless)\b',text,flags=re.I):
        conditional = CONDITIONAL_DECISION.search(clause)
        if DECISION_MAIL.search(clause[:conditional.start()] if conditional else clause):
            return True
    return False


def match_confirmation(message, application, report, recipient, *, title_unique=True,
                       authenticate=_authenticated, since=None, diagnostics=None):
    """Return exact/ambiguous and minimal evidence, or ignore the message."""
    def reject(reason):
        if diagnostics is not None:
            diagnostics[reason] += 1
        return None

    try:
        start,end = _window(report, since=since)
        if report.get('recipient_sha256') and report['recipient_sha256']!=sha256(recipient.casefold().encode()).hexdigest():
            return reject('Saved recipient changed')
        if {'SPAM','TRASH','SENT','DRAFT'} & set(message.get('labelIds',[])):
            return reject('Excluded Gmail folder or message state')
        received = datetime.fromtimestamp(int(message['internalDate'])/1000,timezone.utc)
        headers = _headers(message)
        if any(len(headers.get(key,[]))!=1 for key in ('from','date','subject','message-id')):
            return reject('Missing or repeated message headers')
        sent = parsedate_to_datetime(headers['date'][0])
        if not sent.tzinfo or not start-timedelta(seconds=1)<=sent<=end or not start<=received<=end or abs((received-sent).total_seconds())>3600:
            return reject('Outside application receipt window')
        addresses = getaddresses(headers['from'])
        recipients = {addr.casefold() for _,addr in getaddresses(headers.get('to',[]))}
        if len(addresses)!=1 or recipients!={recipient.casefold()} or '@' not in addresses[0][1]:
            return reject('Sender or recipient mismatch')
        address = addresses[0][1].casefold()
        domain = address.rsplit('@',1)[1]
        subject = headers['subject'][0]
        if OTHER_MAIL.search(subject):
            return reject('Non-receipt subject')
        authenticated = authenticate(headers,domain)
        provenance = 'aligned' if authenticated else _authentication_evidence(headers,domain)
        if not authenticated and provenance in {'aligned', 'invalid'}:
            return reject('Aligned DKIM and DMARC not verified')
        links = []
        body = content(message['payload'], links=links)
        text = subject+'\n'+body
        compact_body = ' '.join(body.split())
        compact_text = subject + '\n' + compact_body
        if _later_decision(compact_text) or INCOMPLETE_APPLICATION.search(compact_text):
            return reject('Message contains a later decision or an incomplete application')
        company,title = application['company'],application['title']
        destination_url = application.get('verified_destination') or report['destination']
        route = posting_identity(destination_url, company, title)
        provider, tenant, requisition = route or ('', '', '')
        employer_host = urlsplit(employer_link(destination_url) if report['reported_at'] is None else destination_url).hostname
        employer_key = _employer_key(company).replace(' ', '')
        direct = domain in application.get('verified_employer_domains',())
        trusted = trusted_sender(route,address,employer_host,employer_key,
                                 employer_domains=application.get('verified_employer_domains',()))
        employers = re.findall(r'^\s*(?:employer|company)\s*:\s*([^\r\n]{1,100})$',body,re.I|re.M)
        employers.extend(_named_role_employers(compact_body))
        branded = BRANDED_THANKS.fullmatch(subject.strip().rstrip('!.')) or BRANDED_THANKS.fullmatch(_words(subject))
        claimed_names = [*employers, branded[1]] if branded else employers
        account = application.get('recruiting_account')
        known_names = (company, *application.get('recruiting_names', ()))
        account_names = []
        if account and not any(_company_key(name) == account for name in known_names):
            account_names = [name for name in claimed_names if _company_key(name) == account]
            if any(not _employer_matches(name, account_names[0]) for name in account_names):
                account_names = []
        names = tuple(dict.fromkeys((*known_names, *account_names)))
        interest_roles = set().union(*(_interest_roles(compact_body, name) for name in names))
        roles = set().union(*(_role_cues(text, name) for name in names)) | interest_roles
        subject_title = TITLE_THANKS.fullmatch(subject.strip().rstrip('!.'))
        if subject_title and any(_title_relation(subject_title[1], role) != 'conflict' for role in roles):
            roles.add(subject_title[1])
        elif branded:
            employers.append(branded[1])
        ids = set(re.findall(r'\b(?:requisition(?: id| number)?|job id|posting id)\s*[:#]\s*([A-Za-z0-9-]{3,80})\b',text,re.I))
        destination = urlsplit(destination_url)
        urls = [link.rstrip('.,') for link in re.findall(r'https://[^\s<>"\)]+',text)[:30]]
        urls.extend(href for _, href in links)
        route_in_text = False
        different_posting = False
        for url in urls:
            linked = posting_identity(url, company, title)
            if linked and linked[0]==provider and linked[1:]!=(tenant,requisition):
                different_posting = True
            if linked and linked == route:
                route_in_text = True
        if not route_in_text:
            route_in_text = any((link.scheme, link.netloc, link.path.rstrip('/')) ==
                                (destination.scheme, destination.netloc, destination.path.rstrip('/'))
                                for link in map(urlsplit, urls))
        has_review = bool(APPLICATION_REVIEW.search(compact_body))
        initial_subject = bool(INITIAL_SUBJECT.match(subject))
        portal = _application_portal(provider, links)
        if ACCEPTANCE.search(compact_text) or POSITION_RECEIPT.search(compact_body):
            acknowledgment = 'Explicit receipt'
        elif SUBMISSION_THANKS.search(compact_body):
            acknowledgment = 'Thanks for submitting'
        elif has_review and (initial_subject or portal and interest_roles):
            if not (trusted or route_in_text):
                return reject('Application review message lacks a bound sender or posting')
            acknowledgment = 'Application review with tracking link' if portal else 'Application review acknowledgment'
        elif initial_subject and (roles or ids or route_in_text) and not interest_roles:
            acknowledgment = 'Initial receipt subject with job details'
        else:
            return reject('No completed application acknowledgment')
        unverified_employer = any(not any(_employer_matches(observed, name) for name in names) for observed in employers)
        if unverified_employer and not (authenticated and trusted and route and route_in_text):
            return reject('Employer identity mismatch')
        relations = {_title_relation(role, title) for role in roles}
        if 'conflict' in relations:
            return reject('Exact role title mismatch')
        if ids and (not requisition or ids!={requisition}):
            return reject('Explicit requisition mismatch')
        if different_posting:
            return reject('Different posting link')
        exact_id = bool(requisition and (ids=={requisition} or route_in_text))
        exact_title = 'equivalent' in relations
        partial_title = bool(relations and not exact_title)
        employer_from_domain = direct or trusted and (provider=='workday' or not provider and employer_host and
            employer_key in {label.replace('-', '') for label in employer_host.split('.')[:-1]})
        employer_pattern = '(?:' + '|'.join(map(_employer_pattern, names)) + ')'
        employer_bound = bool(employers or interest_roles or route_in_text or employer_from_domain or re.search(
            r'\b(?:applying to|interest in joining(?:\s+(?:our|the)\s+team\s+at)?|role at|position at)\s+'+employer_pattern+r'(?=\s*[.!?;](?:\s|$)|\s*\n|\s*$)',text,re.I))
        if not (employer_bound or any(_includes(text,_employer_name(name)) for name in names) or trusted and exact_title):
            return reject('Employer identity mismatch')
        if not authenticated and not (trusted and employer_bound and (exact_title or exact_id) and
                                      (provenance == 'partial' or route_in_text and exact_title)):
            return reject('Aligned DKIM and DMARC not verified')
        reasons = []
        # A late receipt may belong to a newer application than the uncertain attempt.
        late = bool(report.get('attempt_id')) and received - datetime.fromisoformat(report['earliest_at']) > timedelta(hours=24)
        if late:
            reasons.append('This arrived more than a day after the uncertain attempt. Record it with record-receipt, saying whether you submitted again.')
        if not authenticated:
            reasons.append('Gmail did not verify both aligned DKIM and DMARC.')
        if not trusted:
            reasons.append(OUTSIDE_SENDER)
        if not employer_bound:
            reasons.append('The receipt does not bind the employer to the application.')
        if unverified_employer:
            reasons.append('The official posting matches, but the employer name in the receipt has no verified relationship.')
        if not exact_id and not exact_title:
            reasons.append('The receipt uses a shortened role title without an exact posting identifier.' if partial_title else
                           'The receipt does not identify the exact role or requisition.')
        elif not exact_id and not title_unique:
            reasons.append('More than one saved application has this employer and role title.')
        exact = not reasons
        matched_evidence = []
        if authenticated:
            matched_evidence.append('Gmail verified the sender')
        if employer_bound:
            matched_evidence.append('Employer identity matched')
        if direct:
            matched_evidence.append('Verified employer mail domain matched')
        if not unverified_employer and any(not _employer_matches(observed, company) for observed in employers):
            matched_evidence.append('Verified recruiting organization matched')
        if route_in_text:
            matched_evidence.append('Official posting link matched')
        elif exact_id:
            matched_evidence.append('Requisition matched')
        if exact_title or partial_title:
            matched_evidence.append('Role title matched' if exact_title else 'Shortened role title matched')
        fingerprint = sha256(headers['message-id'][0].strip().casefold().encode()).hexdigest()
        plausible_direct = bool(route and (exact_id or exact_title) and any(
            employer_mail_hosts(domain,_employer_key(name).replace(' ','')) for name in names))
        return {'exact':exact,'message_id_sha256':fingerprint,'sender_domain':domain,
                'received_at':received.isoformat(),'aligned_dkim_dmarc':authenticated,
                'identity':'requisition' if exact_id else 'exact role' if exact_title else 'shortened role' if partial_title else 'employer only',
                'application_received_language':True, 'acknowledgment_format':acknowledgment,
                'matched_evidence':matched_evidence, 'review_reasons':reasons,
                'review_confirmable':bool(not late and authenticated and (trusted or plausible_direct) and employer_bound and not unverified_employer)}
    except (KeyError, TypeError, ValueError, OverflowError, OSError, GmailError):
        return reject('Message format could not be verified')


class GmailConfirmationMailbox:
    """Gmail-specific retrieval stays behind a small message-source interface."""
    def __init__(self, client):
        self.client = client
        self.searches = 0
        self.begin_scan()

    provider = 'gmail'
    authenticate = staticmethod(_authenticated)

    def begin_scan(self):
        self.seen = set()
        self.deferred_search_windows = 0

    def _messages(self, recipient, start, end, terms):
        self.searches += 1
        return self.client.messages(f'to:{recipient} after:{int(start.timestamp())-1} before:{int(end.timestamp())+1} '
                                    + terms, seen=self.seen)

    def confirmations_for(self, candidates, recipient, *, since=None):
        status = self.client.status()
        if not status['connected'] or status['email'].casefold()!=recipient.casefold():
            raise GmailError('Connect Gmail for the saved applicant email before checking.')
        if not re.fullmatch(r'[A-Za-z0-9_.+\-]+@[A-Za-z0-9.\-]+',recipient):
            raise GmailError('The saved applicant email needs review.')
        windows = []
        for app, report in candidates:
            start, end = _window(report, since=since)
            if start <= end:
                windows.append((app, report, start, end))
        if not windows:
            return []
        terms = set()
        for app, report, _, _ in windows:
            names = (app['company'], *app.get('recruiting_names', ()))
            terms.update('"'+clean+'"' for value in (app['title'], *names, *map(_employer_name, names))
                         if (clean := _words(value)))
            if route := posting_identity(app.get('verified_destination') or report['destination'],app['company'],app['title']):
                terms.add('"'+route[2]+'"')
        start, end = min(window[2] for window in windows), max(window[3] for window in windows)
        query = ('{"application received" "received your application" "for applying" '
                                  '"application submitted" "your application has been received" '
                                  '"thank you for your interest in joining" "for submitting your application" '
                                  '"thank you for your application" "we have your application" "successfully applied" '
                                  '"will review your application" "are reviewing your application" '
                 '"your application is under review" "application confirmation"} {'+' '.join(sorted(terms))+'}')
        try:
            return self._messages(recipient, start, end, query)
        except GmailError as error:
            if str(error)!='Too many verification candidates. Needs Attention.':
                raise
        if len(windows)<2:
            # One employer with too much mail must not stop every other check: read the last two days,
            # and report that the older part was skipped.
            self.deferred_search_windows = getattr(self, 'deferred_search_windows', 0) + 1
            recent = max(start, datetime.now(timezone.utc) - timedelta(days=2))
            if not start < recent <= end:
                return []
            try:
                return self._messages(recipient, recent, end, query)
            except GmailError as error:
                if str(error)!='Too many verification candidates. Needs Attention.':
                    raise
                return []
        middle = len(windows)//2
        narrowed = [(app, report) for app, report, _, _ in windows]
        return [*self.confirmations_for(narrowed[:middle], recipient, since=since),
                *self.confirmations_for(narrowed[middle:], recipient, since=since)]

    def supplemental_confirmations(self, candidates, recipient, *, since=None):
        """Find receipts without indexed company, title or known sender text."""
        current = datetime.now(timezone.utc)
        windows = [_window(report, since=since) for _, report in candidates]
        terms = ('{subject:"thank you for applying" subject:"thanks for applying" '
                 'subject:"for your application" subject:"application confirmation" '
                 'subject:"application received" subject:"application submitted" '
                 '"we received your application" "we have received your application" '
                 '"thanks for submitting your application" "application submitted successfully" '
                 '"your application was submitted" "your application has been received"}')
        def search(start, end, *, split=True):
            try:
                return self._messages(recipient, start, end, terms)
            except GmailError as error:
                if str(error) != 'Too many verification candidates. Needs Attention.':
                    raise
                if not split:
                    self.deferred_search_windows += 1
                    return []
            middle = start + (end-start)/2
            return [*search(start, middle, split=False), *search(middle, end, split=False)]

        messages = []
        for days in range(0, 30, 7):
            lower = current - timedelta(days=min(days+7, 30))
            upper = current - timedelta(days=days) if days else current + timedelta(minutes=1)
            overlaps = [(max(lower, start), min(upper, end)) for start, end in windows if max(lower, start) <= min(upper, end)]
            if overlaps:
                messages.extend(search(min(start for start, _ in overlaps), max(end for _, end in overlaps)))
        return messages

    def confirmations(self, application, report, recipient):
        return self.confirmations_for([(application, report)], recipient)


def pending_reports(engine, owner):
    from .application_queue import rejected_opportunity

    with engine.db.connect() as conn:
        rows = conn.execute('''SELECT a.id, a.job_id,j.company,j.title,n.details_json
            FROM application_queue_notes n JOIN applications a ON a.applicant_id=n.applicant_id AND a.job_id=n.job_id
            JOIN jobs j ON j.id=a.job_id LEFT JOIN confirmed_submissions s ON s.application_id=a.id
            WHERE a.applicant_id=? AND n.archived=0 AND s.application_id IS NULL AND json_extract(n.details_json,'$.submission_report.application_id')=a.id
            ORDER BY n.updated_at,a.id''',(owner,)).fetchall()
    return [(dict(row),details['submission_report']) for row in rows
            if not rejected_opportunity(details := json.loads(row['details_json']))]


def confirmation_candidates(engine, owner):
    from .application_queue import submission_protection
    from .discovery import canonical_url

    reported = pending_reports(engine, owner)
    career_sites = _receipt_career_sites(engine.workspace)
    protected, historical = submission_protection(engine, owner)
    destinations = {}
    for job_id, destination in reviewed_application_links(engine.db, owner, engine.workspace):
        destinations.setdefault(job_id, set()).add(destination)
    with engine.db.connect() as conn:
        recruiting = _saved_recruiting_contexts(conn, owner)
        for app, scope in reported:
            _attach_recruiting_names(app,scope,recruiting,career_sites)
        rows = conn.execute('''SELECT a.id,a.job_id,j.company,j.title FROM applications a JOIN jobs j ON j.id=a.job_id
            WHERE a.applicant_id=? AND a.status='READY' ORDER BY a.created_at DESC,a.id''', (owner,)).fetchall()
        for row in rows:
            scope = engine.db.attempted_email_scope(conn,row['id'],owner)
            if not scope and row['job_id'] in protected and protected[row['job_id']]!='Confirmation pending':
                continue
            scope = scope or engine.db.prepared_email_scope(conn,row['id'],owner)
            if not scope or canonical_url(scope['destination']) in historical:
                continue
            app = dict(row)
            app.update(company=scope['company'], title=scope['title'])
            aliases = destinations.get(row['job_id'],set()) if not scope.get('attempt_id') else set()
            if len(aliases)==1:
                app['verified_destination'] = next(iter(aliases))
            elif len(aliases)>1:
                app['route_ambiguous'] = True
            _attach_recruiting_names(app,scope,recruiting,career_sites)
            reported.append((app, scope))
    return reported


def _receipt_career_sites(workspace):
    from .posting_resolution import load_career_sites
    try:
        return load_career_sites(workspace)
    except (OSError,ValueError):
        return {}


def _attach_recruiting_names(app, scope, contexts, career_sites):
    route, names, account, _ = contexts.get(app['id'], (None, (), '', ()))
    destination = app.get('verified_destination') or scope['destination']
    if route and (names or account) and posting_identity(destination, app['company'], app['title']) == route:
        app['recruiting_names'] = names
        app['recruiting_account'] = account
    route = posting_identity(destination,app['company'],app['title'])
    app['verified_employer_domains'] = registered_employer_mail_hosts(
        route,(app['company'],*app.get('recruiting_names',())),career_sites)


def _saved_recruiting_contexts(conn, owner):
    rows = conn.execute('''SELECT a.id,j.company,j.title,j.url,
        json_extract(r.configuration_json,'$.job_snapshot') AS snapshot,
        json_extract(o.payload_json,'$.apply_url') AS posting_url,
        json_extract(o.payload_json,'$.source') AS posting_source,
        json_extract(o.payload_json,'$.company') AS posting_company,
        json_extract(o.payload_json,'$.title') AS posting_title,
        json_extract(o.payload_json,'$.provenance') AS posting_provenance
        FROM applications a JOIN jobs j ON j.id=a.job_id
        LEFT JOIN runs r ON r.id=a.latest_run_id AND r.application_id=a.id
        LEFT JOIN job_observations o ON o.id=json_extract(r.configuration_json,'$.source_observation_id') AND o.job_id=a.job_id
        WHERE a.applicant_id=?''', (owner,))
    contexts = {}
    for row in rows:
        snapshot = json.loads(row['snapshot'] or '{}')
        observed = {'url':row['posting_url'], 'source':row['posting_source'], 'company':row['posting_company'],
                    'title':row['posting_title'], 'provenance':json.loads(row['posting_provenance'] or '{}')}
        company, title = snapshot.get('company') or row['company'], snapshot.get('title') or row['title']
        route = posting_identity(snapshot.get('url') or row['url'], company, title)
        names, account = recruiting_organization(observed, route, row['company'], row['url'])
        roles = ((row['company'], row['title']), (company, title), *((name, title) for name in names))
        contexts[row['id']] = route, names, account, roles
    return contexts


def _export(engine, owner):
    try:
        export_excel(engine.workspace,engine.db,owner)
        return False
    except OSError:
        return True


def _sync_copy(engine, owner, app_id):
    from .application_folders import sync_package
    try:
        sync_package(engine,owner,{'application_id':app_id})
    except (OSError,ValueError):
        pass  # The confirmed ledger remains authoritative.


def _saved_role_keys(engine, owner):
    keys = defaultdict(set)
    tenant_keys = defaultdict(set)
    with engine.db.connect() as conn:
        contexts = _saved_recruiting_contexts(conn, owner)
    for identifier, (route, _, _, roles) in contexts.items():
        for company, title in roles:
            title_key = _title_details(title)[0]
            keys[_employer_key(company), title_key].add(identifier)
            if route:
                tenant_keys[route[:2], title_key].add(identifier)
    return keys, tenant_keys


def _brand_domain(domain, company):
    """Exactly <employer>.<usual ending>: a brand name in front of another domain is a lookalike."""
    name, _, ending = domain.partition('.')
    key = _employer_key(company).replace(' ', '')
    return len(key) >= 4 and name.replace('-', '') == key and ending in {'com', 'io', 'ai', 'co', 'xyz', 'net', 'org'}


def _queue_mail(mailbox, candidates, recipient):
    """Mail for the waiting jobs. A search too broad to read in full never stops the whole check."""
    pooled = getattr(mailbox, 'confirmations_for', None)
    if not pooled:
        return [m for app, report, _ in candidates for m in mailbox.confirmations(app, report, recipient)]
    skipped = getattr(mailbox, 'deferred_search_windows', 0)  # begin_scan resets the earlier count
    mailbox.begin_scan()

    def search(batch, since=None):
        try:
            return pooled(batch, recipient, since=since)
        except GmailError as error:
            if str(error) != 'Too many verification candidates. Needs Attention.':
                raise
            return None

    found = []
    for app, report, _ in candidates:
        messages = search([(app, report)])
        if messages is None:  # too much mail over 30 days: the last two days hold a form just submitted
            messages = search([(app, report)], datetime.now(timezone.utc) - timedelta(days=2))
        if messages is None:
            skipped += 1
        else:
            found.extend(messages)
    mailbox.deferred_search_windows = getattr(mailbox, 'deferred_search_windows', 0) + skipped
    return found


def match_queue(engine, owner, mailbox, waiting):
    """Employer emails that name exactly one waiting job: [(job, match)]. Writes nothing."""
    if not waiting:
        return []
    recipient = engine.db.profile(owner).email
    with engine.db.connect() as conn:
        saved = conn.execute('SELECT id,company,title FROM jobs').fetchall()
        used = ' '.join([row[0] for row in conn.execute('SELECT confirmation_reference FROM confirmed_submissions')]
                        + [row[0] for row in conn.execute('SELECT evidence_json FROM submission_receipts')])
    candidates = []
    for job in waiting:
        report = {'destination': job['form_url'], 'earliest_at': job['saved_at'], 'reported_at': None,
                  'submitted_at': None}
        candidates.append(({'id': job['job_id'], 'company': job['company'], 'title': job['title']}, report, job))
    messages = {message['id']: message for message in _queue_mail(mailbox, candidates, recipient)}
    exact = {}
    for message in messages.values():
        hits = []
        for app, report, job in candidates:
            title_key = _title_details(app['title'])[0]
            unique = not any(row['id'] not in job['copies'] and _title_details(row['title'])[0] == title_key
                             and _employer_key(row['company']) == _employer_key(app['company']) for row in saved)
            match = match_confirmation(message, app, report, recipient, title_unique=unique,
                                       authenticate=getattr(mailbox, 'authenticate', _authenticated))
            # A form you just filled: the employer's own brand domain is enough when everything else is exact.
            if match and (match['exact'] or match['review_confirmable'] and match['identity'] != 'shortened role'
                          and match['review_reasons'] == [OUTSIDE_SENDER]
                          and _brand_domain(match['sender_domain'], app['company'])):
                hits.append((job, match))
        if len(hits) == 1 and hits[0][1]['message_id_sha256'] not in used:
            job, match = hits[0]
            exact.setdefault(job['job_id'], (job, match))
    return list(exact.values())


def check_queue_confirmations(engine, owner, mailbox):
    """Record receipts for forms filled from the review queue, which have no prepared document run."""
    from . import receipts, review_answers, saved_documents
    counts = {'confirmed': 0, 'review': 0}
    for job, match in match_queue(engine, owner, mailbox, review_answers.awaiting_receipt(engine, owner)):
        try:
            result = receipts.record_receipt(
                engine, owner, job_id=job['job_id'], kind='email_seen', submitted_at=match['received_at'],
                destination=job['form_url'], other_address=True,
                evidence=(f"Employer email from {match['sender_domain']} matched by {match['identity']}. "
                          f"email-sha256-{match['message_id_sha256']}"))
        except ValueError:
            counts['review'] += 1  # an earlier uncertain attempt or a different address: the user decides
            continue
        if result['result'] != 'unchanged':
            counts['confirmed'] += 1
            try:
                saved_documents.save(engine, owner, job['job_id'])
            except (ValueError, OSError, KeyError):
                pass  # the receipt is saved; only the folder copy failed
    return counts


def check_unsubmitted_recovery_receipts(engine, owner, app_id, session_id, mailbox):
    """Compare only this closed session's candidate receipts and leave the mailbox and ledger alone."""
    from .manual_opportunity import public_link

    with engine.db.connect() as conn:
        scope = engine.db.prepared_email_scope(conn,app_id,owner,recovery_session_id=session_id)
        if not scope:
            raise ValueError('The closed session or validated document scope changed during recovery.')
        app = {'id':app_id,'company':scope['company'],'title':scope['title']}
        destination, = conn.execute('SELECT destination_url FROM employer_sessions WHERE id=?',(session_id,)).fetchone()
        if verified := public_link(destination):
            app['verified_destination'] = verified
        _attach_recruiting_names(app,scope,_saved_recruiting_contexts(conn,owner),_receipt_career_sites(engine.workspace))
    recipient = engine.db.profile(owner).email
    role_keys, tenant_keys = _saved_role_keys(engine,owner)
    title_key = _title_details(app['title'])[0]
    competing = set().union(*(role_keys[_employer_key(name),title_key]
                              for name in (app['company'],*app.get('recruiting_names',()))))
    if route := posting_identity(app.get('verified_destination') or scope['destination'],app['company'],app['title']):
        competing.update(tenant_keys[route[:2],title_key])
    if begin_scan := getattr(mailbox,'begin_scan',None):
        begin_scan()
    messages = {item['id']:item for item in mailbox.confirmations(app,scope,recipient)}
    if supplemental := getattr(mailbox,'supplemental_confirmations',None):
        for item in supplemental([(app,scope)],recipient):
            messages[item['id']] = item
    if getattr(getattr(mailbox,'client',None),'cancel',None) and mailbox.client.cancel.is_set():
        raise GmailError('Gmail checking was cancelled.')
    if getattr(mailbox,'deferred_search_windows',0):
        raise GmailError('The receipt search was incomplete. Keep the application protected and retry the check.')
    for message in messages.values():
        match = match_confirmation(message,app,scope,recipient,title_unique=competing=={app_id},
                                   authenticate=getattr(mailbox,'authenticate',_authenticated))
        if match and (match['exact'] or match['review_confirmable'] or match['aligned_dkim_dmarc'] and
                      match['identity'] in {'requisition','exact role'}):
            return True,len(messages)
    return False,len(messages)


def check_confirmations(engine, owner, mailbox, *, since=None):
    candidates = confirmation_candidates(engine,owner)
    recipient = engine.db.profile(owner).email
    counts = {'checked':0,'confirmed':0,'review':0,'export_pending':False}
    with engine.db.connect() as conn:
        pending_export = conn.execute("SELECT 1 FROM application_queue_notes WHERE applicant_id=? AND json_extract(details_json,'$.confirmation_export_pending')=1 LIMIT 1",(owner,)).fetchone()
    if pending_export:
        counts['export_pending'] = _export(engine,owner)
    role_keys, tenant_keys = _saved_role_keys(engine, owner)
    rejections = Counter()
    decisions = Counter()
    found = {}
    pooled = getattr(mailbox,'confirmations_for',None)
    search_start = getattr(mailbox, 'searches', 0)
    if begin_scan := getattr(mailbox, 'begin_scan', None):
        begin_scan()
    messages = {}
    inspected_ids = set()
    comparisons = 0
    if pooled:
        for index in range(0,len(candidates),5):
            for message in pooled(candidates[index:index+5],recipient,since=since):
                messages[message['id']] = message
        if candidates and (supplemental := getattr(mailbox, 'supplemental_confirmations', None)):
            for message in supplemental(candidates, recipient, since=since):
                messages[message['id']] = message
    for app,report in candidates:
        counts['checked'] += 1
        title_key = _title_details(app['title'])[0]
        names = (app['company'], *app.get('recruiting_names', ()))
        competing = set().union(*(role_keys[_employer_key(name), title_key] for name in names))
        if route := posting_identity(app.get('verified_destination') or report['destination'], app['company'], app['title']):
            competing.update(tenant_keys[route[:2], title_key])
        title_unique = competing == {app['id']}
        for message in messages.values() if pooled else mailbox.confirmations(app,report,recipient):
            comparisons += 1
            if message.get('id'):
                inspected_ids.add(message['id'])
            match = match_confirmation(message,app,report,recipient,title_unique=title_unique,
                                       authenticate=getattr(mailbox,'authenticate',_authenticated),since=since,
                                       diagnostics=rejections)
            if match:
                if app.get('route_ambiguous'):
                    match['exact'] = False
                    match['review_reasons'].append('Multiple saved employer destinations need applicant review.')
                matches = found.setdefault(match['message_id_sha256'],{})
                matches[app['id']] = (app,report,match)
    if getattr(getattr(mailbox,'client',None),'cancel',None) and mailbox.client.cancel.is_set():
        raise GmailError('Gmail checking was cancelled.')
    # A different, weaker email should not leave an already confirmed record
    # in the review count for this same check.
    groups = sorted(found.values(),key=lambda group:sum(item[2]['exact'] for item in group.values()) != 1)
    reviewed = set()
    for matches in groups:
        exact_matches = [item for item in matches.values() if item[2]['exact']]
        if len(exact_matches) == 1:
            app, report, match = exact_matches[0]
            matches = {app['id']: (app, report, match)}
        for app,report,match in matches.values():
            if match['exact'] and len(matches)==1:
                evidence = {key:value for key,value in match.items() if key not in {'exact','review_reasons','review_confirmable'}}
                evidence.update(source=getattr(mailbox,'provider','gmail'),application_id=app['id'],document_run_id=report['document_run_id'])
                if report['reported_at'] is None:
                    evidence['verified_destination'] = app.get('verified_destination') or report['destination']
                reference = 'email-sha256-'+match['message_id_sha256']
                if engine.db.confirm_reported_submission(app['id'],owner,report,reference,evidence):
                    counts['confirmed'] += 1
                    decisions['Confirmed by exact requisition' if match['identity']=='requisition'
                              else 'Confirmed by exact role and employer'] += 1
                    _sync_copy(engine,owner,app['id'])
                else:
                    decisions['Confirmation already recorded, dismissed or application scope changed'] += 1
            else:
                reasons = list(match['review_reasons'])
                if len(matches)>1:
                    reasons.append('The email matches more than one saved application.')
                review = {key:match[key] for key in ('sender_domain','received_at','identity','message_id_sha256',
                                                     'matched_evidence','aligned_dkim_dmarc')}
                review.update(source=getattr(mailbox,'provider','gmail'),reasons=reasons,can_confirm=match['review_confirmable'])
                if report['reported_at'] is None:
                    if not match['review_confirmable'] and match['identity']=='employer only':
                        decisions['Employer-only receipt from an unverified sender or employer'] += 1
                        continue
                    review['verified_destination'] = app.get('verified_destination') or report['destination']
                if engine.db.update_confirmation_email_review(app['id'],owner,report,review=review):
                    reviewed.add(app['id'])
                    decisions.update(reasons)
                else:
                    decisions['Review already recorded, dismissed or application scope changed'] += 1
    counts['review'] = len(reviewed)
    queued = check_queue_confirmations(engine, owner, mailbox)
    counts['confirmed'] += queued['confirmed']
    counts['review'] += queued['review']
    if counts['confirmed']:
        counts['export_pending'] = _export(engine,owner)
    counts['receipt_messages'] = len(found)
    counts['diagnostics'] = {'searches': getattr(mailbox, 'searches', 0) - search_start, 'messages': len(inspected_ids),
                             'comparisons': comparisons, 'receipt_messages': counts['receipt_messages'],
                             'deferred_search_windows': getattr(mailbox, 'deferred_search_windows', 0),
                             'rejected_comparisons': dict(rejections), 'decisions': dict(decisions)}
    return counts


def review_confirmation_email(engine, owner, app_id, fingerprint, *, dismiss=False, witnessed=False):
    if not isinstance(fingerprint,str) or not re.fullmatch(r'[a-f0-9]{64}',fingerprint):
        raise ValueError('Select the saved email match.')
    app = engine.db.application(app_id,owner)
    with engine.db.connect() as conn:
        note = conn.execute('SELECT details_json FROM application_queue_notes WHERE applicant_id=? AND item_key=?',
                            (owner,'job:'+app['job_id'])).fetchone()
    detail = json.loads(note['details_json']) if note else {}
    review = detail.get('confirmation_review',{})
    report = detail.get('submission_report') or review.get('prepared_scope')
    if not report or review.get('message_id_sha256')!=fingerprint:
        raise ValueError('The saved email match changed. Refresh the application.')
    if dismiss:
        if not engine.db.update_confirmation_email_review(app_id,owner,report,dismiss=fingerprint):
            raise ValueError('The saved email match is no longer available.')
        return {'message':'Email match dismissed.'}
    if not (witnessed and review.get('can_confirm')):
        raise ValueError('Check the original authenticated email and confirm it identifies this exact role.')
    evidence = {key:review[key] for key in ('source','sender_domain','received_at','identity','message_id_sha256')}
    evidence.update(application_id=app_id,document_run_id=report['document_run_id'],aligned_dkim_dmarc=True,
                    application_received_language=True,applicant_verified_exact_match=True)
    if report['reported_at'] is None:
        evidence['verified_destination'] = review.get('verified_destination') or report['destination']
    if not engine.db.confirm_reported_submission(app_id,owner,report,'email-sha256-'+fingerprint,evidence,email_review=review):
        raise ValueError('This application or receipt was already recorded or dismissed.')
    _sync_copy(engine,owner,app_id)
    pending = _export(engine,owner)
    return {'message':'Employer confirmation recorded.'+(' Excel export is pending.' if pending else '')}


def record_reported_confirmation(engine, owner, app_id, url, *, witnessed, screenshot):
    app = engine.db.application(app_id,owner)
    with engine.db.connect() as conn:
        report = engine.db._report_for(conn,owner,app['job_id'])
    route = confirmation_routes(report['destination'],app['company'],app['title']) if report else None
    if not (route and witnessed and screenshot and url.strip()==route[3]):
        raise ValueError('For a reported application, provide the exact official success URL and a screenshot you witnessed for this role.')
    image = _png(screenshot)
    digest = sha256(image).hexdigest()
    directory = engine.workspace.path('submission-receipts','reported',app_id)
    directory.mkdir(parents=True,exist_ok=True)
    target = directory/(digest+'.png')
    if not target.exists():
        with target.open('xb') as stream:
            stream.write(image)
    if sha256(target.read_bytes()).hexdigest()!=digest:
        raise ValueError('The saved screenshot could not be verified.')
    evidence = {'source':'applicant-witnessed employer page','application_id':app_id,
                'confirmation_url':route[3],'requisition':route[1],'screenshot_sha256':digest,
                'evidence_path':str(target.relative_to(engine.workspace.root))}
    accepted = engine.db.confirm_reported_submission(app_id,owner,report,'witnessed-sha256-'+digest,evidence,manual=True)
    if not accepted:
        raise ValueError('This application or evidence was already recorded.')
    return {'export_pending':_export(engine,owner)}
