"""An employer email confirms a form filled from the review queue, once."""
import unittest

from ai_job_engine import cli, review_answers
from ai_job_engine.email_confirmation import check_confirmations
import test_email_confirmation as mail
import test_engine as fixtures
import test_pipeline as base


class QueueReceiptTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp
    add = base.PipelineTests.add
    message = mail.ConfirmationEmailTests.message

    def park(self, n=1, title='Data Engineer'):
        url = f'https://job-boards.greenhouse.io/exampleco/jobs/90000{n:02}'
        job, _ = self.add(company='Example Employer', title=title, url=url)
        review_answers.add(self.engine, self.profile.id, {
            'form_url': url, 'job_id': job, 'form': 'open', 'tab_id': f'tab-{n}',
            'questions': [{'id': 's', 'kind': 'submit', 'text': 'Submit'}]})
        return job

    def receipt(self, title='Data Engineer', identity='<one@example.test>'):
        message = self.message(body=f'We received your application.\nEmployer: Example Employer\nPosition: {title}')
        message['id'] = identity
        for header in message['payload']['headers']:
            if header['name'] == 'Message-ID':
                header['value'] = identity
        return message

    def check(self, *messages, engine=None):
        return check_confirmations(engine or self.engine, self.profile.id, mail.Mail(list(messages)))['confirmed']

    def queue(self):
        return review_answers.queue(self.engine, self.profile.id)

    def rows(self, table):
        with self.engine.db.connect() as conn:
            return conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]

    def test_a_reported_submission_is_listed_apart_until_its_email_arrives(self):
        job = self.park()
        review_answers.mark(self.engine, self.profile.id, job, 'submitted')
        self.assertTrue(self.queue()['jobs'][0]['no_receipt'])
        review_answers.mark(self.engine, self.profile.id, job, 'archive')
        view = self.queue()['jobs'][0]
        self.assertEqual((view['archived'], view['locked']), (True, True))
        self.check(self.receipt())
        self.assertFalse(self.queue()['jobs'][0]['no_receipt'])

    def test_receipt_releases_the_slot_once_across_duplicates_and_restarts(self):
        job = self.park()
        self.assertEqual(self.queue()['open_forms'], 1)
        self.assertEqual(self.check(self.receipt(), self.receipt(identity='<two@example.test>')), 1)
        self.assertEqual(self.queue()['open_forms'], 0)
        view = next(j for j in self.queue()['jobs'] if j['job_id'] == job)
        self.assertEqual((view['section'], view['status']), ('done', 'Already submitted'))
        restarted = cli.Engine(self.engine.workspace)
        self.assertEqual(self.check(self.receipt(), engine=restarted), 0)
        self.assertEqual((self.rows('confirmed_submissions'), self.rows('submission_receipts')), (1, 1))
        closed = review_answers.wait(self.engine, self.profile.id, 0)['close']
        self.assertEqual([c['tab_id'] for c in closed], ['tab-1'])
        self.assertEqual(review_answers.wait(self.engine, self.profile.id, 0)['close'], [])

    def test_wording_from_real_receipts(self):
        first, second = self.park(1), self.park(2, 'Senior Analytics Engineer')
        for job, body, identity in (
                (first, 'Thanks for applying to the Data Engineer role at Example Employer . We will review it.', '<a@x.test>'),
                (second, 'Thank you for your interest in joining our team at Example Employer. We are excited to receive '
                         'your application for the Senior Analytics Engineer role. Our team reviews each one.', '<b@x.test>')):
            message = self.message(body=body, subject='Thank you for applying')
            message['id'] = identity
            for header in message['payload']['headers']:
                if header['name'] == 'Message-ID':
                    header['value'] = identity
            self.assertEqual(self.check(message), 1, body)

    def test_a_subdomain_signature_needs_dmarc(self):
        from ai_job_engine.email_confirmation import _authentication_evidence as evidence
        result = lambda text: evidence({'authentication-results': ['mx.google.com; ' + text]}, 'block.example')
        signed = 'dkim=pass header.i=@gh-mail.block.example; '
        self.assertEqual(result(signed + 'dmarc=pass header.from=block.example'), 'aligned')
        self.assertNotEqual(result(signed), 'aligned')
        self.assertNotEqual(result(signed + 'dmarc=fail header.from=block.example'), 'aligned')
        self.assertNotEqual(result('dkim=pass header.i=@evilblock.example; dmarc=pass header.from=block.example'), 'aligned')

    def test_the_employers_own_domain_counts_but_no_other(self):
        self.park()
        body = 'We received your application for the Data Engineer role at Example Employer.'
        for lookalike in ('mailer.test', 'exampleemployer.hiring-portal.com', 'exampleemployer.attacker.com'):
            self.assertEqual(self.check(self.message(body=body, sender=lookalike)), 0, lookalike)
        self.assertEqual(self.check(self.message(body=body, sender='exampleemployer.com')), 1)

    def test_a_search_too_broad_to_read_does_not_stop_the_check(self):
        from ai_job_engine.gmail import GmailError
        self.park()
        receipt, asked = self.receipt(), []

        class Box:
            provider = 'gmail'
            deferred_search_windows = scans = 0

            def begin_scan(self):
                self.scans += 1  # the older search that ran first had already skipped three windows
                self.deferred_search_windows = 3 if self.scans == 1 else 0

            def confirmations_for(self, batch, recipient, *, since=None):
                asked.append(since)
                if since is None:
                    raise GmailError('Too many verification candidates. Needs Attention.')
                return [receipt]

        box = Box()
        result = check_confirmations(self.engine, self.profile.id, box)
        self.assertEqual(result['confirmed'], 1)
        self.assertIsNotNone(asked[-1])
        self.assertEqual(box.deferred_search_windows, 3)

    def test_a_similar_title_or_a_doubtful_email_confirms_nothing(self):
        self.park()
        self.assertEqual(self.check(self.receipt('Senior Data Engineer')), 0)
        self.assertEqual(self.check(self.message(authentication=False, sender='example.test')), 0)
        self.assertEqual(self.rows('confirmed_submissions'), 0)

    def test_two_openings_with_one_title_are_left_to_the_user(self):
        self.park(1)
        self.park(2)
        self.assertEqual(self.check(self.receipt()), 0)

    def test_one_email_never_confirms_a_second_opening(self):
        self.park(1)
        self.assertEqual(self.check(self.receipt()), 1)
        self.park(2)
        self.assertEqual(self.check(self.receipt()), 0)

    def test_one_employer_with_too_much_mail_does_not_stop_the_check(self):
        from datetime import datetime, timedelta, timezone
        from ai_job_engine.email_confirmation import GmailConfirmationMailbox
        from ai_job_engine.gmail import GmailError

        class Client:
            def status(self):
                return {'connected': True, 'email': 'a@example.com'}

            def messages(self, query, seen=None):
                after = int(query.split('after:')[1].split()[0])
                if datetime.now(timezone.utc).timestamp() - after > 3 * 86400:
                    raise GmailError('Too many verification candidates. Needs Attention.')
                return [{'id': 'recent'}]

        box = GmailConfirmationMailbox(Client())
        box.begin_scan()
        app = {'company': 'Exampleco', 'title': 'Data Engineer'}
        saved = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        report = {'destination': 'https://example.com/jobs/1', 'earliest_at': saved, 'reported_at': None,
                  'submitted_at': None}
        self.assertEqual(box.confirmations_for([(app, report)], 'a@example.com'), [{'id': 'recent'}])
        self.assertEqual(box.deferred_search_windows, 1)

