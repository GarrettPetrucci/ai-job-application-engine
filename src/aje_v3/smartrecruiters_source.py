"""Public, employer-scoped SmartRecruiters posting search."""
from urllib.parse import urlencode, urlsplit
import re

from .discovery import DiscoveryError, PublicSource, employment, explicit_metadata, plain_description, source_date
from .manual_opportunity import public_link
from .models import DiscoveredJob


class SmartRecruitersSource(PublicSource):
    def endpoint(self, spec):
        return f'https://api.smartrecruiters.com/v1/companies/{spec.board}/postings'

    def exact_posting(self, spec):
        detail = self.get_json(self.endpoint(spec)+'/'+spec.posting_id, 'SmartRecruiters posting details',
                               max_bytes=524_288, bounded=True)
        if not isinstance(detail, dict):
            raise DiscoveryError('Invalid SmartRecruiters details.',kind='invalid posting metadata')
        if detail.get('active') is False:
            raise DiscoveryError('SmartRecruiters posting is closed.',kind='posting unavailable')
        company = detail.get('company') or {}
        if (str(detail.get('id')) != spec.posting_id
                or str(company.get('identifier','')).casefold()!=spec.board.casefold()
                or not company.get('name')):
            raise DiscoveryError('SmartRecruiters posting or employer changed.',kind='posting identity mismatch')
        sections = (detail.get('jobAd') or {}).get('sections') or {}
        body = plain_description({'descriptionHtml':'\n'.join(
            (sections.get(section) or {}).get('text','') for section in
            ('companyDescription','jobDescription','qualifications','additionalInformation'))})
        apply = public_link(detail.get('applyUrl'))
        if not apply:
            raise DiscoveryError('No SmartRecruiters application URL supplied.',kind='application route unavailable')
        target = urlsplit(apply)
        board_pattern = re.escape(spec.board)
        path = rf'/(?:oneclick-ui/company/{board_pattern}/publication/{re.escape(str(detail.get("uuid")))}|{board_pattern}/{spec.posting_id}(?:-[^/]+)?)(?:/.*)?'
        if target.hostname not in {'jobs.smartrecruiters.com','www.smartrecruiters.com','careers.smartrecruiters.com'} or not re.fullmatch(path,target.path,re.I):
            raise DiscoveryError('The SmartRecruiters application URL did not match the posting.',kind='application identity mismatch')
        where = detail.get('location') or {}
        location = ', '.join(part for key in ('city','region','country') if (part:=where.get(key)))
        kind, workplace, metadata = explicit_metadata(body,location,[
            ('employment_type',(detail.get('typeOfEmployment') or {}).get('label')),
            ('remote',where.get('remote'))])
        return DiscoveredJob(source=spec.source,source_id=spec.board.casefold()+':'+spec.posting_id,board=spec.board,
            company=company['name'],title=detail['name'],description=body,location=location,employment_type=kind,
            workplace=workplace,job_url=apply,apply_url=apply,employer_url=apply,
            employer_requisition_id=str(detail.get('jobId') or ''),fetched_at=self.observed_at or self.clock(),
            published_at=source_date(detail.get('releasedDate')),publication_basis='SmartRecruiters release date',
            source_attribution='SmartRecruiters',metadata_notes=metadata,
            provenance={'official_metadata':'SmartRecruiters Posting API'})

    def fetch_slice(self, spec, offset, limit, prioritize):
        from .discovery import FetchResult
        endpoint = self.endpoint(spec)+'?'+urlencode({'q':spec.query or 'data engineer',
                            'country':'US','offset':offset,'limit':limit})
        payload = self.get_json(endpoint, 'SmartRecruiters public posting search',max_bytes=524_288,bounded=True)
        rows = payload.get('content') if isinstance(payload,dict) else None
        if not isinstance(rows,list) or len(rows)>limit:
            raise DiscoveryError('Invalid SmartRecruiters posting list.',kind='invalid job list')
        jobs, errors = [], {}
        for row in rows:
            identifier = str(row.get('id','')) if isinstance(row,dict) else ''
            if not re.fullmatch(r'\d{5,25}',identifier):
                continue
            try:
                jobs.append(self.exact_posting(spec.model_copy(update={'posting_id':identifier})))
            except DiscoveryError as error:
                errors[error.kind] = errors.get(error.kind,0)+1
            except (TypeError, KeyError, ValueError):
                errors['invalid posting metadata'] = errors.get('invalid posting metadata',0)+1
        return FetchResult(jobs=jobs,raw_count=len(rows),endpoint=endpoint,
            cache_hits=self.cache_hits,network_requests=self.network_requests,
            status='posting details unavailable' if errors and not jobs else '',
            intake=errors)
