"""The pipeline board: append-only steps, honest stages, and no change to duplicate protection."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import StringIO
import json
import sqlite3
import unittest
import urllib.error
import urllib.request

from ai_job_engine import pipeline, receipts
from ai_job_engine.application_queue import submission_protection
from ai_job_engine.cli import main
from ai_job_engine.database import Database
from ai_job_engine.providers import DemoWriter
import test_dashboard
import test_engine as fixtures

SITE = 'https://job-boards.greenhouse.io/exampleco/jobs/7654321'
VERIFY = {'official_url': SITE, 'checked_at': '2026-12-01T10:00:00+00:00', 'proof': 'Apply button present'}
AUTOFILL = {'form_url': SITE, 'fields_filled': 14, 'blank': [{'field': 'Gender', 'reason': 'yours to answer'}]}
SEEN = 'Thank you for applying. We received your application.'


def ago(**delta):
    return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat()


class PipelineTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp

    def add(self, company='Exampleco', title='Data Engineer', url=SITE):
        result = receipts.add_application(self.engine, self.profile.id, company=company, title=title, url=url,
                                          different_posting=True)
        return result['job_id'], result['application_id']

    def step(self, job, stage, outcome='passed', **options):
        return pipeline.record(self.engine, self.profile.id, job, stage, outcome, **options)

    def where(self, job):
        owner = self.profile.id
        with self.engine.db.connect() as conn:
            pod = pipeline.pod_map(conn, owner).get(job) or pipeline._pod_id(owner, job)
        detail = pipeline.pod_detail(self.engine, owner, pod)
        return detail['kind'], detail['stage']

    def confirm(self, app, url=SITE, **options):
        return receipts.record_receipt(self.engine, self.profile.id, application_id=app, kind='confirmation_page',
                                       submitted_at=ago(minutes=2), destination=url, evidence=SEEN, **options)

    def count(self, table):
        with self.engine.db.connect() as conn:
            return conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]

    def test_steps_move_one_pod_and_only_a_receipt_reaches_applied(self):
        job, app = self.add()
        self.step(job, 'verify', evidence=VERIFY)
        self.assertEqual(self.where(job), ('belt', 3))
        self.step(job, 'fit', evidence={'fit': 'Reach', 'supported': ['SQL'], 'gaps': ['dbt']})
        self.assertEqual(self.where(job), ('belt', 5))
        self.step(job, 'autofill', evidence=AUTOFILL)
        self.assertEqual(self.where(job), ('belt', 7))
        self.step(job, 'review')
        self.assertEqual(self.where(job), ('belt', 7))
        self.confirm(app)
        self.assertEqual(self.where(job), ('applied', 8))
        board = pipeline.board(self.engine, self.profile.id)
        self.assertEqual([(c['step'], c['today']) for c in board['done']], [('Confirmation page seen', True)])
        self.assertEqual(board['totals']['completed'], 1)

    def test_repeat_is_unchanged_and_conflicting_repeat_is_refused(self):
        job, _ = self.add()
        first = self.step(job, 'verify', evidence=VERIFY)
        self.assertEqual(self.step(job, 'verify', evidence=VERIFY), {'event': first['event'], 'result': 'unchanged'})
        with self.assertRaisesRegex(ValueError, 'different details'):
            self.step(job, 'verify', evidence={**VERIFY, 'proof': 'Something else'})
        self.assertEqual(self.count('pipeline_events'), 1)

    def test_bad_records_are_refused(self):
        job, _ = self.add()
        refused = [
            ('verify', 'passed', {'evidence': {**VERIFY, 'official_url': 'https://www.linkedin.com/jobs/view/1'}}),
            ('verify', 'passed', {'evidence': {**VERIFY, 'answers': 'x'}}),
            ('fit', 'passed', {'evidence': {'fit': 'Reach'}}),
            ('documents', 'passed', {'evidence': {'files': [{'path': 'missing.docx', 'sha256': 'a'}]}}),
            ('autofill', 'passed', {'evidence': {**AUTOFILL, 'blank': ['Gender']}}),
            ('review', 'passed', {}),
            ('verify', 'closed', {}),
            ('verify', 'started', {'occurred_at': ago(days=-1)}),
            ('applied', 'passed', {}),
        ]
        for stage, outcome, options in refused:
            with self.subTest(stage=stage, options=options), self.assertRaises(ValueError):
                self.step(job, stage, outcome, **options)
        with self.assertRaises(ValueError):
            pipeline.record(self.engine, self.profile.id, 'no-such-job', 'verify', 'started')
        with self.assertRaises((ValueError, sqlite3.IntegrityError)):
            pipeline.record(self.engine, 'someone-else', job, 'verify', 'started')
        self.assertEqual(self.count('pipeline_events'), 0)

    def test_documents_are_checked_against_the_files(self):
        job, _ = self.add()
        path = self.home / 'resume.docx'
        path.write_bytes(b'fixture')
        self.step(job, 'documents', evidence={'files': [{'path': str(path), 'sha256': sha256(b'fixture').hexdigest()}]})
        self.assertEqual(self.where(job), ('belt', 6))

    def test_lanes_and_reopening(self):
        job, _ = self.add()
        self.step(job, 'autofill', 'started')
        self.step(job, 'autofill', 'blocked', reason='Sign-in required')
        self.assertEqual(self.where(job), ('blocked', 6))
        self.step(job, 'autofill', 'reopened', reason='Signed in')
        self.step(job, 'autofill', 'started')
        self.assertEqual(self.where(job), ('belt', 6))
        self.assertEqual(self.count('pipeline_events'), 4)

    def test_history_is_append_only(self):
        job, _ = self.add()
        session = pipeline.start_session(self.engine, self.profile.id, 'Morning')
        self.step(job, 'verify', evidence=VERIFY, session_id=session)
        pipeline.end_session(self.engine, self.profile.id, session)
        with self.assertRaises(ValueError):
            pipeline.end_session(self.engine, self.profile.id, session)
        for statement in ('UPDATE pipeline_events SET reason=1', 'DELETE FROM pipeline_events',
                          'DELETE FROM pipeline_sessions', 'UPDATE pipeline_sessions SET ended_at=NULL'):
            with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                with self.engine.db.connect(transaction=True) as conn:
                    conn.execute(statement)

    def test_copies_link_into_one_protected_pod_and_can_be_separated(self):
        owner = self.profile.id
        first, app = self.add()
        second, _ = self.add('Exampleco, Inc.', url='https://www.exampleco.com/careers/data-engineer')
        third, _ = self.add('Exampleco', url='https://www.exampleco.com/jobs/other-opening')

        def pods():
            board = pipeline.board(self.engine, owner)
            return sorted(card['copies'] for stage in board['stages'] for card in stage['pods'])

        self.assertEqual(pods(), [1, 1, 1])  # The same company and title never links by itself.
        self.confirm(app)
        pipeline.link(self.engine, owner, second, first, 'user_confirmed')
        self.assertEqual(self.where(second), ('applied', 8))
        self.assertEqual(pods(), [1, 2])
        pipeline.link(self.engine, owner, third, second, 'user_confirmed')
        self.assertEqual(pods(), [3])
        pipeline.link(self.engine, owner, third, first, 'separated')
        self.assertEqual(self.where(third), ('new', 1))
        self.assertEqual(self.where(second), ('applied', 8))
        pipeline.link(self.engine, owner, first, second, 'separated')  # Naming the origin also works.
        self.assertEqual(self.where(second), ('new', 1))
        self.assertEqual(self.where(first), ('applied', 8))

    def test_duplicate_check_reads_protection_without_changing_it(self):
        owner = self.profile.id
        first, app = self.add()
        second, _ = self.add(url='https://www.exampleco.com/careers/data-engineer')
        self.assertFalse(pipeline.check_duplicate(self.engine, owner, second)['duplicate'])
        self.assertEqual(self.where(second), ('belt', 4))
        self.confirm(app)
        pipeline.link(self.engine, owner, second, first, 'user_confirmed')
        before = submission_protection(self.engine, owner)
        self.assertTrue(pipeline.check_duplicate(self.engine, owner, second)['duplicate'])
        self.assertEqual(submission_protection(self.engine, owner), before)

    def test_reported_submission_waits_a_day_then_is_uncertain(self):
        job, app = self.add()
        self.engine.db.report_manual_submission(app, self.profile.id, submitted_at=ago(minutes=5))
        self.assertEqual(self.where(job), ('waiting', 7))
        later = pipeline.board(self.engine, self.profile.id, now=datetime.now(timezone.utc) + timedelta(hours=25))
        self.assertEqual(later['lanes']['uncertain']['count'], 1)

    def test_prepared_documents_are_not_shown_as_a_filled_form(self):
        app = self.engine.prepare(self.profile.id, fixtures.JOB, writer=DemoWriter())
        job = self.engine.db.application(app['id'], self.profile.id)['job_id']
        self.assertEqual(self.where(job), ('older', 2))
        board = pipeline.board(self.engine, self.profile.id)
        self.assertEqual((board['stages'][1]['older'], board['stages'][6]['count']), (1, 0))

    def test_existing_database_is_backed_up_and_old_rows_are_unchanged(self):
        self.add()
        path = self.engine.db.path
        with self.engine.db.connect() as conn:
            for table in ('pipeline_events', 'pipeline_pod_members', 'pipeline_pods', 'pipeline_sessions'):
                conn.execute(f'DROP TABLE {table}')
            before = list(conn.iterdump())
        Database(path, self.engine.workspace.environment).initialize()
        Database(path, self.engine.workspace.environment).initialize()
        self.assertEqual(len(list(path.parent.glob(path.name + '.pipeline-*.backup'))), 1)
        with self.engine.db.connect() as conn:
            after = [line for line in conn.iterdump() if 'pipeline_' not in line]
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 9)
        self.assertEqual(after, before)

    def test_completed_list_keeps_a_session_across_midnight(self):
        _, app = self.add()
        pipeline.start_session(self.engine, self.profile.id, 'Late night')
        self.confirm(app)
        tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
        done = pipeline.board(self.engine, self.profile.id, now=tomorrow)['done']
        self.assertEqual([(c['today'], c['this_session']) for c in done], [(False, True)])

    def test_pods_show_salary_only_after_a_sourced_fit(self):
        job, _ = self.add()
        def card():
            return [c for s in pipeline.board(self.engine, self.profile.id)['stages'] for c in s['pods']][0]
        self.assertEqual(card()['salary'], '')
        self.step(job, 'fit', evidence={'fit': 'Strong', 'supported': ['SQL'], 'gaps': [], 'salary': '$120K',
                                        'salary_source': 'Employer posting'})
        self.assertEqual(card()['salary'], '$120K')

    def test_uncertain_and_skipped_stay_until_reopened(self):
        owner = self.profile.id
        first, _ = self.add()
        second, _ = self.add(url='https://www.exampleco.com/careers/data-engineer')
        pipeline.link(self.engine, owner, second, first, 'user_confirmed')
        self.step(first, 'autofill', 'uncertain', reason='Submit may have been clicked')
        with self.assertRaisesRegex(ValueError, 'reopened'):
            self.step(second, 'verify', 'started')
        self.assertTrue(pipeline.check_duplicate(self.engine, owner, second)['duplicate'])
        self.assertEqual(self.where(second)[0], 'uncertain')
        with self.assertRaisesRegex(ValueError, 'Only you'):
            self.step(first, 'autofill', 'reopened', reason='Checked')
        self.step(first, 'autofill', 'reopened', reason='No email, no record', actor='user')
        self.assertEqual(self.where(second)[0], 'belt')  # One reopening is enough.

    def test_a_second_block_with_the_same_reason_counts(self):
        job, _ = self.add()
        for _ in range(2):
            self.assertEqual(self.step(job, 'autofill', 'blocked', reason='CAPTCHA')['result'], 'recorded')
            self.assertEqual(self.step(job, 'autofill', 'blocked', reason='CAPTCHA')['result'], 'unchanged')
            self.assertEqual(self.where(job)[0], 'blocked')
            self.step(job, 'autofill', 'reopened', reason='Solved')
            self.step(job, 'autofill', evidence=AUTOFILL)
        self.assertEqual(self.count('pipeline_events'), 6)

    def test_board_agrees_with_duplicate_protection(self):
        owner = self.profile.id
        job, _ = self.add()
        url = 'url:' + pipeline.canonical_url(SITE)
        for protection in (({job: 'Protected submission'}, {}), ({}, {url[4:]: 'Applied'})):
            with self.subTest(protection=protection):
                board = pipeline.board(self.engine, owner, protection=protection)
                self.assertEqual(board['lanes']['uncertain']['count'], 1)
                self.assertEqual(board['stages'][0]['count'], 0)

    def test_newest_posting_check_decides_closed(self):
        job, _ = self.add()
        def check(*reviews):
            found = {str(i): {'job_id': job, 'availability': a, 'checked_at': at} for i, (a, at) in enumerate(reviews)}
            self.engine.workspace.path('posting_reviews.json').write_text(
                json.dumps({'applicant_id': self.profile.id, 'observations': found}), encoding='utf-8')
            return self.where(job)[0]
        self.assertEqual(check(('Closed', ago(days=5)), ('Open', ago(days=1))), 'new')
        self.assertEqual(check(('Open', ago(days=5)), ('Closed', ago(days=1))), 'closed')
        self.assertEqual(check(('Closed', ago(days=5)), ('Unknown', ago(days=1))), 'closed')

    def test_only_you_can_undo_your_own_set_aside(self):
        job, _ = self.add()
        self.engine.db.save_queue_note(self.profile.id, 'job:' + job, job_id=job, archived=True, details={'reason': 'No'})
        self.step(job, 'fit', 'reopened', reason='Looks good')
        self.assertEqual(self.where(job)[0], 'skipped')
        self.step(job, 'fit', 'reopened', reason='I want it', actor='user')
        self.assertEqual(self.where(job)[0], 'belt')

    def test_only_a_finished_form_waits_for_you(self):
        job, _ = self.add()
        def waiting():
            return pipeline.board(self.engine, self.profile.id)['totals']['waiting_for_you']
        self.step(job, 'review', 'started')
        self.assertEqual(waiting(), 0)
        self.step(job, 'autofill', evidence=AUTOFILL)
        self.assertEqual(waiting(), 1)

    def test_a_verified_copy_must_match_a_saved_address(self):
        owner = self.profile.id
        first, _ = self.add()
        second, _ = self.add(url='https://www.exampleco.com/careers/data-engineer')
        with self.assertRaisesRegex(ValueError, 'not saved'):
            pipeline.link(self.engine, owner, second, first, 'verified_same_posting',
                          {'official_url': 'https://www.exampleco.com/careers/other'})
        pipeline.link(self.engine, owner, second, first, 'verified_same_posting', {'official_url': SITE})

    def test_commands(self):
        ws = self.engine.workspace
        job, _ = self.add()
        evidence = self.home / 'verify.json'
        evidence.write_text(json.dumps(VERIFY), encoding='utf-8')

        def run(*args):
            out, err = StringIO(), StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(['--home', str(ws.home), '--env', ws.environment, *args])
            self.assertEqual(code, 0, err.getvalue())
            return json.loads(out.getvalue())

        session = run('pipeline-session', 'start', '--label', 'Morning')['session_id']
        run('pipeline-record', '--url', SITE, '--stage', 'verify', '--outcome', 'passed', '--session', session,
            '--evidence', str(evidence))
        self.assertFalse(run('pipeline-check-duplicate', '--job', job, '--session', session)['duplicate'])
        run('pipeline-session', 'end', '--session', session)
        self.assertEqual(self.where(job), ('belt', 4))


class PipelineRouteTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp
    dashboard = test_dashboard.DashboardTests.dashboard
    call = test_dashboard.DashboardTests.call
    add = PipelineTests.add

    def test_board_routes_need_the_token_and_show_the_pod(self):
        self.add()
        self.dashboard(legacy_preparation=None)
        status, board = self.call('/api/pipeline')[:2]
        self.assertEqual(status, 200)
        pod = next(c for s in board['stages'] for c in s['pods'])
        self.assertEqual(self.call('/api/pipeline/pod/' + pod['id'])[1]['company'], 'Exampleco')
        for path in ('/api/pipeline', '/api/pipeline/pod/' + pod['id']):
            with self.subTest(path=path), self.assertRaises(urllib.error.HTTPError) as refused:
                urllib.request.urlopen(self.server.origin + path)
            self.assertEqual(refused.exception.code, 401)


if __name__ == '__main__':
    unittest.main()
