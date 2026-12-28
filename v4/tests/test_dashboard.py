"""Local HTTP, workflow ownership, and real Chrome with synthetic employers."""
from datetime import datetime, timezone
from io import BytesIO
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from ai_job_engine.dashboard_server import DashboardServer
from ai_job_engine.dashboard_workflow import DashboardWorkflow
from ai_job_engine.discovery import FetchResult, normalize_market
from ai_job_engine.employer import PlaywrightEmployerBrowser
from ai_job_engine.evidence import import_bank, load_facts
from ai_job_engine.models import ApplicantAnswer, AUTOMATIC_DOCUMENT_PREPARATION_NOTE, Qualification, RequirementAssessment, SourceSpec
from ai_job_engine.providers import DemoWriter
from ai_job_engine.workflow_owner import workflow_owner
from test_discovery import FakeSource, job, preferences
from test_discovery_coverage import remote_posting
from test_employer_confirmation import setup_uncertain
from test_resume_template import reference_fixture
import test_engine as fixtures


class DashboardTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp

    def dashboard(self, **options):
        presence = options.pop('presence',None)
        # These tests cover the former preparation workflow; test_legacy_preparation_off covers the default.
        options.setdefault('legacy_preparation', True)
        self.workflow = DashboardWorkflow(self.engine, self.profile.id, **options)
        self.addCleanup(self.workflow.shutdown)
        self.server = DashboardServer(self.workflow, 0,presence=presence)
        self.addCleanup(self.server.server_close)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.shutdown)

    def call(self, path, data=None, *, token=True, origin=None, host=None, method=None):
        headers = {}
        if token:
            headers['Authorization'] = 'Bearer ' + self.server.token
        if host:
            headers['Host'] = host
        if data is not None:
            headers.update({'Content-Type':'application/json', 'Origin':origin or self.server.origin})
        connection = HTTPConnection('127.0.0.1', self.server.server_port, timeout=15)
        try:
            connection.request(method or ('GET' if data is None else 'POST'), path,
                               body=json.dumps(data) if data is not None else None, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            return response.status, json.loads(raw) if response.getheader('Content-Type') == 'application/json' else raw
        finally:
            connection.close()

    def wait_until(self, condition, seconds=25):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            result = condition()
            if result:
                return result
            time.sleep(.06)
        self.fail('Timed out waiting for the dashboard. ' + (self.workflow.notice if hasattr(self,'workflow') else ''))

    def test_loopback_security_and_existing_counts_and_documents(self):
        owner=self.profile.id
        for n in range(4):
            app=self.engine.prepare(owner,fixtures.JOB.model_copy(update={'company':f'Confirmed example {n}'}),writer=DemoWriter())
            self.engine.db.record_manual_submission(app['id'],owner,submitted_at='2026-01-01T12:00:00Z',
                confirmed_by='Synthetic applicant',evidence='fixture employer acknowledgment',destination='Synthetic employer',confirmed=True)
        uncertain, attempt, target, _ = setup_uncertain(self.engine,owner)
        self.dashboard()
        self.assertEqual(self.server.server_address[0],'127.0.0.1')
        self.assertEqual(self.call('/',token=False)[0],200)
        self.assertEqual(self.call('/api/state',token=False)[0],401)
        self.assertEqual(self.call('/api/state',host='other.example')[0],403)
        self.assertEqual(self.call('/api/start',{},origin='https://other.example')[0],403)
        self.assertEqual(self.call('/api/start')[0],404)
        self.assertIsNone(self.engine.db.latest_discovery_batch(owner))
        response,state=self.call('/api/state')
        self.assertEqual((response,state['counts']['Applied'],state['status']),(200,4,'Idle'))
        self.assertNotIn('profile_json',json.dumps(state))
        self.assertNotIn(self.profile.email,json.dumps(state))
        url=f"/api/application/{uncertain['id']}/resume"
        self.assertEqual(self.call(url+'/preview',token=False)[0],401)
        code,preview=self.call(url+'/preview');self.assertEqual(code,200);self.assertTrue(preview['paragraphs'])
        self.assertTrue(self.call(url+'/download')[1].startswith(b'PK'))
        self.assertEqual(self.call('/api/application/not-owned/resume/download')[0],404)
        with patch('os.startfile',create=True) as opened:
            self.assertEqual(self.call('/api/documents-folder',{'application':uncertain['id']})[0],200)
            path = opened.call_args.args[0]
            self.assertTrue(path.is_relative_to(self.engine.workspace.application_folders))
            self.assertIn('Submission Uncertain',(path/'Application_Details.txt').read_text(encoding='utf-8'))
        protected_before = self.engine.db.submission_attempt(uncertain['id'],owner)
        for verb in ('not-pursuing','reconsider'):
            self.assertEqual(self.call('/api/'+verb,{'application':uncertain['id']})[0],409)
            applied = next(row for row in state['rows'] if row['display_status']=='Applied')
            self.assertEqual(self.call('/api/'+verb,{'application':applied['application_id']})[0],409)
        self.assertEqual(self.engine.db.submission_attempt(uncertain['id'],owner),protected_before)
        self.assertEqual(self.call('/api/confirmation',{'application':uncertain['id'],'url':target,'witnessed':False})[0],409)
        self.assertEqual(self.engine.db.submission_attempt(uncertain['id'],owner)['state'],'UNKNOWN')
        from base64 import b64encode
        from test_employer_confirmation import PNG
        self.assertEqual(self.call('/api/confirmation',{'application':uncertain['id'],'url':target,'witnessed':True,
            'screenshot':b64encode(PNG).decode()})[0],200)
        confirmed=self.engine.db.submission_attempt(uncertain['id'],owner)
        self.assertEqual((confirmed['id'],confirmed['state']),(attempt['id'],'CONFIRMED'))
        self.assertEqual(self.call('/api/state')[1]['counts']['Applied'],5)
        self.assertEqual(self.call('/api/continue',{'application':uncertain['id']})[0],409)
        self.assertEqual(self.call('/api/stop-server',{})[0],200)
        self.thread.join(5);self.assertFalse(self.thread.is_alive())

    def test_pause_resume_and_stop_use_saved_batch_without_duplicate_start(self):
        entered, release = Event(), Event()
        class DelayedSource(FakeSource):
            def fetch(self, spec):
                entered.set()
                release.wait(8)
                return super().fetch(spec)
        self.engine.set_search_preferences(self.profile.id,preferences())
        self.dashboard(source=DelayedSource([]))
        self.addCleanup(release.set)
        self.assertEqual(self.call('/api/start',{})[0],200)
        self.assertTrue(entered.wait(5))
        self.assertEqual(self.call('/api/start',{})[0],409)
        self.assertEqual(self.call('/api/pause',{})[0],200)
        self.assertEqual(self.call('/api/state')[1]['status'],'Paused')
        self.assertEqual(self.call('/api/resume',{})[0],200)
        self.assertEqual(self.call('/api/stop',{})[0],200)
        release.set()
        self.wait_until(lambda:self.engine.db.latest_discovery_batch(self.profile.id)['status']=='STOPPED')

    def test_application_response_paginates_and_filters_before_slicing(self):
        self.dashboard()
        rows=[dict(application_id=f'job:{i}', company='Employer', title=f'Role {i}',
                   display_status='Applied' if i % 2==0 else 'Documents Ready',
                   review_level=None if i % 2==0 else 'Documents Ready') for i in range(115)]
        state={'rows':rows,'browser':{'application':'job:114'}}
        with patch.object(self.workflow,'state',side_effect=lambda:{**state,'browser':dict(state['browser'])}):
            _,first=self.call('/api/state')
            self.assertEqual(first['page'],{'offset':0,'size':50,'total':115})
            self.assertEqual(len(first['rows']),50)
            self.assertTrue(first['browser']['confirmed'])
            _,rest=self.call('/api/state?filter=Ready%20for%20My%20Review&offset=50')
            self.assertEqual(rest['page']['total'],57)
            self.assertEqual(len(rest['rows']),7)
            self.assertTrue(all(row['display_status']=='Documents Ready' for row in rest['rows']))
            _,match=self.call('/api/state?query=role%20114')
            self.assertEqual([row['application_id'] for row in match['rows']],['job:114'])

    def review_package(self, name, *, source='ashby'):
        from ai_job_engine.models import JobInput
        from ai_job_engine.qualification import evaluate
        owner = self.profile.id
        self.engine.set_search_preferences(owner,preferences())
        board = name.lower().replace(' ','-')
        source_id = str(uuid4())
        if source=='greenhouse':
            source_id = str(int(uuid4()) % 10**9)
            base = f'https://job-boards.greenhouse.io/{board}/jobs/{source_id}'
        else:
            base = 'https://jobs.ashbyhq.com/'+board+'/'+source_id
        listing = job().model_copy(update={'company':name,'source':source,'source_id':source_id,'board':board,
                                           'job_url':base,'apply_url':base if source=='greenhouse' else base+'/application'})
        _, facts = load_facts(self.engine.workspace, self.engine.db, owner)
        qualification = evaluate(listing, self.engine.db.profile(owner), facts, self.engine.db.profile(owner).search_preferences)
        batch, (job_id,) = self.save_results_batch([(listing, qualification)])
        observation = self.engine.db.discovery_rows(batch, owner)[0]['observation_id']
        app = self.engine.prepare(owner, JobInput(company=name, title=listing.title, description=listing.description,
            url=listing.apply_url), discovered_job_id=job_id, observation_id=observation, writer=DemoWriter(),
            preparation_context={'mode':'automatic_preparation','discovery_batch_id':batch,'qualification':qualification.model_dump()})
        if app['status'] != 'READY':
            self.engine.approve(app['id'], owner, 'Fixture')
        return app, listing

    def test_unified_review_lifecycle_and_package_checks(self):
        from types import SimpleNamespace
        from urllib.parse import urlencode
        from ai_job_engine.preparation_review import record

        owner = self.profile.id
        db = self.engine.db
        live, listing = self.review_package('Owned')
        saved, other = self.review_package('Unsupported')
        bad, _ = self.review_package('Invalid')
        held, _ = self.review_package('Deferred')
        rejected, _ = self.review_package('Rejected')
        protected, uncertain_listing = self.review_package('Uncertain')
        applied, _ = self.review_package('AlreadyApplied')
        corrupt = self.engine.document_paths(bad['id'], owner, readable=False)['cover_letter']
        corrupt.write_bytes(b'fixture tampering')
        db.save_queue_note(owner, 'job:'+held['job_id'], job_id=held['job_id'], details={'stage':'deferred'})
        db.save_queue_note(owner, 'job:'+rejected['job_id'], job_id=rejected['job_id'], details={'disposition':'Reject opportunity'})
        session, _ = db.start_employer_session(owner, protected['id'], protected['latest_run_id'], uncertain_listing.apply_url, {})
        db.claim_submission_attempt(protected['id'], owner, session['id'], protected['latest_run_id'], uncertain_listing.apply_url, 'fingerprint','Fixture')
        db.mark_submission_unknown(protected['id'], owner)
        db.update_employer_session(session['id'], owner, 'CLOSED', 'Fixture uncertain closed', {})
        db.record_manual_submission(applied['id'],owner,submitted_at='2026-01-01T12:00:00Z',confirmed_by='Fixture',
            evidence='Synthetic employer receipt',destination='Fixture',confirmed=True)
        self.dashboard()

        def group(level):
            _, result = self.call('/api/state?'+urlencode({'filter':level}))
            counts = result['counts']
            self.assertEqual(counts['Ready for My Review'],sum(counts[key] for key in ('Fully Filled','Partially Filled','Documents Ready')))
            return [row['application_id'] for row in result['rows']]

        self.assertCountEqual(group('Ready for My Review'),[live['id'],saved['id']])
        self.assertEqual(self.call('/api/state')[1]['counts']['Applied'],1)
        details = self.call('/api/application/'+saved['id'])[1]
        self.assertEqual(details['review_destination']['url'],other.apply_url)
        self.assertEqual(details['review_documents'],['resume','cover_letter'])
        for kind in details['review_documents']:
            self.assertTrue(self.call(f"/api/application/{saved['id']}/{kind}/preview")[1]['paragraphs'])
        with patch('os.startfile',create=True) as opened:
            self.assertEqual(self.call('/api/documents-folder',{'application':saved['id']})[0],200)
            self.assertEqual(opened.call_args.args[0].parent.name, saved['company'])
        self.assertEqual(self.call('/api/continue',{'application':saved['id']})[0],409)
        db_session, _ = db.start_employer_session(owner, live['id'],live['latest_run_id'],listing.apply_url,{'owner_pid':os.getpid()})
        current = SimpleNamespace(live_session_available=True, manual_control=False, preparation_release_verified=False)
        self.engine._employer = SimpleNamespace(session_id=db_session['id'],browser=current)
        details = {'owner_pid':os.getpid(), 'fields':[{'key':'name'}], 'attachments':[{'kind':'resume'}], 'questions':[]}
        record(details,db_session['id'],complete=True)
        db.update_employer_session(db_session['id'],owner,'READY_FOR_REVIEW','Fixture fully prepared',details)
        self.assertEqual(group('Fully Filled'),[live['id']])
        self.assertEqual(group('Documents Ready'),[saved['id']])
        details['questions'] = [{'key':'credential','label':'Professional license','reason':'Applicant answer required','required':True}]
        record(details,db_session['id'],complete=False)
        db.update_employer_session(db_session['id'],owner,'READY_FOR_REVIEW','Fixture partially prepared',details)
        self.assertEqual(group('Fully Filled'),[])
        self.assertEqual(group('Partially Filled'),[live['id']])
        self.assertIn('Professional license',str(self.call('/api/application/'+live['id'])[1]['issues']))
        current.live_session_available = False
        db.update_employer_session(db_session['id'],owner,'CLOSED','Fixture browser closed',details)
        self.assertEqual(group('Partially Filled'),[])
        self.assertCountEqual(group('Documents Ready'),[live['id'],saved['id']])
        closed = self.call('/api/application/'+live['id'])[1]
        self.assertIn('session is closed',closed['next'])
        self.assertEqual(closed['preparation_summary'],{})
        self.assertFalse(closed['session_available'])
        corrupt.unlink()
        self.assertCountEqual(group('Documents Ready'),[live['id'],saved['id']])
        self.assertEqual(db.submission_attempt(protected['id'],owner)['state'],'UNKNOWN')

    def test_operational_workspace_preserves_history_and_restores_only_valid_packages(self):
        from ai_job_engine.application_queue import duplicate_reason
        from ai_job_engine.database import now
        from ai_job_engine.email_confirmation import confirmation_candidates
        from ai_job_engine.job_search import search_plan
        from ai_job_engine.preparation_workers import pending_document_rows

        owner, db = self.profile.id, self.engine.db
        saved, saved_listing = self.review_package('Historical package')
        applied, applied_listing = self.review_package('Historical receipt')
        db.record_manual_submission(applied['id'], owner, submitted_at=now(), confirmed_by='Fixture',
                                    evidence='Synthetic employer receipt', destination='Fixture', confirmed=True)
        old_batch = db.latest_discovery_batch(owner)['id']
        ws = self.engine.workspace
        ws.save_settings(ws.settings().model_copy(update={'operational_since': now()}))
        self.dashboard()

        state = self.call('/api/state?scope=home')[1]
        for category in ('In Progress', 'Ready for My Review', 'Applied', 'Needs Attention'):
            self.assertEqual(state['counts'][category], 0)
        self.assertEqual(state['home_results'], [])
        self.assertFalse(state['saved_work'])
        self.assertEqual(self.call('/api/applications')[1]['page']['total'], 0)
        self.assertIsNone(self.call('/api/search-results?batch='+old_batch)[1]['batch'])
        self.assertEqual(self.call('/api/search-results?scope=history')[1]['batch']['id'], old_batch)
        self.assertTrue(self.call('/api/history/activity')[1]['events'])
        history = self.call('/api/applications?scope=history')[1]['rows']
        self.assertEqual({row['application_id'] for row in history}, {saved['id'], applied['id']})
        self.assertIn(saved['id'], {app['id'] for app, _ in confirmation_candidates(self.engine,owner)})
        self.assertTrue(duplicate_reason(self.engine,owner,applied['job_id']))
        self.assertEqual(self.call('/api/restore', {'application': applied['id']})[0], 409)
        self.assertEqual(self.call('/api/restore', {'application': saved['id']})[0], 200)
        self.assertEqual(self.call('/api/state?scope=home')[1]['counts']['Ready for My Review'], 1)
        self.assertEqual(self.call('/api/applications?scope=history')[1]['page']['total'], 2)
        self.assertEqual(db.application(saved['id'],owner)['latest_run_id'], saved['latest_run_id'])

        original = db.discovery_rows(old_batch, owner)[0]
        qualification = Qualification.model_validate_json(original['qualification_json'])
        new_batch, (rediscovered,) = self.save_results_batch([(applied_listing, qualification)])
        self.assertEqual(rediscovered, applied['job_id'])
        self.assertTrue(duplicate_reason(self.engine, owner, rediscovered))
        results = self.call(f'/api/search-results?view=all&batch={new_batch}')[1]['rows']
        self.assertTrue(results[0]['excluded'])
        self.assertEqual(self.call('/api/applications?filter=Applied')[1]['page']['total'], 0)

        changed = saved_listing.model_copy(update={'salary':'$180,000'})
        self.save_results_batch([(changed, qualification)])
        _, detail = self.call('/api/application/'+saved['id'])
        self.assertEqual(detail['display_status'], 'Posting changed')
        self.assertIsNone(detail['review_destination'])
        self.assertEqual(db.application(saved['id'],owner)['latest_run_id'], saved['latest_run_id'])

        prefs = db.profile(owner).search_preferences.model_copy(update={
            'location_priorities': [['NYC']], 'discover_job_alerts': True, 'job_alert_providers': ['linkedin'],
            'sources': [SourceSpec(source='greenhouse', board='fixture', company='Fixture')],
        })
        self.assertEqual(pending_document_rows(self.engine,old_batch,owner,prefs), [])
        self.assertEqual({spec.source for spec in search_plan(prefs, operational=True).sources}, {'job_alert','nyc'})
        self.assertEqual([entry['id'] for entry in self.call('/api/settings?scope=preferences')[1]['providers']], ['nyc'])

    def test_merged_applications_views_keep_every_record_and_count_archived_confirmations(self):
        from ai_job_engine.database import now

        owner, db, ws = self.profile.id, self.engine.db, self.engine.workspace
        confirmed = []
        for n in range(2):
            app = self.engine.prepare(owner, fixtures.JOB.model_copy(update={'company': f'Earlier employer {n}'}), writer=DemoWriter())
            db.record_manual_submission(app['id'], owner, submitted_at='2026-01-01T12:00:00Z', confirmed_by='Synthetic applicant',
                evidence='fixture employer acknowledgment', destination='Synthetic employer', confirmed=True)
            confirmed.append(app)
        ws.save_settings(ws.settings().model_copy(update={'operational_since': now()}))
        job_id = confirmed[0]['job_id']
        db.save_queue_note(owner, 'job:' + job_id, job_id=job_id, archived=True, details={'stage': 'deferred'})
        self.dashboard()

        def view(scope, category='All'):
            return self.call('/api/applications?scope=' + scope + '&filter=' + category.replace(' ', '%20').replace('/', '%2F'))[1]

        everything = view('all')
        ids = lambda value: {row['application_id'] for row in value['rows']}
        both = {app['id'] for app in confirmed}
        self.assertLessEqual(ids(view('current')) | ids(view('history')), ids(everything))
        self.assertEqual(ids(view('history')), both)
        self.assertEqual(everything['totals']['all'], everything['page']['total'])
        self.assertEqual(ids(view('all', 'Applied')), both)
        self.assertEqual(ids(view('history', 'Applied')), both)
        self.assertEqual(everything['filter_counts']['Applied'], 2)
        self.assertEqual(self.call('/api/state')[1]['applied_total'], 2)

    def test_reading_the_database_does_not_discard_cached_views(self):
        import sqlite3
        from ai_job_engine.dashboard_cache import workspace_stamp

        owner, db = self.profile.id, self.engine.db
        before = workspace_stamp(self.engine, owner)
        reader = sqlite3.connect(db.path)
        try:
            reader.execute('SELECT COUNT(*) FROM jobs').fetchone()
            self.assertEqual(workspace_stamp(self.engine, owner), before)
        finally:
            reader.close()
        db.save_queue_note(owner, 'job:fixture', details={'reason': 'A saved change.'})
        self.assertNotEqual(workspace_stamp(self.engine, owner), before)

    def test_operational_workspace_scopes_candidates_by_saved_batch(self):
        from urllib.parse import quote, urlencode
        from ai_job_engine.database import now

        owner, db = self.profile.id, self.engine.db
        qualification = Qualification(outcome='Target', score=75, reasons=['Fixture assessment'],
                                      career_status='Eligible', geography_status='Eligible', eligibility_status='Eligible')
        rollover = job(901)
        old_batch, (old, archived) = self.save_results_batch([(rollover, qualification), (job(902), qualification)])
        ws = self.engine.workspace
        ws.save_settings(ws.settings().model_copy(update={'operational_since': now()}))
        # Editing the note after the cutover must not change the originating batch date.
        db.save_queue_note(owner, 'job:'+old, job_id=old, details={'reason': 'Historical lead'})
        db.save_queue_note(owner, 'job:'+archived, job_id=archived, archived=True, details={'stage': 'deferred'})
        self.dashboard()

        def ids(*, scope='active', category='All'):
            query = urlencode({'scope': scope, 'filter': category})
            return {row['application_id'] for row in self.call('/api/applications?'+query)[1]['rows']}

        self.assertEqual(ids(), set())
        self.assertEqual(ids(category='Archived/Deferred'), set())
        self.assertEqual(ids(scope='history'), {'job:'+old, 'job:'+archived})
        self.assertEqual(ids(scope='history', category='Archived/Deferred'), {'job:'+archived})
        detail = self.call('/api/application/'+quote('job:'+old, safe=''))[1]
        self.assertTrue(detail['historical'])
        self.assertFalse(detail['can_restore'])
        self.assertEqual(self.call('/api/application/'+quote('job:'+old+'/resume/preview', safe=''))[0], 404)

        new_batch, (rediscovered, fresh) = self.save_results_batch([(rollover, qualification), (job(903), qualification)])
        self.assertEqual(rediscovered, old)
        self.assertEqual(ids(), {'job:'+rediscovered, 'job:'+fresh})
        self.assertEqual(ids(scope='history'), {'job:'+archived})
        self.assertEqual(ids(category='Archived/Deferred'), set())
        self.assertEqual(len(db.discovery_rows(old_batch, owner)), 2)
        self.assertEqual(len(db.discovery_rows(new_batch, owner)), 2)

    def test_unsupported_forms_save_documents_and_other_jobs_continue(self):
        from ai_job_engine.application_queue import process_batch
        from ai_job_engine.qualification import evaluate

        owner = self.profile.id
        prefs = preferences(preference_notes=[AUTOMATIC_DOCUMENT_PREPARATION_NOTE])
        self.engine.set_search_preferences(owner,prefs)
        sha=reference_fixture(self.engine.workspace.path('reference.docx'))
        self.engine.workspace.save_settings(self.engine.workspace.settings().model_copy(update={'preparation_enabled':True,
            'resume_template':'reference.docx','resume_template_sha256':sha,'resume_template_applicant':owner,'verify_rendered_layout':True}))
        profile = self.engine.db.profile(owner)
        _, facts = load_facts(self.engine.workspace,self.engine.db,owner)
        postings = [job().model_copy(update={'source':'ashby','source_id':str(i),'company':name,'board':name.lower(),
                    'job_url':f'https://jobs.ashbyhq.com/{name.lower()}/role-{i}',
                    'apply_url':f'https://jobs.ashbyhq.com/{name.lower()}/role-{i}/application'})
                    for i,name in enumerate(('Unsupported','Security','Wrong'))]
        batch,_ = self.save_results_batch([(listing,evaluate(listing,profile,facts,prefs)) for listing in postings],prefs=prefs)
        def checker(job):
            category, code = {'Unsupported':('Unsupported Application','CUSTOM_FORM_UNSUPPORTED'),
                'Security':('Browser Issue','PREPARATION_SECURITY_ENDPOINT_BLOCKED'),
                'Wrong':('Unsupported Application','IDENTITY_MISMATCH')}[job['company']]
            return dict(usable=False,category=category,reason_code=code,reason='Fixture check',checked_at=datetime.now(timezone.utc).isoformat())

        with patch('ai_job_engine.workflow.verify_word_layout',return_value={'status':'rendered','pages':1,'text_matches':True,'docx_unchanged':True}):
            outcome = process_batch(self.engine,batch,owner,checker=checker,writer=DemoWriter())
        self.assertEqual(outcome['documents_prepared'],2)
        self.assertEqual(outcome['prepared_application_ids'],[])
        self.assertIsNone(self.engine.employer_status(owner))
        self.dashboard()
        ready=self.call('/api/state?filter=Documents%20Ready')[1]
        self.assertCountEqual([row['company'] for row in ready['rows']],['Unsupported','Security'])
        results=self.call('/api/search-results?view=all')[1]
        for row in results['rows']:
            if row['company'] != 'Wrong':
                self.assertEqual((row['status'],row['readiness']),('Documents Ready','Ready for My Review'))

    def test_chrome_unified_review_card_and_documents_ready_queue(self):
        from types import SimpleNamespace
        from playwright.sync_api import sync_playwright, expect
        from ai_job_engine.preparation_review import record
        app, listing = self.review_package('ExampleEmployer')
        self.dashboard()
        with sync_playwright() as playwright:
            chrome=playwright.chromium.launch(channel='chrome',headless=True)
            page=chrome.new_page(viewport={'width':1440,'height':920})
            page.goto(self.server.launch_url)
            expect(page.locator('#count-ready')).to_have_text('1')
            expect(page.locator('#count-fully')).to_have_text('0')
            expect(page.locator('#count-partially')).to_have_text('0')
            expect(page.locator('#count-documents')).to_have_text('1')
            for width in (1440, 760):
                page.set_viewport_size({'width':width,'height':920})
                self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
                if os.environ.get('AIJE_DASHBOARD_TEST_SCREENSHOTS'):
                    page.screenshot(path=Path(os.environ['AIJE_DASHBOARD_TEST_SCREENSHOTS'])/f'review-home-{width}.png',full_page=True)
            page.set_viewport_size({'width':1440,'height':920})
            page.get_by_role('button',name='Fully Filled',exact=False).click()
            expect(page.get_by_text('No applications match this view.')).to_be_visible()
            page.get_by_role('link',name='Home').click()
            page.get_by_role('button',name='Not Filled',exact=False).click()
            expect(page.get_by_role('heading',name='Ready for Review')).to_be_visible()
            expect(page.get_by_role('link',name='Open Official Application')).to_have_attribute('href',listing.apply_url)
            expect(page.get_by_role('button',name='Continue Prepared Application')).to_have_count(0)
            expect(page.get_by_role('button',name='Open Documents Folder')).to_be_enabled()
            if os.environ.get('AIJE_DASHBOARD_TEST_SCREENSHOTS'):
                page.set_viewport_size({'width':1440,'height':920})
                page.screenshot(path=Path(os.environ['AIJE_DASHBOARD_TEST_SCREENSHOTS'])/'review-queue-1440.png',full_page=True)
            for name in ('View Resume','View Cover Letter'):
                page.get_by_role('button',name=name).click()
                expect(page.get_by_role('button',name='Download original DOCX')).to_be_visible()
                page.get_by_role('button',name='Close').click()
            owner = self.profile.id
            db = self.engine.db
            session, _ = db.start_employer_session(owner,app['id'],app['latest_run_id'],listing.apply_url,{'owner_pid':os.getpid()})
            self.engine._employer = SimpleNamespace(session_id=session['id'],browser=SimpleNamespace(
                live_session_available=True,manual_control=False,preparation_release_verified=False,page=None))
            details = {'owner_pid':os.getpid(),'fields':[{'key':'name'}],'attachments':[{'kind':'resume'}],'questions':[]}
            for level, complete, fully, partially in (('Fully Filled',True,'1','0'),('Partially Filled',False,'0','1')):
                if not complete:
                    details['questions'] = [{'label':'Professional license','required':True}]
                record(details,session['id'],complete=complete)
                db.update_employer_session(session['id'],owner,'READY_FOR_REVIEW','Fixture review',details)
                page.get_by_role('link',name='Home').click()
                expect(page.locator('#count-ready')).to_have_text('1')
                expect(page.locator('#count-fully')).to_have_text(fully)
                expect(page.locator('#count-partially')).to_have_text(partially)
                expect(page.locator('#count-documents')).to_have_text('0')
                expect(page.locator('#browser-attachments')).to_contain_text(level)
                expect(page.get_by_text('You control Chrome',exact=True)).to_have_count(0)
                page.get_by_role('button',name=level,exact=False).click()
                expect(page.get_by_role('button',name='Continue Prepared Application')).to_be_visible()
            chrome.close()
        self.assertIsNone(self.engine.db.submission_attempt(app['id'],self.profile.id))

    def test_chrome_not_pursuing_archives_and_reconsiders_the_same_package(self):
        from playwright.sync_api import sync_playwright, expect
        from ai_job_engine.application_queue import note_for, prepare_queued_form

        owner = self.profile.id
        app, listing = self.review_package('ExampleEmployer')
        folder = self.engine.application_folder(app['id'],owner)
        db = self.engine.db
        original = db.documents(app['latest_run_id'],owner)
        self.dashboard()
        with sync_playwright() as playwright:
            chrome = playwright.chromium.launch(channel='chrome',headless=True)
            page = chrome.new_page()
            page.route('**/*',lambda route: route.continue_() if route.request.url.startswith(self.server.origin+'/') else route.abort())
            page.goto(self.server.launch_url)
            expect(page.locator('#count-ready')).to_have_text('1')
            page.get_by_role('button',name='Not Filled',exact=False).click()
            page.get_by_role('button',name='Not Pursuing',exact=True).click()
            page.get_by_label('Reason (optional)').fill('References required upfront.')
            page.get_by_role('button',name='Archive Application').click()
            expect(page.locator('#filter')).to_have_value('Not Pursuing')
            expect(page.get_by_text('Reason · References required upfront.')).to_be_visible()
            expect(page.get_by_role('link',name='Open Official Application')).to_have_count(0)
            expect(page.get_by_role('button',name='Open Documents Folder')).to_be_enabled()
            state = self.call('/api/state?filter=Not%20Pursuing')[1]
            self.assertEqual(state['counts']['Ready for My Review'],0)
            self.assertEqual(state['rows'][0]['application_id'],app['id'])
            self.assertIsNone(prepare_queued_form(self.engine,owner,app['id']))
            self.assertIn('Not Pursuing',(folder/'Application_Details.txt').read_text(encoding='utf-8'))
            batch = db.latest_discovery_batch(owner)
            self.assertTrue(any(row['status']=='Not Pursuing' and row['excluded']
                                for row in self.server.search_results.page(batch['id'],'excluded','','fit',False,0)['rows']))
            page.get_by_role('button',name='Reconsider').click()
            expect(page.locator('#filter')).to_have_value('All')
            expect(page.get_by_role('link',name='Open Official Application')).to_have_attribute('href',listing.apply_url)
            self.assertEqual(self.call('/api/state')[1]['counts']['Ready for My Review'],1)
            chrome.close()
        decision = json.loads(note_for(self.engine,owner,app['job_id'])['details_json'])
        self.assertEqual([event['action'] for event in decision['pursuit_decisions']],['Not Pursuing','Reconsider'])
        self.assertEqual(db.documents(app['latest_run_id'],owner),original)
        self.assertIsNone(db.submission_attempt(app['id'],owner))

    def test_chrome_settings_and_reported_submission(self):
        from playwright.sync_api import expect, sync_playwright
        from ai_job_engine.email_confirmation import pending_reports

        owner = self.profile.id
        app, _ = self.review_package('Fixture Account',source='greenhouse')
        self.dashboard()
        self.assertEqual(self.call('/api/settings',token=False)[0],401)
        self.assertEqual(self.call('/api/settings',{'section':'email','email_confirmation_auto_check':True})[0],409)
        with sync_playwright() as playwright:
            chrome = playwright.chromium.launch(channel='chrome',headless=True)
            page = chrome.new_page(viewport={'width':1440,'height':950})
            page.route('**/*',lambda route: route.continue_() if route.request.url.startswith(self.server.origin+'/') else route.abort())
            page.goto(self.server.launch_url)
            page.get_by_role('navigation',name='Main navigation').get_by_role('link',name='Settings').click()
            expect(page.get_by_text('Gmail uses read-only access',exact=False)).to_be_visible()
            expect(page.locator('#gmail-state')).to_have_text('Gmail not connected')
            expect(page.locator('#gmail-client')).to_be_enabled()
            self.assertFalse(self.engine.workspace.path('gmail').exists())
            expect(page.get_by_role('button',name='Connect Gmail')).to_be_disabled()
            expect(page.get_by_role('button',name='Check Now')).to_be_disabled()
            page.get_by_label('Approved GitHub URL').fill('https://github.com/fixture-account')
            page.get_by_role('button',name='Save profile link').click()
            expect(page.locator('#settings-status')).to_have_text('Settings saved.')
            self.assertEqual(self.engine.db.profile(owner).github,'https://github.com/fixture-account')
            page.get_by_label('Target roles, one per line').fill('Data Engineer\nAnalytics Engineer')
            page.get_by_role('button',name='Save search preferences').click()
            self.wait_until(lambda:self.engine.db.profile(owner).search_preferences.target_titles==['Data Engineer','Analytics Engineer'])
            if os.environ.get('AIJE_DASHBOARD_TEST_SCREENSHOTS'):
                folder = Path(os.environ['AIJE_DASHBOARD_TEST_SCREENSHOTS'])
                page.screenshot(path=folder/'settings-1440.png',full_page=True)
                page.set_viewport_size({'width':480,'height':880})
                self.assertTrue(page.evaluate('document.documentElement.scrollWidth<=innerWidth'))
                page.screenshot(path=folder/'settings-480.png',full_page=True)
                page.set_viewport_size({'width':1440,'height':950})
            page.get_by_role('link',name='Home').click()
            page.get_by_role('button',name='Not Filled',exact=False).click()
            page.get_by_role('button',name='I Already Submitted').click()
            page.get_by_label('I personally submitted this exact application.').check()
            page.get_by_role('button',name='Save Submission Report').click()
            expect(page.locator('#filter')).to_have_value('Confirmation pending')
            expect(page.get_by_role('button',name='Record Employer Confirmation')).to_be_visible()
            expect(page.get_by_role('link',name='Open Official Application')).to_have_count(0)
            self.assertEqual(self.call('/api/state')[1]['counts']['Ready for My Review'],0)
            self.assertEqual(self.call('/api/state')[1]['counts']['Applied'],0)
            if os.environ.get('AIJE_DASHBOARD_TEST_SCREENSHOTS'):
                page.screenshot(path=folder/'confirmation-pending-1440.png',full_page=True)
            chrome.close()
        self.assertEqual(pending_reports(self.engine,owner)[0][0]['id'],app['id'])

    def test_gmail_controls_use_the_selected_profile_and_saved_policy(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        client = Mock(cancel=Event())
        connection = {'configured':False,'connected':False,'email':'','status':'Not connected'}
        client.status.side_effect = lambda: dict(connection)
        def disconnect():
            connection.update(connected=False,email='',status='Disconnected')
            return dict(connection)
        def connect(email):
            self.assertEqual(email,self.profile.email)
            connection.update(connected=True,email=email,status='Connected (read-only)')
            return dict(connection)
        def import_client(raw):
            self.assertEqual(raw,'fixture file')
            connection['configured']=True
            return dict(connection)
        client.connect.side_effect = connect
        client.disconnect.side_effect = disconnect
        client.import_client_data.side_effect = import_client
        self.dashboard()
        with patch.object(self.engine,'gmail_client',return_value=client), patch('ai_job_engine.dashboard_settings.libraries',return_value=SimpleNamespace()):
            self.assertEqual(self.call('/api/settings/gmail/connect',{})[0],409)
            self.assertEqual(self.call('/api/settings/gmail/import',{'client':'fixture file'})[0],200)
            self.wait_until(lambda: self.call('/api/settings/gmail')[1]['configured'] and not self.call('/api/settings/gmail')[1]['busy'])
            self.assertEqual(self.call('/api/settings/gmail/connect',{})[0],200)
            self.wait_until(lambda:self.call('/api/settings/gmail')[1]['connected'])
            self.wait_until(lambda:not self.call('/api/settings/gmail')[1]['busy'])
            self.assertEqual(self.call('/api/settings',{'section':'email','email_confirmation_auto_check':True})[0],200)
            self.assertTrue(self.engine.workspace.settings().email_confirmation_auto_check)
            self.assertEqual(self.call('/api/settings/gmail/check',{})[0],200)
            self.wait_until(lambda:'Checked 0 eligible' in self.call('/api/settings/gmail')[1]['message'])
            client.messages.assert_not_called()
            self.assertEqual(self.call('/api/settings/gmail/disconnect',{})[0],200)
            self.assertFalse(self.engine.workspace.settings().email_confirmation_auto_check)
            self.assertFalse(self.call('/api/settings/gmail')[1]['connected'])

    def test_slow_gmail_status_is_bounded_and_preferences_stay_readable(self):
        from unittest.mock import Mock

        client, started, release = Mock(), Event(), Event()
        def blocked_status():
            started.set()
            release.wait(3)
            return {'configured':True,'connected':True,'status':'Connected (read-only)'}
        client.status.side_effect = blocked_status
        self.dashboard()
        try:
            with (patch.object(self.engine,'gmail_client',return_value=client),
                  patch('ai_job_engine.dashboard_settings.GMAIL_STATUS_TIMEOUT',.08),
                  patch('ai_job_engine.dashboard_settings.libraries')):
                status, preferences = self.call('/api/settings?scope=preferences')
                self.assertEqual(status,200)
                self.assertNotIn('gmail',preferences)
                self.assertFalse(started.is_set())
                with self.assertLogs('ai_job_engine.dashboard_settings',level='WARNING') as logs:
                    code, result = self.call('/api/settings/gmail')
                self.assertEqual(code,200)
                self.assertIn('Retry status',result['status'])
                self.assertTrue(result['storage_blocked'])
                self.assertIn('Gmail status timed out',logs.output[0])
                release.set()
                self.wait_until(lambda: self.call('/api/settings/gmail')[1]['connected'])
        finally:
            release.set()

    def test_chrome_email_review_waits_for_explicit_confirmation(self):
        from playwright.sync_api import expect, sync_playwright

        owner = self.profile.id
        app, _ = self.review_package('Fixture Account',source='greenhouse')
        db = self.engine.db
        session, _ = db.start_employer_session(owner,app['id'],app['latest_run_id'],app['url'],{})
        attempt = db.claim_submission_attempt(app['id'],owner,session['id'],app['latest_run_id'],app['url'],'fixture','Fixture')
        db.mark_submission_unknown(app['id'],owner)
        db.release_missing_employer_session(session,{'requeue':False,'submission_uncertain':False})
        with db.connect() as conn:
            report = db.attempted_email_scope(conn,app['id'],owner)
        review = {'source':'gmail','sender_domain':'us.greenhouse-mail.io','received_at':attempt['created_at'],
                  'identity':'employer only','message_id_sha256':'a'*64,'can_confirm':True,
                  'reasons':['The receipt does not identify the exact role or requisition.']}
        self.assertTrue(self.engine.db.update_confirmation_email_review(app['id'],owner,report,review=review))
        self.dashboard()
        self.assertEqual(self.call('/api/confirmation-email/confirm',{'application':app['id'],'email_match':'a'*64})[0],409)
        with sync_playwright() as playwright:
            chrome = playwright.chromium.launch(channel='chrome',headless=True)
            page = chrome.new_page()
            page.route('**/*',lambda route: route.continue_() if route.request.url.startswith(self.server.origin+'/') else route.abort())
            page.goto(self.server.launch_url)
            page.get_by_role('link',name='Applications',exact=True).click()
            page.locator('#filter').select_option('Needs Attention')
            page.get_by_role('button',name='Fixture Account',exact=False).click()
            page.get_by_text('Review email match',exact=True).click()
            expect(page.get_by_text(review['reasons'][0])).to_be_visible()
            expect(page.get_by_role('button',name='Dismiss email match')).to_be_visible()
            expect(page.locator('[data-email-review] input')).not_to_be_checked()
            self.assertEqual(self.call('/api/state')[1]['counts']['Applied'],0)
            page.locator('[data-email-review] input').check()
            page.get_by_role('button',name='Confirm email match').click()
            expect(page.locator('#filter')).to_have_value('Applied')
            expect(page.get_by_role('row',name='Fixture Account',exact=False)).to_be_visible()
            page.get_by_role('link',name='Home',exact=True).click()
            expect(page.locator('#count-applied')).to_have_text('1')
            self.assertEqual(db.submission_attempt(app['id'],owner)['state'],'CONFIRMED')
            chrome.close()

    def test_chrome_home_progress_is_bounded_and_tracks_distinct_workers(self):
        from concurrent.futures import Future
        from playwright.sync_api import expect, sync_playwright
        from ai_job_engine.workflow import WorkerProgress

        strong = Qualification(outcome='Confident',score=95,reasons=['Synthetic qualified evidence'],
                               career_status='Eligible',geography_status='Eligible',eligibility_status='Eligible')
        target = strong.model_copy(update={'outcome':'Target','score':80})
        reach = strong.model_copy(update={'outcome':'Reach','score':66})
        self.dashboard()
        workflow = self.workflow
        clock = [100.]
        workflow.home_progress.clock = workflow.activity.clock = lambda:clock[0]
        worker = Future()
        with sync_playwright() as playwright:
            chrome = playwright.chromium.launch(channel='chrome',headless=True)
            page = chrome.new_page(viewport={'width':1440,'height':920})
            page.goto(self.server.launch_url)
            expect(page.locator('#live-stage')).to_have_text('Idle')
            expect(page.locator('#batch-progress')).to_be_hidden()
            self.review_package('PreparedEmployer')
            self.save_results_batch([(job(i+1),(strong,target,reach)[i%3]) for i in range(215)],
                                    prefs=preferences(max_discovery_jobs=230))
            self.assertEqual(self.call('/api/state?scope=home')[1]['rows'],[])
            self.assertEqual(len(self.call('/api/state')[1]['rows']),50)
            page.evaluate('refresh()')
            expect(page.locator('#live-stage')).to_have_text('Completed')
            expect(page.locator('#live-screened')).to_have_text('215 / 230 screened')
            expect(page.locator('#discovery-progress')).to_have_attribute('value','215')
            expect(page.locator('#live-matches')).to_have_text('72 Strong · 72 Target · 71 Reach · 0 Super Reach')
            with workflow.lock:
                workflow.work_task = worker
                workflow.mode = 'search'
                workflow._progress(WorkerProgress('Searching a source',stage='Discovering jobs',source='ashby',batch_limit=230))
            page.evaluate('refresh()')
            expect(page.locator('#live-stage')).to_have_text('Discovering jobs')
            expect(page.locator('#live-context')).to_contain_text('Ashby')
            expect(page.locator('#discovery-progress')).to_have_attribute('value','215')
            workflow._progress(WorkerProgress('Reading description',stage='Screening candidates',step='screening',batch_limit=230))
            page.evaluate('refresh()')
            expect(page.locator('#live-stage')).to_have_text('Screening job descriptions')
            workflow._progress(WorkerProgress('Checking requirements',stage='Screening candidates',step='qualification',
                employer='Active Employer',title='Data Engineer',source='ashby',batch_limit=230))
            page.evaluate('refresh()')
            expect(page.locator('#live-stage')).to_have_text('Evaluating qualifications')
            expect(page.locator('#live-context')).to_contain_text('Active Employer — Data Engineer')

            lanes = [dict(id=i,job_id=f'fixture-{i}',employer=f'Employer {i}',title='Data Engineer',task='documents',state='active',
                          stage='Generating tailored resume and cover letter',step='writing',progress_at=clock[0],stage_started=clock[0])
                     for i in range(1,6)]
            event = WorkerProgress('Writing documents',stage='Generating documents',active_workers=5,lanes=lanes)
            workflow._progress(event)
            page.evaluate('refresh()')
            expect(page.locator('#live-stage')).to_have_text('Generating resumes and cover letters')
            expect(page.locator('#live-workers')).to_have_text('Document workers 5 / 5')
            expect(page.locator('#live-context')).to_contain_text('Last evaluated')
            expect(page.locator('#lanes > li')).to_have_count(5)
            expect(page.locator('#lanes > li').first).to_contain_text('Resume Writing · Cover letter Writing')
            expect(page.locator('#latest-events > li')).to_have_count(2)
            self.assertFalse(page.locator('#home-log').evaluate('(element) => element.open'))
            if os.environ.get('AIJE_DASHBOARD_TEST_SCREENSHOTS'):
                folder=Path(os.environ['AIJE_DASHBOARD_TEST_SCREENSHOTS'])
                page.screenshot(path=folder/'fixture-home-active-1440.png',full_page=True)
                page.set_viewport_size({'width':2560,'height':1440})
                self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
                page.screenshot(path=folder/'fixture-home-active-1440p.png',full_page=True)
                page.set_viewport_size({'width':1440,'height':920})
            last = page.locator('#last-progress').inner_text()
            page.evaluate("document.getElementById('lanes').firstElementChild.fixtureMarker = true")
            clock[0] += 5
            workflow._progress(event)
            page.evaluate('refresh()')
            expect(page.locator('#last-progress')).to_have_text(last)
            self.assertTrue(page.evaluate("document.getElementById('lanes').firstElementChild.fixtureMarker"))
            lanes[0].update(step='validation',stage='Checking document facts',progress_at=clock[0],stage_started=clock[0])
            workflow._progress(WorkerProgress('Checking citations',active_workers=5,lanes=lanes))
            page.evaluate('refresh()')
            expect(page.locator('#lanes > li').first).to_contain_text('Validation Checking facts and structure')
            workflow.pause_work.set()
            page.evaluate('refresh()')
            expect(page.locator('#live-stage')).to_have_text('Paused')
            workflow.pause_work.clear()
            clock[0] += 100
            page.evaluate('refresh()')
            expect(page.locator('#live-stage')).to_have_text('Waiting for progress')
            expect(page.locator('#live-problem')).to_contain_text('No recent progress')
            expect(page.get_by_text('No recent progress',exact=True)).to_have_count(5)

            managed = Future()
            with workflow.lock:
                workflow.work_task = None
                workflow.browser_operation = 'prepare'
                workflow.browser_task = managed
            for step, stage in (
                ('opening','Opening the employer page'),
                ('navigation','Navigating to the application'),
                ('recognition','Recognizing rendered form fields'),
                ('filling','Filling approved fields'),
                ('attachment','Handling approved attachments'),
                ('verification','Verifying completed fields and attachments'),
                ('handoff','Preparing human handoff'),
            ):
                with workflow.lock:
                    workflow.home_progress.browser_step('Prepared Employer — Engineer',WorkerProgress(stage,step=step))
                page.evaluate('refresh()')
                expect(page.locator('#live-stage')).to_have_text(stage)
                expect(page.get_by_text('You control Chrome',exact=True)).to_have_count(0)
                if step=='attachment' and os.environ.get('AIJE_DASHBOARD_TEST_SCREENSHOTS'):
                    folder=Path(os.environ['AIJE_DASHBOARD_TEST_SCREENSHOTS'])
                    page.screenshot(path=folder/'fixture-home-form-1440.png',full_page=True)
            expect(page.locator('#live-workers')).to_have_text('Document workers 0 / 5')
            expect(page.locator('#live-browser-workers')).to_have_text('Browser worker 1 / 1')
            managed.set_exception(RuntimeError('fixture detail must not appear'))
            self.wait_until(lambda:workflow.browser_task is None)
            page.evaluate('refresh()')
            expect(page.locator('#live-stage')).to_have_text('Blocked')
            expect(page.locator('#live-browser-workers')).to_have_text('Browser worker 0 / 1')
            expect(page.locator('#live-problem')).to_contain_text('RuntimeError')
            self.assertNotIn('fixture detail must not appear',page.locator('#live-problem').inner_text())
            page.evaluate("""async () => {
                const original = window.fetch;
                window.fetch = () => Promise.reject(new DOMException('Fixture timeout','TimeoutError'));
                try { await refresh(); } finally { window.fetch = original; }
            }""")
            expect(page.locator('#connection')).to_contain_text('dashboard update timed out')
            expect(page.locator('#live-stage')).to_have_text('Blocked')
            page.evaluate('refresh()')
            expect(page.locator('#connection')).to_be_hidden()
            for width in (2560,1440,980,760,390):
                page.set_viewport_size({'width':width,'height':920})
                self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'),width)
            self.assertLessEqual(len(self.call('/api/state?scope=home')[1]['home_results']),4)
            chrome.close()

    def save_results_batch(self, postings=(), *, prefs=None, fetches=(), profile=None, revision=None):
        profile = profile or self.profile
        db = self.engine.db
        batch = db.create_discovery_batch(profile.id, revision or self.revision, profile, prefs or preferences(), 'test')
        ids = []
        for listing, qualification in postings:
            job_id, _ = db.ingest_discovered(batch, profile.id, listing)
            ids.append(job_id)
            if qualification:
                db.save_qualification(batch, job_id, qualification)
        for key, fetch, error in fetches:
            db.save_discovery_fetch(batch, key, fetch.model_dump_json() if fetch else None, error=error)
        db.claim_discovery(batch, profile.id, 'results-fixture')
        db.finish_discovery(batch, 'results-fixture', 'COMPLETED')
        return batch, ids

    def test_search_results_paginates_filters_and_reads_the_selected_observation(self):
        owner = self.profile.id
        q = Qualification(outcome='Target', score=75, reasons=['Saved evidence supports SQL.'],
                          career_status='Eligible', geography_status='Eligible', eligibility_status='Eligible')
        original = job(0, title='Historical title')
        old, (job_id,) = self.save_results_batch([(original, q)])
        postings = [(job(i, title=f'Data Engineer {i:03}'), q if i % 2 == 0 else
                     q.model_copy(update={'outcome': 'Needs Review'})) for i in range(63)]
        latest, ids = self.save_results_batch(postings)
        self.dashboard()
        root = '/api/search-results'
        self.assertEqual(self.call(root, token=False)[0], 401)
        _, first = self.call(root + '?sort=company&direction=desc')
        self.assertEqual(first['batch']['id'], latest)
        self.assertEqual(first['page'], {'offset': 0, 'size': 25, 'total': 63})
        self.assertEqual(first['rows'][0]['id'], ids[-1])
        self.assertNotIn('description', first['rows'][0])
        _, second = self.call(root + '?sort=company&direction=desc&offset=25')
        self.assertEqual(second['rows'][0]['id'], ids[37])
        _, filtered = self.call(root + '?view=review&query=engineer%2005')
        self.assertEqual(filtered['page']['total'], 5)
        self.assertTrue(all(row['fit'] == 'Review' for row in filtered['rows']))
        _, history = self.call(root + '/batches')
        self.assertEqual([row['id'] for row in history['batches']], [old])
        self.assertEqual(ids[0], job_id)
        _, past = self.call(f'{root}/{old}/{job_id}')
        _, present = self.call(f'{root}/{latest}/{job_id}')
        self.assertEqual((past['title'], present['title']), ('Historical title', 'Data Engineer 000'))
        self.assertEqual(past['description'], original.description)
        self.assertEqual(self.call(f'{root}/{old}/{ids[1]}')[0], 404)
        self.assertNotIn('providers', self.call('/api/state')[1])

        foreign = fixtures.profile(identifier=str(uuid4()))
        revision = import_bank(self.engine.workspace, self.engine.db, foreign, self.source, 'Fixture reviewer')
        alien, (alien_job,) = self.save_results_batch([(job(101), q)], profile=foreign, revision=revision)
        self.assertEqual(self.call(f'{root}?batch={alien}')[0], 404)
        self.assertEqual(self.call(f'{root}/{alien}/{alien_job}')[0], 404)
        self.assertEqual(self.call(root + '/batches')[1]['page']['total'], 1)
        self.assertEqual(self.engine.db.latest_discovery_batch(owner)['id'], latest)

    def test_search_results_explains_distinct_holds_and_saved_provider_outcomes(self):
        prefs = preferences(sources=[
            {'source': 'jobicy', 'board': 'feed', 'company': 'Jobicy'},
            {'source': 'remotive', 'board': 'cooldown', 'company': 'Remotive'},
            {'source': 'himalayas', 'board': 'unvisited', 'company': 'Himalayas'},
        ])
        self.engine.set_search_preferences(self.profile.id, prefs)
        feed = job().model_copy(update={
            'source': 'jobicy', 'job_url': 'https://jobicy.com/jobs/123-data-engineer',
            'apply_url': 'https://jobicy.com/jobs/123-data-engineer', 'employment_type': 'FullTime',
            'provenance': {'discovery_source': 'Jobicy'},
        })
        official = job(2)
        assessment = Qualification(outcome='Reach', score=57, reasons=['Saved assessment.'],
                                       matched_skills=['SQL'],
                                       career_status='Eligible', geography_status='Eligible', eligibility_status='Eligible')
        failed = FetchResult(jobs=[], raw_count=0, endpoint='', status='cooldown', http_status=429,
                             retry_at=datetime(2027, 1, 1, tzinfo=timezone.utc), network_requests=1)
        fetch = FetchResult(jobs=[feed], raw_count=3, endpoint='', network_requests=1, cache_hits=1,
                            intake={'retained': 1, 'Duplicate source observations': 2})
        batch, (feed_id, official_id) = self.save_results_batch([
            (feed, assessment), (official, assessment.model_copy(update={'outcome': 'Target'})),
        ], prefs=prefs, fetches=[('jobicy:feed', fetch, None), ('remotive:cooldown', failed, 'provider error (HTTP 429)')])
        self.engine.db.save_queue_note(self.profile.id, 'job:' + official_id, job_id=official_id, archived=True,
                                       details={'reason': 'Applicant held this posting for a later review.'})
        self.dashboard()
        root = '/api/search-results'
        _, report = self.call(root + '?view=deferred')
        self.assertEqual(report['summary']['eligible'], 2)
        self.assertEqual(report['summary']['complete'], 2)
        self.assertEqual(report['summary']['verified'], 1)
        self.assertEqual(report['summary']['authorized_qualified'], 0)
        self.assertEqual(report['summary']['queued'], 0)
        self.assertEqual(report['summary']['unqueued_reasons'], {
            'Official employer application destination unverified': 1, 'Archived or held for manual review': 1})
        _, detail = self.call(f'{root}/{batch}/{feed_id}')
        self.assertIsNone(detail['destination'])
        self.assertIn('destination unverified', detail['reason'])
        self.assertEqual(self.call(root + '?view=review')[1]['rows'][0]['reason'],
                         'Applicant held this posting for a later review.')
        _, coverage = self.call(root + '?view=providers')
        providers = {row['provider']: row for row in coverage['rows']}
        self.assertEqual((providers['Jobicy']['returned'], providers['Jobicy']['retained'], providers['Jobicy']['duplicates']), (3, 1, 2))
        self.assertEqual(providers['Remotive']['states'], ['cooldown (HTTP 429)'])
        self.assertEqual(providers['Remotive']['errors'], ['provider error (HTTP 429)'])
        self.assertIn('2027-01-01', providers['Remotive']['retry_at'])
        self.assertEqual(providers['Himalayas']['states'], ['not visited'])
        self.assertIsNone(providers['Himalayas']['duplicates'])

    def test_chrome_search_results_navigation_details_and_coverage(self):
        from playwright.sync_api import expect, sync_playwright

        _, facts = load_facts(self.engine.workspace, self.engine.db, self.profile.id)
        assessment = Qualification(outcome='Target', score=75, reasons=['Saved assessment.'],
            career_status='Eligible', geography_status='Eligible', eligibility_status='Eligible',
            matched_skills=['SQL'], missing_skills=['Spark'], requirements=[
                RequirementAssessment(quote='Experience with SQL.', priority='required', matched=['SQL'],
                                      fact_ids=[facts[0].id]),
                RequirementAssessment(quote='Spark is preferred.', priority='preferred', missing=['Spark'])])
        earlier, _ = self.save_results_batch([(job(90, title='Earlier saved job'), assessment)])
        listing = job(1, title='Data Engineer 01').model_copy(update={
            'description': 'Save <strong>literal text</strong> and retain the entire job description.'})
        postings = [(listing, assessment)] + [(job(i, title=f'Data Engineer {i:02}'), assessment) for i in range(2, 29)]
        fetch = FetchResult(jobs=[listing], raw_count=1, endpoint='', network_requests=1, intake={'retained': 1})
        self.save_results_batch(postings, fetches=[('example', fetch, None)])
        self.dashboard()
        with sync_playwright() as playwright:
            chrome = playwright.chromium.launch(channel='chrome', headless=True)
            page = chrome.new_page()
            page.goto(self.server.launch_url)
            expect(page.get_by_role('link', name='Find jobs')).to_be_visible()
            page.get_by_role('link', name='Search Results', exact=True).click()
            expect(page.get_by_role('heading', name='Latest run')).to_be_visible()
            expect(page.get_by_label('View', exact=True)).to_have_value('all')
            expect(page.locator('#search-rows tr')).to_have_count(25)
            page.get_by_role('button', name='Next page', exact=True).click()
            expect(page.locator('#search-rows tr')).to_have_count(3)
            page.get_by_role('button', name='Employer and title').click()
            expect(page.locator('#search-rows tr')).to_have_count(25)
            page.get_by_role('button', name='Data Engineer 01', exact=True).click()
            dialog = page.get_by_role('dialog')
            expect(dialog.get_by_role('heading', name='Mandatory requirements')).to_be_visible()
            expect(dialog.get_by_role('heading', name='Preferred requirements')).to_be_visible()
            dialog.get_by_role('button', name='Show full evidence').click()
            expect(dialog.get_by_text(facts[0].text, exact=True)).to_be_visible()
            expect(dialog.locator('.saved-description')).to_have_text(listing.description)
            expect(dialog.locator('.saved-description strong')).to_have_count(0)
            expect(dialog.get_by_role('link', name='Open official posting or application')).to_have_attribute('href', listing.apply_url)
            dialog.get_by_role('button', name='Close', exact=True).click()
            page.get_by_label('Find a job').fill('Data Engineer 28')
            expect(page.locator('#search-rows tr')).to_have_count(1)
            page.get_by_label('View', exact=True).select_option('providers')
            expect(page.get_by_role('columnheader', name='Request outcomes')).to_be_visible()
            expect(page.locator('#search-rows')).to_contain_text('returned results')
            page.get_by_label('View', exact=True).select_option('all')
            page.get_by_label('Discovery run').select_option(earlier)
            expect(page.get_by_role('heading', name='Historical run')).to_be_visible()
            expect(page.get_by_role('button', name='Earlier saved job')).to_be_visible()
            page.get_by_role('link', name='Home', exact=True).click()
            expect(page.get_by_role('heading', name='AI Job Engine')).to_be_visible()
            expect(page.get_by_role('heading', name='Search Results', exact=True)).to_be_hidden()
            chrome.close()

    def save_posting_reviews(self, batch, records):
        snapshots = {row['job_id']: row for row in self.engine.db.discovery_rows(batch, self.profile.id)}
        reviews = {}
        for job_id, record in records.items():
            row = snapshots[job_id]
            reviews[row['observation_id']] = {
                'job_id': job_id, 'source_url': json.loads(row['payload_json'])['job_url'],
                'checked_at': datetime.now(timezone.utc).isoformat(), **record}
        self.engine.workspace.path('posting_reviews.json').write_text(
            json.dumps({'applicant_id': self.profile.id, 'observations': reviews}), encoding='utf-8')

    def test_shortlist_preserves_rejection_and_exact_applied_and_unknown_requisitions(self):
        from ai_job_engine.application_queue import duplicate_reason
        from test_employer_confirmation import POSTING

        owner = self.profile.id
        db = self.engine.db
        old, _ = self.save_results_batch()
        official = job(198)
        db.ingest_discovered(old, owner, official)
        app_id, _ = db.create_application_for_job(owner, db.discovery_rows(old, owner)[0]['job_id'])
        db.record_manual_submission(app_id, owner, submitted_at=datetime.now(timezone.utc).isoformat(),
                                    confirmed_by='fixture', evidence='Fixture receipt', destination=official.apply_url, confirmed=True)
        uncertain, attempt, _, _ = setup_uncertain(self.engine, owner)
        q = Qualification(outcome='Target', score=75, reasons=['Saved assessment.'],
                          career_status='Eligible', geography_status='Eligible', eligibility_status='Eligible')
        spec = SourceSpec(source='himalayas', board='data', company='Himalayas')
        listings = [normalize_market(remote_posting(
            guid=f'https://himalayas.app/companies/example-company/jobs/{slug}',
            applicationLink=f'https://himalayas.app/companies/example-company/jobs/{slug}?utm_source=api',
            title=title, expiryDate=None), spec, datetime.now(timezone.utc)) for slug, title in
            [('applied', 'Data Engineer'), ('uncertain', 'Data Engineer'),
             ('archived', 'Archived Data Engineer'), ('rejected', 'Rejected Data Engineer'), ('new', 'Data Engineer')]]
        batch, ids = self.save_results_batch([(listing, q) for listing in listings])
        self.save_posting_reviews(batch, {
            ids[0]: {'same_requisition': True, 'official_url': official.job_url},
            ids[1]: {'same_requisition': True, 'official_url': POSTING},
        })
        db.save_queue_note(owner, 'job:' + ids[2], job_id=ids[2], archived=True, details={'reason':'Archived earlier.'})
        db.save_queue_note(owner, 'job:' + ids[3], job_id=ids[3], details={'applicant_rejected': True, 'reason': 'Applicant declined.'})
        self.dashboard()
        path = '/api/search-results'
        excluded = {row['status'] for row in self.call(path + '?view=excluded')[1]['rows']}
        self.assertEqual(excluded, {'Applied', 'Protected submission', 'Archived', 'Applicant rejected'})
        self.assertEqual([row['id'] for row in self.call(path + '?view=verification')[1]['rows']], [ids[4]])
        self.assertEqual(self.call(path + '?view=actionable')[1]['rows'], [])
        for protected in ids[:2]:
            detail = self.call(f'{path}/{batch}/{protected}')[1]
            self.assertIsNone(detail['destination'])
            self.assertIn('Exact employer requisition', duplicate_reason(self.engine, owner, protected))
            with self.assertRaisesRegex(ValueError, 'prior submission'):
                self.engine.prepare_discovered(batch, owner, protected, review_only=True, writer=DemoWriter())
        with self.assertRaisesRegex(ValueError, 'deliberately rejected'):
            self.engine.prepare_discovered(batch, owner, ids[3], review_only=True, writer=DemoWriter())
        self.assertEqual(self.call(path)[1]['page']['total'], 5)
        self.assertEqual(db.submission_attempt(uncertain['id'], owner)['id'], attempt['id'])
        self.assertEqual(db.submission_attempt(uncertain['id'], owner)['state'], 'UNKNOWN')
        self.assertEqual(self.call('/api/state')[1]['counts']['Applied'], 1)

    def test_verified_manual_route_prepares_documents_without_bypassing_himalayas(self):
        from ai_job_engine.application_queue import process_batch
        from ai_job_engine.qualification import evaluate

        owner = self.profile.id
        prefs = preferences(preference_notes=[AUTOMATIC_DOCUMENT_PREPARATION_NOTE])
        self.engine.set_search_preferences(owner, prefs)
        settings = self.engine.workspace.settings()
        self.engine.workspace.save_settings(settings.model_copy(update={'preparation_enabled': True}))
        clock = datetime.now(timezone.utc)
        provider = 'https://himalayas.app/companies/example-company/jobs/data-engineer?utm_source=api&ref=exact'
        official = 'https://apply.workable.com/example/j/AB12/'
        listing = normalize_market(remote_posting(applicationLink=provider),
                                   SourceSpec(source='himalayas', board='data', company='Himalayas'), clock)
        _, facts = load_facts(self.engine.workspace, self.engine.db, owner)
        assessment = evaluate(listing, self.profile, facts, prefs)
        batch, (job_id,) = self.save_results_batch([(listing, assessment)], prefs=prefs)
        self.save_posting_reviews(batch, {job_id: {
            'availability': 'Open', 'full_time': True, 'manual_ready': True, 'official_url': official, 'evidence_url': official,
            'application_url': official+'apply/',
        }})
        self.dashboard()
        path = '/api/search-results'
        first = self.call(path + '?view=manual')[1]['rows'][0]
        self.assertEqual(first['id'], job_id)
        self.assertEqual(self.call(f'{path}/{batch}/{job_id}')[1]['destination']['url'], provider)
        self.assertEqual(self.call(f'{path}/{batch}/{job_id}')[1]['qualification']['outcome'], assessment.outcome)

        def checker(_):
            self.fail('Document-only prepared opportunity must not open or check a form')

        outcome = process_batch(self.engine, batch, owner, checker=checker, writer=DemoWriter())
        self.assertEqual(outcome['documents_prepared'], 1)
        self.assertEqual(outcome['prepared_application_ids'], [])
        self.assertIsNone(self.engine.employer_status(owner))
        note = json.loads(self.engine.db.queue_notes(owner)[0]['details_json'])
        self.assertEqual(note['manual_destination']['url'], provider)
        self.assertTrue(note['manual_documents'])
        app = self.engine.db.discovery_rows(batch, owner)[0]
        self.assertEqual(app['qualification_json'], assessment.model_dump_json())
        with self.engine.db.connect() as connection:
            saved=connection.execute('SELECT id,status FROM applications WHERE job_id=? AND applicant_id=?',(job_id,owner)).fetchone()
        if saved['status'] != 'READY':
            self.engine.approve(saved['id'],owner,'Fixture')
        ready=self.call('/api/state?filter=Documents%20Ready')[1]['rows']
        self.assertEqual([item['review_destination']['url'] for item in ready],[official+'apply/'])

    def test_add_official_url_uses_the_same_search_without_starting_a_browser(self):
        from ai_job_engine.discovery import GreenhouseSource,PublicJobSources
        from test_discovery import greenhouse_posting
        posting=greenhouse_posting(17)
        calls=[]
        def transport(request,timeout):
            calls.append(request.full_url)
            return BytesIO(json.dumps(posting).encode())
        owner=self.profile.id
        self.engine.set_search_preferences(owner,preferences(sources=[{'source':'greenhouse','board':'example','company':'Example'}]))
        source=PublicJobSources({'greenhouse':GreenhouseSource(transport=transport,is_live=False)})
        self.dashboard(source=source)
        self.assertEqual(self.call('/api/add-job',{'url':'https://example.test/job'})[0],409)
        self.assertEqual(self.call('/api/add-job',{'url':posting['absolute_url']})[0],200)
        self.wait_until(lambda:(self.engine.db.latest_discovery_batch(owner) or {}).get('status')=='COMPLETED')
        self.assertEqual(calls,['https://boards-api.greenhouse.io/v1/boards/example/jobs/17'])
        self.assertEqual(self.call('/api/state')[1]['funnel']['screened'],1)


    def test_workflow_ownership_and_orphan_recheck_preserve_history(self):
        owner=self.profile.id
        app, protected, _, _=setup_uncertain(self.engine,owner)
        with workflow_owner(self.engine.workspace):
            with self.assertRaisesRegex(ValueError,'already open'):
                with workflow_owner(self.engine.workspace):
                    self.fail('Another interactive owner acquired the workspace')
        with workflow_owner(self.engine.workspace):
            pass
        # A different, interrupted preparation occupies the browser slot.
        pending=self.engine.prepare(owner,fixtures.JOB.model_copy(update={'company':'Interrupted Fixture'}),writer=DemoWriter())
        session,_=self.engine.db.start_employer_session(owner,pending['id'],pending['latest_run_id'],
            'https://example.test/apply',{'owner_pid':77,'manual_control_intent':True,'upload_attempts':{'resume':{}}})
        self.dashboard()
        self.assertEqual(self.call('/api/prepare',{})[0],409)
        self.assertEqual(self.call('/api/stop-server',{})[0],409)
        with patch('ai_job_engine.browser_recovery.browser_presence',return_value=('gone',None)):
            self.assertEqual(self.call('/api/recheck',{'application':pending['id']})[0],200)
            self.wait_until(lambda:self.engine.employer_status(owner) is None)
        closed=self.engine.db.employer_session(session['id'],owner)
        self.assertTrue(json.loads(closed['details_json'])['startup_recovery']['submission_uncertain'])
        self.assertEqual(self.engine.db.submission_attempt(app['id'],owner),protected)




