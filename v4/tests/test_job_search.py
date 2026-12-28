"""Saved public response shapes and exact, read-only ATS verification fixtures."""
from io import BytesIO
import json
import os
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from ai_job_engine.discovery import GreenhouseSource, LeverSource, PublicJobSources, RemotiveSource
from ai_job_engine.evidence import load_facts
from ai_job_engine.job_search import AdzunaSource, JobicySource, manual_source, search_plan
from ai_job_engine.models import SourceSpec
from ai_job_engine.qualification import evaluate, preparation_hold_reason

from test_discovery import DESCRIPTION, greenhouse_posting, lever_posting, preferences
import test_engine as fixtures


def response(data):
    return BytesIO(json.dumps(data).encode())


def jobicy_record(**changes):
    return {'id':9,'url':'https://jobicy.com/jobs/9-data-engineer','jobTitle':'Data Engineer',
            'companyName':'Example Company','jobGeo':'USA','jobType':['Full-Time'],
            'jobDescription':DESCRIPTION,'pubDate':'2026-11-18T15:01:00+00:00',
            'salaryCurrency':'USD','salaryPeriod':'yearly','salaryMin':110000,'salaryMax':135000,**changes}


class JobSearchTests(unittest.TestCase):
    setUp=fixtures.EngineTests.setUp

    def test_plan_starts_with_remote_search_and_limits_secondary_boards(self):
        approved=[SourceSpec(source='greenhouse',board=f'employer-{n}',company=f'Employer {n}') for n in range(44)]
        prefs=preferences(sources=approved,location_priorities=[
            ['NYC','Boston','Chicago'],['Denver','Seattle','Atlanta'],['Austin']])
        plan=search_plan(prefs,adzuna=False)
        self.assertEqual([spec.source for spec in plan.sources[:7]],['nyc','himalayas','himalayas','himalayas','himalayas','jobicy','remotive'])
        self.assertEqual(len([spec for spec in plan.sources if spec.source=='greenhouse']),8)
        self.assertEqual(len([spec for spec in plan.sources if spec.source=='smartrecruiters']),5)
        self.assertEqual({spec.max_pages for spec in plan.sources if spec.source=='himalayas'},{2})
        self.assertEqual(plan.sources[1].seniority,'Entry-level,Mid-level')
        self.assertEqual(len(prefs.sources),44)
        local=search_plan(prefs,adzuna=True)
        self.assertEqual({x.location for x in local.sources if x.source=='adzuna'},
            {'New York, NY','Boston, MA','Chicago, IL','Denver, CO','Seattle, WA','Atlanta, GA','','Austin, TX'})
        self.engine.set_search_preferences(self.profile.id,prefs)
        with patch('ai_job_engine.job_search.adzuna_credentials',return_value=('','')):
            batch=self.engine.start_discovery(self.profile.id)
        saved=json.loads(self.engine.db.discovery_batch(batch,self.profile.id)['preferences_json'])
        self.assertEqual(saved['sources'][0]['source'],'nyc')

    def test_continuation_uses_frozen_queries_after_plan_changes(self):
        from datetime import datetime, timezone
        prefs=preferences(location_priorities=[['NYC']])
        self.engine.set_search_preferences(self.profile.id,prefs)
        day_one=search_plan(prefs,now=datetime(2026,11,19,tzinfo=timezone.utc),adzuna=False)
        day_two=search_plan(prefs,now=datetime(2026,11,20,tzinfo=timezone.utc),adzuna=False)
        self.assertNotEqual(day_one.sources[4].query,day_two.sources[4].query)
        with patch('ai_job_engine.job_search.search_plan',return_value=day_one):
            first=self.engine.start_discovery(self.profile.id)
        self.engine.db.claim_discovery(first,self.profile.id,'fixture')
        self.engine.db.finish_discovery(first,'fixture','FAILED','Fixture failed')
        with patch('ai_job_engine.job_search.search_plan',return_value=day_two):
            next_batch=self.engine.start_discovery(self.profile.id,source_plan_from=first)
        stored=self.engine.db.discovery_batch(next_batch,self.profile.id)
        self.assertEqual(json.loads(stored['preferences_json'])['sources'][4]['query'],day_one.sources[4].query)

    def test_jobicy_and_remotive_are_bounded_attributed_and_cached(self):
        calls=[]
        def transport(request,timeout):
            calls.append(request.full_url)
            if urlsplit(request.full_url).hostname=='jobicy.com':
                return response({'jobs':[jobicy_record(salaryPeriod=None)],'success':True})
            return response({'jobs':[{'id':3,'url':'https://remotive.com/remote-jobs/3','company_name':'Other Employer',
                'title':'Automation Engineer','description':DESCRIPTION,'candidate_required_location':'Worldwide','job_type':'full_time'}]})
        with tempfile.TemporaryDirectory() as folder:
            configured=lambda:PublicJobSources({
                'jobicy':JobicySource(transport=transport,is_live=False,cache_dir=folder,cache_seconds=3600,minimum_refresh_interval=3600),
                'remotive':RemotiveSource(transport=transport,is_live=False,cache_dir=folder,cache_seconds=21600,minimum_refresh_interval=21600)})
            spec=SourceSpec(source='jobicy',board='search-us',company='Jobicy',query='data engineer',category='data-science')
            data=configured().fetch_slice(spec,0,5,None)
            self.assertEqual(data.jobs[0].description_quality,'full')
            self.assertEqual(data.jobs[0].provenance['discovery_source'],'Jobicy')
            self.assertEqual(data.jobs[0].employment_type,'FullTime')
            self.assertEqual(data.jobs[0].salary,'')
            self.assertEqual(configured().fetch_slice(spec,0,5,None).cache_hits,1)
            changing=spec.model_copy(update={'query':'analytics engineer'})
            self.assertFalse(configured().fetch_slice(changing,0,5,None).jobs)
            remotive=configured().fetch_slice(SourceSpec(source='remotive',board='search-us',company='Remotive',query='automation',category='software-dev'),0,3,None)
            self.assertEqual(remotive.jobs[0].provenance['discovery_url'],'https://remotive.com/remote-jobs/3')
        self.assertEqual(len(calls),2)
        self.assertEqual(parse_qs(urlsplit(calls[0]).query),{'count':['5'],'geo':['usa'],'tag':['data engineer'],'industry':['data-science']})
        self.assertEqual(parse_qs(urlsplit(calls[1]).query),{'limit':['3'],'search':['automation'],'category':['software-dev']})

    def test_adzuna_is_optional_and_snippets_cannot_enter_preparation(self):
        calls=[]
        def transport(request,timeout):
            calls.append(request.full_url)
            return response({'results':[{'id':7,'company':{'display_name':'Example Company'},'title':'Data Engineer',
                'location':{'display_name':'New York, NY'},'contract_time':'full_time','description':DESCRIPTION,
                'redirect_url':'https://www.adzuna.com/land/ad/7'}]})
        spec=SourceSpec(source='adzuna',board='search-ny',company='Adzuna',query='data engineer',location='New York, NY')
        adapter=AdzunaSource(transport=transport,is_live=False)
        with patch.dict(os.environ,{'ADZUNA_APP_ID':'','ADZUNA_APP_KEY':''}):
            self.assertFalse(adapter.fetch_slice(spec,0,4,None).jobs)
        self.assertEqual(calls,[])
        with patch.dict(os.environ,{'ADZUNA_APP_ID':'fixture-id','ADZUNA_APP_KEY':'fixture-secret'}):
            data=adapter.fetch_slice(spec,0,4,None)
        self.assertNotIn('fixture-secret',data.model_dump_json())
        params=parse_qs(urlsplit(calls[0]).query)
        self.assertEqual((params['where'],params['what'],params['full_time']),(['New York, NY'],['data engineer'],['1']))
        _,facts=load_facts(self.engine.workspace,self.engine.db,self.profile.id)
        job=data.jobs[0]
        q=evaluate(job,self.profile,facts,preferences())
        self.assertEqual(q.outcome,'Needs Review')
        self.assertEqual(preparation_hold_reason(job,q,preferences()),'Complete job description needed')

    def test_search_resolves_exact_official_posting_and_preserves_cross_source_identity(self):
        calls=[]
        posting=greenhouse_posting(1,title='Data Engineer')
        def transport(request,timeout):
            url=urlsplit(request.full_url)
            calls.append((url.hostname,url.path))
            if url.hostname=='jobicy.com':
                return response({'jobs':[{**jobicy_record(),'apply_url':posting['absolute_url']}]})
            if url.path.endswith('/jobs'):return response({'jobs':[posting]})
            if url.path.endswith('/jobs/1'):return response(posting)
            raise AssertionError('Unexpected endpoint')
        origin=SourceSpec(source='jobicy',board='search-us',company='Jobicy',query='data engineer')
        board=SourceSpec(source='greenhouse',board='example',company='Example Company')
        source=PublicJobSources({'jobicy':JobicySource(transport=transport,is_live=False),
                                 'greenhouse':GreenhouseSource(transport=transport,is_live=False)})
        owner=self.profile.id
        self.engine.set_search_preferences(owner,preferences(sources=[board,origin]))
        first=self.engine.start_discovery(owner,source=source)
        result=self.engine.run_discovery(first,owner,source=source)
        self.assertEqual(calls[0][0],'jobicy.com')
        self.assertEqual(result['discovered'],1)
        self.assertEqual(result['qualified'],1)
        row=self.engine.db.discovery_rows(first,owner)[0]
        saved=json.loads(row['payload_json'])
        self.assertEqual(saved['source'],'greenhouse')
        self.assertEqual(saved['provenance']['discovery_url'],jobicy_record()['url'])
        self.assertEqual(saved['apply_url'],posting['absolute_url'])
        manual=self.engine.start_discovery(owner,source=source,posting_url=posting['absolute_url'])
        second=self.engine.run_discovery(manual,owner,source=source)
        with self.engine.db.connect() as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM jobs').fetchone()[0],1)
        self.assertLessEqual(second['discovered'],1)

    def test_unrelated_employer_board_and_untrusted_manual_urls_do_not_resolve(self):
        def transport(request,timeout):
            self.assertTrue(request.full_url.endswith('/boards/examplecompany'))
            return response({'name':'Different Company'})
        spec=SourceSpec(source='jobicy',board='search-us',company='Jobicy',query='data engineer')
        source=PublicJobSources({'jobicy':JobicySource(transport=lambda *_a,**_kw:response({'jobs':[jobicy_record()]}),is_live=False),
            'greenhouse':GreenhouseSource(transport=transport,is_live=False)})
        lead=source.fetch_slice(spec,0,5,None).jobs[0]
        retained=source.resolve_market_job(lead,[])
        self.assertEqual(retained.job_url,lead.job_url)
        self.assertEqual(retained.provenance['official_verification'],'employer board did not match')
        _,facts=load_facts(self.engine.workspace,self.engine.db,self.profile.id)
        q=evaluate(lead,self.profile,facts,preferences())
        self.assertEqual(preparation_hold_reason(lead,q,preferences()),'Official employer application destination unverified')
        for url in ('http://127.0.0.1/jobs/1','https://www.indeed.com/viewjob?jk=1','https://jobs.lever.co@other.test/example/1'):
            with self.assertRaises(ValueError):
                manual_source(url,[])

    def test_manual_lever_route_is_verified_read_only(self):
        posting=lever_posting(1)
        calls=[]
        def transport(request,timeout):
            calls.append(request.full_url)
            return response(posting)
        adapter=LeverSource(transport=transport,is_live=False)
        source=PublicJobSources({'lever':adapter})
        spec=manual_source(posting['applyUrl'],[])
        result=source.fetch_slice(spec,0,5,None)
        self.assertEqual(result.jobs[0].source,'lever')
        self.assertEqual(result.jobs[0].job_url,posting['hostedUrl'])
        self.assertEqual(len(calls),1)
