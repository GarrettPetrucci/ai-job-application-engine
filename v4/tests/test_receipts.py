"""Recording confirmations for any employer, without weakening duplicate protection."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import sqlite3
import unittest

from ai_job_engine import receipts
from ai_job_engine.application_queue import application_statistics, duplicate_reason, submission_protection
from ai_job_engine.cli import main
from ai_job_engine.database import Database
from ai_job_engine.email_confirmation import check_confirmations, confirmation_candidates
import test_email_confirmation as emails
import test_engine as fixtures

SEEN = 'Thank you for applying. We received your application.'
SITES = {
    'Greenhouse Co': 'https://job-boards.greenhouse.io/greenhouseco/jobs/7654321',
    'Lever Co': 'https://jobs.lever.co/leverco/11111111-2222-3333-4444-555555555555',
    'Ashby Co': 'https://jobs.ashbyhq.com/ashbyco/11111111-2222-3333-4444-666666666666',
    'Workday Co': 'https://workdayco.wd1.myworkdayjobs.com/External/job/New-York/Data-Engineer_R12345',
    'Breezy Co': 'https://breezyco.breezy.hr/p/abc123-data-engineer',
    'Ownsite': 'https://www.ownsite.com/careers/data-engineer-42',
}


def ago(**delta):
    return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat()


class ReceiptTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp
    prepared = emails.ConfirmationEmailTests.prepared
    message = emails.ConfirmationEmailTests.message

    def add(self, company='Ownsite', url=None, title='Data Engineer'):
        return receipts.add_application(self.engine, self.profile.id, company=company, title=title,
                                        url=url or SITES[company])['application_id']

    def record(self, app_id, **changes):
        values = {'application_id': app_id, 'kind': 'confirmation_page', 'submitted_at': ago(minutes=5),
                  'destination': self.url_of(app_id), 'evidence': SEEN, **changes}
        return receipts.record_receipt(self.engine, self.profile.id, **values)

    def url_of(self, app_id):
        return self.engine.db.application(app_id, self.profile.id)['url']

    def table(self, name):
        with self.engine.db.connect() as conn:
            return [tuple(row) for row in conn.execute(f'SELECT * FROM {name}')]

    def uncertain(self, *, days=40):
        """A prepared application with an old UNKNOWN attempt."""
        app = self.prepared()
        owner, db = self.profile.id, self.engine.db
        app = db.application(app['id'], owner)
        session, _ = db.start_employer_session(owner, app['id'], app['latest_run_id'], app['url'],
            {'manual_control_intent': True, 'human_handoff': {'application_stages_observed': 0}})
        db.claim_submission_attempt(app['id'], owner, session['id'], app['latest_run_id'], app['url'], 'fixture', 'Fixture')
        db.mark_submission_unknown(app['id'], owner)
        with db.connect(transaction=True) as conn:
            conn.execute('UPDATE supervised_submission_attempts SET created_at=? WHERE application_id=?',
                         (ago(days=days), app['id']))
        return app

    def test_every_kind_of_employer_site_can_be_recorded_once(self):
        for company in SITES:
            with self.subTest(company=company):
                app_id = self.add(company)
                self.assertEqual(self.record(app_id, submitted_at=ago(minutes=5))['result'], 'confirmed')
                job_id = self.engine.db.application(app_id, self.profile.id)['job_id']
                self.assertTrue(duplicate_reason(self.engine, self.profile.id, job_id))
        self.assertEqual(len(self.table('confirmed_submissions')), len(SITES))
        self.assertEqual(application_statistics(self.engine, self.profile.id)['all_time'], len(SITES))
        rows = receipts.applied_rows(self.engine, self.profile.id)
        self.assertEqual({row['company'] for row in rows}, set(SITES))
        self.assertEqual({row['confirmed_by'] for row in rows}, {'Confirmation page seen'})

    def test_repeating_adds_nothing_and_new_evidence_is_counted_once(self):
        app_id, when = self.add(), ago(hours=1)
        self.record(app_id, submitted_at=when)
        self.assertEqual(self.record(app_id, submitted_at=when)['result'], 'unchanged')
        before = self.table('confirmed_submissions')
        self.assertEqual(self.record(app_id, kind='email_seen', submitted_at=when)['result'], 'added_evidence')
        self.assertEqual(self.table('confirmed_submissions'), before)
        self.assertEqual(len(self.table('submission_receipts')), 2)
        self.assertEqual(len(self.table('submission_history')), 2)
        self.assertEqual(application_statistics(self.engine, self.profile.id)['all_time'], 1)

    def test_preview_writes_nothing(self):
        app_id = self.add()
        self.assertEqual(self.record(app_id, preview=True)['result'], 'preview: confirmed')
        for name in ('confirmed_submissions', 'submission_receipts', 'submission_history', 'application_queue_notes'):
            self.assertEqual(self.table(name), [])

    def test_later_submission_counts_once_and_leaves_the_attempt_unknown(self):
        app = self.uncertain()
        attempts, job_id = self.table('supervised_submission_attempts'), app['job_id']
        with self.assertRaisesRegex(ValueError, 'submitted again'):
            self.record(app['id'])
        with self.assertRaisesRegex(ValueError, 'not the earlier attempt'):
            self.record(app['id'], submitted_again=False)
        self.assertEqual(application_statistics(self.engine, self.profile.id)['all_time'], 0)
        result = self.record(app['id'], submitted_again=True, kind='email_seen')
        self.assertEqual((result['relation'], result['earlier_attempt']), ('later_submission', 'UNKNOWN'))
        self.assertEqual(self.table('supervised_submission_attempts'), attempts)
        self.assertEqual(application_statistics(self.engine, self.profile.id)['all_time'], 1)
        self.assertEqual(len(receipts.applied_rows(self.engine, self.profile.id)), 1)
        self.assertTrue(duplicate_reason(self.engine, self.profile.id, job_id))
        with self.assertRaises(ValueError):
            self.engine.db.claim_submission_attempt(app['id'], self.profile.id, attempts[0][3], app['latest_run_id'],
                                                    app['url'], 'again', 'Fixture')
        with self.assertRaises(ValueError):
            self.engine.db.report_manual_submission(app['id'], self.profile.id)
        from ai_job_engine.gui_activity import collect_snapshot
        rows = collect_snapshot(self.engine, self.profile.id, preparing_jobs=())['applications']
        self.assertEqual([r['status'] for r in rows if r['application_id'] == app['id']], ['Submitted — Confirmed'])

    def test_protection_still_works_for_every_job_after_a_later_submission(self):
        app, other = self.uncertain(), self.add()
        self.record(app['id'], submitted_again=True)
        owner, db = self.profile.id, self.engine.db
        statuses, _ = submission_protection(self.engine, owner)
        self.assertEqual(statuses[app['job_id']], 'Applied')
        self.assertFalse(duplicate_reason(self.engine, owner, db.application(other, owner)['job_id']))
        confirmation_candidates(self.engine, owner)
        attempt = db.submission_attempt(app['id'], owner)
        with self.assertRaises(ValueError):
            db.claim_verification_continuation(app['id'], owner, attempt['id'], 'Fixture')

    def test_older_confirmed_row_with_unknown_attempt_is_not_resolved_by_more_evidence(self):
        app = self.uncertain()
        with self.engine.db.connect(transaction=True) as conn:
            conn.execute('INSERT INTO confirmed_submissions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', (app['id'], None, ago(days=40),
                'User-confirmed manual application', 'old', 'Fixture', app['url'], 'Submitted', '', '', '', ago(days=40)))
        statuses, _ = submission_protection(self.engine, self.profile.id)
        self.assertEqual(statuses[app['job_id']], 'Protected submission')
        self.assertEqual(self.record(app['id'], submitted_again=False)['relation'], 'same_attempt')
        self.assertEqual(application_statistics(self.engine, self.profile.id)['all_time'], 0)

    def test_same_posting_under_another_address_or_name_is_one_record(self):
        first = self.add('Greenhouse Co')
        again = receipts.add_application(self.engine, self.profile.id, company='Greenhouse Company', title='Data Engineer II',
            url='https://boards.greenhouse.io/greenhouseco/jobs/7654321?gh_jid=7654321')
        self.assertEqual((again['application_id'], again['created']), (first, False))

    def test_success_pages_must_match_the_posting_and_site(self):
        app_id = self.add('Greenhouse Co')
        for url in ('https://job-boards.greenhouse.io/greenhouseco/jobs/1111111/confirmation',
                    'https://job-boards.greenhouse.io/othercompany/thanks',
                    'https://www.unrelated-employer.com/thanks'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.record(app_id, destination=url)
        self.assertEqual(self.record(app_id, destination='https://www.unrelated-employer.com/thanks',
                                     other_address=True, preview=True)['result'], 'preview: confirmed')
        self.assertEqual(self.record(app_id, destination=SITES['Greenhouse Co'] + '/confirmation')['result'], 'confirmed')

    def test_receipt_for_the_same_attempt_confirms_it(self):
        app = self.uncertain(days=2)
        attempt = self.engine.db.submission_attempt(app['id'], self.profile.id)
        result = self.record(app['id'], submitted_again=False, submitted_at=attempt['created_at'])
        self.assertEqual(result['relation'], 'same_attempt')
        saved = self.engine.db.submission_attempt(app['id'], self.profile.id)
        self.assertEqual(saved['state'], 'CONFIRMED')
        self.assertTrue(json.loads(saved['receipt_json'])['receipt_id'])
        self.assertEqual(application_statistics(self.engine, self.profile.id)['all_time'], 1)

    def test_wrong_or_weak_evidence_is_refused(self):
        app_id, other = self.add('Greenhouse Co'), self.add('Ownsite')
        refused = [
            {'destination': 'https://job-boards.greenhouse.io/greenhouseco/jobs/1111111'},
            {'destination': self.url_of(other)},
            {'destination': 'https://www.linkedin.com/jobs/view/123456'},
            {'destination': 'http://www.ownsite.com/'},
            {'submitted_at': ago(days=-1)},
            {'submitted_at': '2026-12-01T10:00:00'},
            {'observed_at': ago(days=2)},
            {'evidence': 'Unfortunately we will not be moving forward with your application.'},
            {'evidence': 'ok'},
            {'kind': 'verified_email'},
        ]
        for changes in refused:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.record(app_id, **changes)
        self.assertEqual(self.table('confirmed_submissions'), [])

    def test_failure_midway_leaves_nothing(self):
        app_id = self.add()
        with self.engine.db.connect() as conn:
            conn.execute("CREATE TRIGGER fail BEFORE INSERT ON submission_receipts BEGIN SELECT RAISE(ABORT, 'x'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.record(app_id)
        for name in ('confirmed_submissions', 'submission_receipts', 'submission_history'):
            self.assertEqual(self.table(name), [])

    def test_add_application_never_duplicates_a_posting(self):
        first = self.add()
        again = receipts.add_application(self.engine, self.profile.id, company='Ownsite', title='Data Engineer',
                                         url=SITES['Ownsite'] + '/?utm_source=x')
        self.assertEqual((again['application_id'], again['created']), (first, False))
        with self.assertRaisesRegex(ValueError, 'already saved'):
            self.add('Ownsite', url='https://www.ownsite.com/careers/another')
        with self.assertRaisesRegex(ValueError, 'job board'):
            self.add('Ownsite', url='https://www.indeed.com/viewjob?jk=1', title='Other')

    def test_report_without_documents_then_authenticated_email(self):
        app_id = self.add('Ownsite')
        self.engine.db.report_manual_submission(app_id, self.profile.id, submitted_at=ago(hours=2))
        body = 'We received your application.\nEmployer: Ownsite\nPosition: Data Engineer'
        mail = emails.Mail([self.message(sender='ownsite.com', body=body)])
        counts = check_confirmations(self.engine, self.profile.id, mail)
        self.assertEqual((counts['confirmed'], counts['review']), (1, 0))
        row, = self.table('submission_receipts')
        self.assertEqual(row[3:5], ('verified_email', 'first_submission'))

    def test_lookalike_domain_is_not_trusted(self):
        app_id = self.add('Ownsite')
        self.engine.db.report_manual_submission(app_id, self.profile.id, submitted_at=ago(hours=2))
        body = 'We received your application.\nEmployer: Ownsite\nPosition: Data Engineer'
        for sender in ('ownsite.co', 'notownsite.com', 'ownsite.com.example.net'):
            counts = check_confirmations(self.engine, self.profile.id, emails.Mail([self.message(sender=sender, body=body)]))
            self.assertEqual(counts['confirmed'], 0, sender)

    def test_late_email_never_confirms_an_uncertain_attempt_by_itself(self):
        app = self.uncertain(days=20)
        attempts = self.table('supervised_submission_attempts')
        counts = check_confirmations(self.engine, self.profile.id, emails.Mail([self.message()]))
        self.assertEqual((counts['confirmed'], counts['review']), (0, 1))
        self.assertEqual(self.table('supervised_submission_attempts'), attempts)
        with self.engine.db.connect() as conn:
            note = json.loads(conn.execute('SELECT details_json FROM application_queue_notes').fetchone()[0])
        self.assertFalse(note['confirmation_review']['can_confirm'])

    def test_first_open_of_an_existing_database_backs_it_up(self):
        path = self.engine.db.path
        with self.engine.db.connect() as conn:
            conn.execute('DROP TABLE submission_receipts')
        Database(path, self.engine.workspace.environment).initialize()
        Database(path, self.engine.workspace.environment).initialize()
        backups = list(path.parent.glob(path.name + '.receipts-*.backup'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(self.table('submission_receipts'), [])

    def test_commands(self):
        ws = self.engine.workspace
        def run(*args):
            out, err = StringIO(), StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(['--home', str(ws.home), '--env', ws.environment, *args])
            return code, out.getvalue(), err.getvalue()
        code, out, err = run('add-application', '--company', 'Ownsite', '--title', 'Data Engineer', '--url', SITES['Ownsite'])
        self.assertEqual(code, 0, err)
        app_id = json.loads(out)['application_id']
        base = ['record-receipt', '--application', app_id, '--kind', 'email_seen', '--submitted-at', ago(hours=1),
                '--destination', SITES['Ownsite'], '--evidence', SEEN]
        self.assertIn('preview', json.loads(run(*base, '--preview')[1])['result'])
        self.assertEqual(json.loads(run(*base, '--confirm-user-reviewed')[1])['result'], 'confirmed')
        self.assertEqual(json.loads(run('applied-rows')[1])[0]['application_id'], app_id)


if __name__ == '__main__':
    unittest.main()
