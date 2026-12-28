"""Evidence-only reconciliation against temporary ledgers and synthetic receipts."""
import base64
from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

from ai_job_engine.application_queue import document_folder, duplicate_reason
from ai_job_engine.documents import export_excel
from ai_job_engine.employer_confirmation import confirmation_routes, record_confirmation
from ai_job_engine.gui_activity import collect_snapshot
from ai_job_engine.gui_presentation import present_application
from ai_job_engine.providers import DemoWriter
import test_engine as fixtures


POSTING = 'https://job-boards.greenhouse.io/example/jobs/1000000001'
PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAACklEQVR4nGNgAAAAAgABSK+kcQAAAABJRU5ErkJggg==')


def setup_uncertain(engine, owner, *, posting=POSTING, status=200, prior=True, provider_code=None):
    app = engine.prepare(owner, fixtures.JOB.model_copy(update={'url': posting}), writer=DemoWriter())
    engine.approve(app['id'], owner, 'Synthetic applicant')
    app = engine.db.application(app['id'], owner)
    provider, requisition, post, target = confirmation_routes(posting, app['company'], app['title'])
    destination = post if provider == 'lever' else posting
    details = {'owner_pid': 20, 'human_handoff': {'passive_observation': True, 'application_stages_observed': 2 if prior else 1},
               'questions': [{'label': 'An old required question', 'required': True}]}
    session, _ = engine.db.start_employer_session(owner, app['id'], app['latest_run_id'], destination, details)
    attempt = engine.db.claim_submission_attempt(app['id'], owner, session['id'], app['latest_run_id'], destination, 'fixture-fingerprint', 'Synthetic applicant')
    engine.db.mark_submission_unknown(app['id'], owner)
    engine.db.update_employer_session(session['id'], owner, 'CLOSED', 'Closed after human handoff', details)
    directory = engine.workspace.path('submission-receipts', 'acknowledgments')
    directory.mkdir(parents=True, exist_ok=True)
    def acknowledge(index, status, code):
        path = directory / (attempt['id'] + f'.manual-{index}.json')
        path.write_text(json.dumps({'attempt_id': attempt['id'], 'phase': f'manual-{index}', 'provider': provider,
            'post_url': post, 'requisition': requisition, 'http_status': status, 'provider_code': code,
            'response_body_sha256': sha256(b'synthetic response').hexdigest(), 'confirmation_required': True,
            'matching_confirmation_redirect': provider == 'lever' and status in {302, 303}}), encoding='utf-8')
        return path
    if prior:
        acknowledge(1, 428, 'captcha-failed')
    final_ack = acknowledge(2 if prior else 1, status, provider_code)
    return app, engine.db.submission_attempt(app['id'], owner), target, final_ack


class ConfirmationEvidenceTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp

    def setUp_record(self, **kwargs):
        self.owner = self.profile.id
        self.app, self.attempt, self.confirmation_url, self.final_ack = setup_uncertain(self.engine, self.owner, **kwargs)

    def record(self, url=None, **kwargs):
        return record_confirmation(self.engine, self.owner, self.app['id'],
                                   self.confirmation_url if url is None else url, **{'witnessed': True, **kwargs})

    def change_ack(self, path, **changes):
        data = json.loads(path.read_text(encoding='utf-8'))
        path.write_text(json.dumps({**data, **changes}), encoding='utf-8')

    def test_closed_greenhouse_email_sequence_confirms_once_and_exports(self):
        self.setUp_record()
        digests = {path: sha256(path.read_bytes()).digest() for path in self.final_ack.parent.iterdir()}
        recorded = self.record()
        receipt = json.loads(recorded['receipt_json'])
        self.assertEqual((recorded['state'], recorded['id'], recorded['export_pending']), ('CONFIRMED', self.attempt['id'], 0))
        self.assertEqual(receipt['confirmation_document_status'], None)
        self.assertFalse(receipt['response_and_dom_verified'])
        self.assertEqual([a['http_status'] for a in receipt['acknowledgments']], [428, 200])
        self.assertTrue(self.engine.workspace.path(receipt['evidence_path']).is_file())
        self.assertEqual({path: sha256(path.read_bytes()).digest() for path in digests}, digests)
        with self.assertRaises(ValueError):self.record()
        with self.engine.db.connect() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM submission_history').fetchone()[0], 1)
            self.assertEqual(conn.execute('SELECT submitted_at FROM confirmed_submissions').fetchone()[0], self.attempt['created_at'])
        book = load_workbook(self.engine.workspace.path('exports', self.owner + '.xlsx'), read_only=True)
        self.addCleanup(book.close)
        self.assertEqual(book['Applications']['A2'].value, self.app['id'])
        self.assertEqual(book['Applications'].max_row, 2)
        visible = present_application(collect_snapshot(self.engine, self.owner)['applications'][0])
        self.assertEqual((visible['display_status'], visible['current_issues']), ('Applied', []))
        self.assertTrue(duplicate_reason(self.engine, self.owner, self.app['job_id']))

    def test_screenshot_is_copied_and_bound_to_applicant_witness_and_route(self):
        self.setUp_record()
        image = self.home / 'original.png';image.write_bytes(PNG)
        for url, witnessed in (('', True), (self.confirmation_url.replace('1000000001', '1000000002'), True), (self.confirmation_url, False)):
            with self.assertRaises(ValueError):self.record(url, screenshot=image, witnessed=witnessed)
        invalid=image.with_name('image.txt');invalid.write_text('not a PNG screenshot',encoding='utf-8')
        with self.assertRaises(ValueError):self.record(screenshot=invalid)
        self.assertEqual(self.engine.db.submission_attempt(self.app['id'],self.owner),self.attempt)
        recorded = self.record(screenshot=image)
        proof = json.loads(recorded['receipt_json'])
        self.assertEqual(proof['screenshot_sha256'], sha256(PNG).hexdigest())
        self.assertEqual(self.engine.workspace.path(proof['screenshot_path']).read_bytes(), PNG)

    def test_wrong_origin_role_and_unwitnessed_public_url_cannot_confirm(self):
        self.setUp_record()
        for url in (self.confirmation_url.replace('example/', 'different/'),
                    self.confirmation_url.replace('greenhouse.io', 'greenhouse.io.evil.test'),
                    self.confirmation_url + '?secret=sensitive', POSTING):
            with self.subTest(url=url), self.assertRaises(ValueError):self.record(url)
        with self.assertRaises(ValueError):self.record(witnessed=False)
        self.assertEqual(self.engine.db.submission_attempt(self.app['id'],self.owner),self.attempt)

    def test_missing_earlier_response_ambiguous_response_and_mismatch_preserve_uncertain(self):
        self.setUp_record()
        first = self.final_ack.with_name(self.attempt['id'] + '.manual-1.json')
        self.change_ack(first, provider_code='unrecognized-provider-error')
        with self.assertRaisesRegex(ValueError, 'ambiguous'):self.record()
        self.change_ack(first, provider_code='captcha-failed')
        for changes in ({'http_status': 500}, {'accepted_response': False}, {'applicant_identity_mismatch': True},
                        {'requisition': '1000000002'}, {'response_body_sha256': None}):
            raw=self.final_ack.read_bytes()
            self.change_ack(self.final_ack, **changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):self.record()
            self.final_ack.write_bytes(raw)
        first.unlink()
        with self.assertRaisesRegex(ValueError, 'response sequence'):self.record()
        self.assertEqual(self.engine.db.submission_attempt(self.app['id'],self.owner),self.attempt)
        self.assertFalse(self.engine.workspace.path('submission-receipts','applicant-evidence').exists())

    def test_lever_matching_redirect_and_excel_error_keep_confirmed_record(self):
        self.setUp_record(posting='https://jobs.lever.co/example/12345678-1234-4234-8234-123456789abc', status=302, prior=False)
        self.change_ack(self.final_ack, matching_confirmation_redirect=False)
        with self.assertRaises(ValueError):self.record()
        self.change_ack(self.final_ack, matching_confirmation_redirect=True)
        with patch('ai_job_engine.employer_confirmation.export_excel', side_effect=PermissionError('open workbook')):
            attempt=self.record()
        self.assertEqual((attempt['state'], attempt['export_pending']), ('CONFIRMED',1))
        self.assertTrue(duplicate_reason(self.engine,self.owner,self.app['job_id']))
        export_excel(self.engine.workspace,self.engine.db,self.owner)
        self.assertEqual(self.engine.db.submission_attempt(self.app['id'],self.owner)['export_pending'],0)

    def test_confirmation_links_documents_to_the_original_run(self):
        self.setUp_record()
        confirm=self.record()
        original=self.engine.application_folder(self.app['id'],self.owner)
        self.engine.prepare(self.owner,fixtures.JOB.model_copy(update={'url':POSTING}),writer=DemoWriter(),retry=True)
        row=next(r for r in collect_snapshot(self.engine,self.owner)['applications'] if r['application_id']==self.app['id'])
        self.assertEqual(row['receipt']['document_run_id'],confirm['document_run_id'])
        self.assertEqual(document_folder(self.engine,self.owner,row),original)

    def test_generic_manual_recording_cannot_override_existing_uncertainty(self):
        self.setUp_record()
        with self.assertRaisesRegex(ValueError,'protected attempt'):
            self.engine.db.record_manual_submission(self.app['id'],self.owner,submitted_at='2026-01-01T00:00:00Z',
                confirmed_by='Fixture',evidence='Uncorrelated note',destination=POSTING,confirmed=True)
        self.assertEqual(self.engine.db.submission_attempt(self.app['id'],self.owner),self.attempt)
