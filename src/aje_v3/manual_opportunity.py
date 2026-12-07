"""Document-only routes with their original public application link."""
import ipaddress
from datetime import datetime, timezone
import re
from urllib.parse import urlsplit

from .discovery import canonical_url


def public_link(value):
    try:
        url=canonical_url(value)
        host=urlsplit(url).hostname
        if '.' not in host or host.endswith(('.local','.localhost','.internal','.test')):
            return ''
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return value if value.strip()==value else url
    except (ValueError,AttributeError,TypeError):
        pass
    return ''


def himalayas_link(job):
    """Preserve every character in the API-supplied Apply URL."""
    if job.source == 'himalayas' or job.provenance.get('discovery_source') == 'Himalayas':
        url = job.provenance.get('required_application_link') or job.apply_url
        return url if url and url.strip() == url and public_link(url) else ''
    return ''


def manual_destination(job):
    """Return the publisher's link without dereferencing it or opening a form."""
    from .posting_review import employer_link

    saved=job.provenance
    if job.expires_at and job.expires_at <= datetime.now(timezone.utc):
        return None
    from .posting_review import MANUAL_VERIFIED, posting_verification
    if posting_verification(job, {}) == MANUAL_VERIFIED:
        return {'url': himalayas_link(job) or job.apply_url, 'label': 'Open listing for manual application', 'verified': True,
                'instructions': 'Use the application option on the listing to finish and submit yourself.'}
    if employer_link(saved.get('verified_reviewed_manual')):
        url = himalayas_link(job) or public_link(job.apply_url)
        if url:
            return {'url': url, 'label': 'Continue on Himalayas' if himalayas_link(job) else 'Open official application',
                    'verified': True, 'instructions': 'Review your tailored documents and finish the application yourself.'}
    if job.source=='nyc' and saved.get('official_record')=='NYC Open Data':
        url=public_link(job.apply_url or job.job_url)
        if url:
            return {'url':url,'label':'Open official NYC posting','verified':True,
                    'instructions':saved.get('application_instructions',''),
                    'expires_at':job.expires_at.isoformat() if job.expires_at else ''}
    if (job.source=='himalayas' and saved.get('discovery_source')=='Himalayas'
        or saved.get('manual_application')=='publisher supplied'):
        url=himalayas_link(job) if job.source=='himalayas' else public_link(job.apply_url)
        if url:
            host=urlsplit(url).hostname
            if job.source=='himalayas' and host in {'himalayas.app','www.himalayas.app'}:
                return None  # Preserve the publisher listing without treating it as an employer destination.
            platform=('Workday' if host.endswith('.myworkdayjobs.com') else
                      'Ashby' if host=='jobs.ashbyhq.com' else 'publisher')
            return {'url':url,'label':f'Open {platform} application link',
                    'verified':saved.get('verified_manual_platform')==platform,
                    'expires_at':job.expires_at.isoformat() if job.expires_at else ''}
    return None


def official_review_destination(job):
    """Use a verified employer URL, including a reviewed publisher-sourced job."""
    from .discovery_pipeline import OFFICIAL_SOURCES
    from .posting_review import employer_link
    if job.expires_at and job.expires_at <= datetime.now(timezone.utc):
        return None
    url = employer_link(job.provenance.get('verified_reviewed_application')) or employer_link(job.provenance.get('verified_reviewed_manual'))
    if not url and job.source in OFFICIAL_SOURCES:
        url = employer_link(job.apply_url or job.job_url)
    if not url and job.source == 'nyc':
        route = manual_destination(job)
        url = route['url'] if route and route['verified'] else ''
    if url:
        from .employer import safe_url
        try:
            safe_url(url)
        except ValueError:
            return None
        return {'url': url, 'label': 'Open Official Application', 'verified': True}
    return None


def preparation_destination(job):
    """A job alert is a document target and manual review link only."""
    from .job_intake import listing_identity

    destination = official_review_destination(job) or manual_destination(job)
    if destination and destination.get('verified'):
        return destination
    if job.source != 'job_alert' or job.board != 'linkedin':
        return None
    identity = listing_identity(job.job_url)
    if identity and identity[0] == 'linkedin' and public_link(identity[1]):
        return {'url': identity[1], 'label': 'Open Original LinkedIn Listing', 'verified': False,
                'instructions': 'Verify the posting and application destination before sending applicant information.'}
    return None


def document_fallback(job, check):
    """A bound official posting can support documents even if the form cannot."""
    if (not check or check.get('usable') or check.get('official_url') != job.job_url
        or check.get('application_url') != job.apply_url):
        return None
    code = check.get('reason_code')
    if (check.get('category') == 'Unsupported Application' and code not in {
            'JOB_ID_MISMATCH', 'EMPLOYER_BOARD_MISMATCH', 'IDENTITY_MISMATCH', 'REDIRECT_UNSUPPORTED',
            'APPLICATION_ENTRY_UNVERIFIED'}
        or code in {'PREPARATION_SECURITY_ENDPOINT_BLOCKED', 'ACCESS_RESTRICTED', 'VERIFICATION_REQUIRED'}):
        return official_review_destination(job)
    return None


def manual_posting_identity(job):
    """Identify exact, directly supplied ATS posting URLs for deduplication."""
    if not (job.source=='himalayas' or job.provenance.get('manual_application')=='publisher supplied'):
        return ''
    url=public_link(job.apply_url)
    if not url:
        return ''
    parsed=urlsplit(canonical_url(url))
    if parsed.hostname.endswith('.myworkdayjobs.com') and re.search(r'/job/[^/].*_[A-Za-z0-9-]+(?:/apply)?$',parsed.path):
        return parsed._replace(path=parsed.path.removesuffix('/apply'),query='').geturl()
    if parsed.hostname=='jobs.ashbyhq.com' and re.fullmatch(r'/[\w-]+/[a-fA-F0-9-]{36}(?:/application)?',parsed.path):
        return parsed._replace(path=parsed.path.removesuffix('/application'),query='').geturl()
    return ''
