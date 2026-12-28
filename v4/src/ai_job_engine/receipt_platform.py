"""Identify public posting links and candidate-mail senders for receipt matching."""
import re
from urllib.parse import urlsplit
from uuid import UUID

from .discovery import canonical_url
from .employer_confirmation import confirmation_routes
from .job_search import _company_key, official_identity


_ATS_DOMAINS = {'greenhouse': 'greenhouse.io', 'lever': 'lever.co'}
_ATS_ADDRESSES = {
    'greenhouse': {'no-reply@us.greenhouse-mail.io', 'no-reply@eu.greenhouse-mail.io'},
    'smartrecruiters': {'notification@smartrecruiters.com'},
    'ashby': {'no-reply@ashbyhq.com'},
}
_WORKABLE_DOMAINS = {'candidates.workablemail.com', 'jobs.workablemail.com'}


def organizational_mail_domain(domain):
    """Known ATS organizational domains Gmail may report for a signed subdomain."""
    return next((root for root in _ATS_DOMAINS.values() if domain.endswith('.' + root)), '')


def recruiting_organization(snapshot, route, ledger_company, ledger_url):
    """Recover names and the account bound to the exact prepared posting."""
    if not route or posting_identity(snapshot.get('url'), snapshot.get('company'), snapshot.get('title')) != route:
        return (), ''
    provenance = snapshot.get('provenance', {})
    resolved = provenance.get('official_verification') == 'Exact posting found' and snapshot.get('source') == route[0]
    if not resolved:
        return (), ''
    explicitly_bound = tuple(provenance.get('recruiting_' + key) for key in ('provider', 'tenant', 'posting')) == route
    names = []
    if explicitly_bound:
        names.extend(provenance.get('recruiting_' + key) for key in ('brand', 'organization', 'parent'))
    if posting_identity(ledger_url, ledger_company, snapshot.get('title')) == route:
        # Older snapshots kept the verified brand and the ledger's ATS account
        # label separately. Corroborate that label against the exact tenant.
        if _company_key(ledger_company) == _company_key(route[1]):
            names.append(ledger_company)
    account = _company_key(route[1]) if re.fullmatch(r'[A-Za-z0-9_-]{3,80}', route[1]) else ''
    return tuple(dict.fromkeys(name for name in names if name and name != snapshot.get('company'))), account


def posting_identity(url, company, title):
    """Return the provider, tenant and requisition of a recognized public route."""
    try:
        parsed = urlsplit(canonical_url(url))
    except (AttributeError, TypeError, ValueError):
        return None
    clean = parsed._replace(query='', fragment='').geturl()
    if route := confirmation_routes(clean, company, title):
        return route[0], parsed.path.split('/')[1].casefold(), route[1]
    if identity := official_identity(clean):
        provider, tenant, requisition = identity
        if provider in {'ashby', 'smartrecruiters'}:
            return provider, tenant.casefold(), requisition
    if parsed.hostname == 'jobs.smartrecruiters.com':
        match = re.fullmatch(r'/oneclick-ui/company/([A-Za-z0-9_-]+)/publication/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})', parsed.path, re.I)
        if match:
            return 'smartrecruiters', match[1].casefold(), str(UUID(match[2]))
    if parsed.hostname == 'apply.workable.com':
        match = re.fullmatch(r'/([A-Za-z0-9_-]+)/j/([A-Za-z0-9]+)(?:/apply)?', parsed.path)
        if match:
            return 'workable', match[1].casefold(), match[2]
    if re.fullmatch(r'[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com', parsed.hostname):
        match = re.fullmatch(r'/(?:[a-z]{2}-[A-Z]{2}/)?[^/]+/job/(?:[^/]+/)*[^/]+_([A-Za-z0-9-]+)(?:/apply(?:/[^/]+)?)?', parsed.path)
        if match:
            return 'workday', parsed.hostname, match[1]
    return None


def employer_mail_hosts(host, employer_key):
    """Recognize exact brand hosts and conventional career subdomains without accepting suffix lookalikes."""
    labels = (host or '').casefold().split('.')
    root = labels[1:] if labels[0] in {'www','careers','jobs','recruiting'} else labels
    if len(root)>1 and root[0].replace('-','')==employer_key and len(employer_key)>=4:
        return {'.'.join(labels),'.'.join(root)}
    return set()


def registered_employer_mail_hosts(route, names, registry):
    """Pair an approved employer website with the original recruiting account."""
    from .posting_resolution import _board_identity

    hosts = set()
    for name in names:
        key = _company_key(name)
        urls = registry.get(key,())
        if not route or not any((board[0],board[1].casefold())==route[:2]
                                for url in urls if (board := _board_identity(url))):
            continue
        for url in urls:
            hosts.update(employer_mail_hosts(urlsplit(url).hostname,key))
    return hosts


def trusted_sender(identity, address, employer_host, employer_key, *, employer_domains=()):
    domain = address.rsplit('@', 1)[1]
    if domain in employer_domains:
        return True
    if not identity:
        if domain == employer_host or domain in employer_mail_hosts(employer_host, employer_key):
            return True
        prefix, _, parent = (employer_host or '').partition('.')
        return (prefix in {'careers', 'jobs', 'recruiting'} and parent == domain
                and parent.split('.')[0].replace('-', '') == employer_key)
    provider, tenant, _ = identity
    ats_domain = _ATS_DOMAINS.get(provider)
    if ats_domain and (domain == ats_domain or domain.endswith('.' + ats_domain)):
        return True
    if address in _ATS_ADDRESSES.get(provider, ()):
        return True
    if provider == 'workable':
        return domain in _WORKABLE_DOMAINS
    if provider == 'workday':
        workday_tenant = tenant.split('.', 1)[0]
        return address == workday_tenant + '@myworkday.com' or domain == tenant.replace('.myworkdayjobs.com', '.myworkday.com')
    return domain == employer_host
