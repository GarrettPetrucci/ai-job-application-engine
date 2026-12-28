"""The answer queue: answers persist per job, consent stays on the employer form, submitted jobs lock."""
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest import mock

from ai_job_engine import pipeline, review_answers, terminal
import test_dashboard
import test_engine as fixtures
import test_pipeline as base

URL = 'https://job-boards.greenhouse.io/exampleco/jobs/8000001'
QUESTIONS = [{'id': 'why', 'text': 'Why here?', 'kind': 'text', 'suggestion': 'Because.'},
             {'id': 'nda', 'text': 'Bound by an NDA?', 'kind': 'choice', 'options': ['Yes', 'No']},
             {'id': 'ok', 'text': 'I agree', 'kind': 'employer'}]


class ReviewAnswerTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp
    add = base.PipelineTests.add
    confirm = base.PipelineTests.confirm

    def park(self, url=URL, company='Company A'):
        job, app = self.add(company=company, url=url)
        review_answers.add(self.engine, self.profile.id, {'form_url': url, 'job_id': job, 'questions': QUESTIONS})
        return job, app

    def only(self):
        return review_answers.queue(self.engine, self.profile.id)['jobs'][0]

    def test_a_disposable_job_goes_from_question_to_receipt(self):
        job, app = self.park()
        self.assertEqual((self.only()['section'], self.only()['status']), ('questions', 'Needs 2 answers'))
        self.assertIsNone(review_answers.claim(self.engine, self.profile.id, 'Agent 1')['job'])
        review_answers.save(self.engine, self.profile.id, job, {'why': 'Mine', 'nda': 'No'}, ['nda'])
        self.assertEqual(self.only()['section'], 'ready')
        self.assertEqual(review_answers.wait(self.engine, self.profile.id, 0)['claimable'], [job])
        # That watcher handed the work over and exited: it no longer counts as watching.
        self.assertFalse(review_answers.queue(self.engine, self.profile.id)['claude_watching'])
        taken = review_answers.claim(self.engine, self.profile.id, 'Agent 1')['job']
        self.assertEqual(([q['answer'] for q in taken['questions']], taken['section']), (['Mine', 'No', ''], 'working'))
        self.assertIsNone(review_answers.claim(self.engine, self.profile.id, 'Agent 2')['job'])
        with self.assertRaises(ValueError):
            review_answers.release(self.engine, self.profile.id, job, 'Agent 2', 'open')
        review_answers.release(self.engine, self.profile.id, job, 'Agent 1', 'open', tab='Job Application for X')
        self.assertEqual((self.only()['section'], self.only()['tab']), ('manual', 'Job Application for X'))
        self.confirm(app, url=URL)
        self.assertEqual(self.only()['section'], 'done')

    def test_a_failed_form_keeps_the_answers_and_is_queued_again(self):
        job, _ = self.park()
        review_answers.save(self.engine, self.profile.id, job, {'why': 'Mine', 'nda': 'No'})
        review_answers.claim(self.engine, self.profile.id, 'Agent 1')
        review_answers.release(self.engine, self.profile.id, job, 'Agent 1', 'none', note='Form closed')
        self.assertEqual((self.only()['section'], self.only()['questions'][0]['answer']), ('ready', 'Mine'))
        # Parking it again keeps answers; only the approved one is offered to another job.
        review_answers.add(self.engine, self.profile.id, {'form_url': URL, 'job_id': job, 'questions': QUESTIONS})
        review_answers.save(self.engine, self.profile.id, job, {}, ['nda'])
        other, _ = self.add(company='Company B', url=URL.replace('001', '002'))
        review_answers.add(self.engine, self.profile.id, {'form_url': URL.replace('001', '002'), 'job_id': other,
                                                          'questions': QUESTIONS})
        second = next(j for j in review_answers.queue(self.engine, self.profile.id)['jobs'] if j['job_id'] == other)
        self.assertEqual([q['approved'] for q in second['questions']], ['', 'No', ''])
        self.assertEqual(second['section'], 'questions')

    def test_no_new_form_past_the_open_form_limit(self):
        for n in range(review_answers.OPEN_FORM_LIMIT):
            url = URL.replace('8000001', f'800010{n}')
            job, _ = self.add(company=f'Open {n}', url=url)
            review_answers.add(self.engine, self.profile.id, {'form_url': url, 'job_id': job, 'questions':
                                                              [{'text': 'Submit', 'kind': 'submit'}]})
        job, _ = self.park()
        review_answers.save(self.engine, self.profile.id, job, {'why': 'Mine', 'nda': 'No'})
        result = review_answers.claim(self.engine, self.profile.id, 'Agent 1')
        self.assertEqual((result['job'], result['ready']), (None, 1))

    def test_answered_jobs_go_first_and_a_partial_form_is_not_ready_to_submit(self):
        other, _ = self.add(company='Consent only', url=URL.replace('001', '002'))
        review_answers.add(self.engine, self.profile.id, {'form_url': URL.replace('001', '002'), 'job_id': other,
                                                          'questions': [QUESTIONS[2]]})
        job, _ = self.park()
        review_answers.save(self.engine, self.profile.id, job, {'why': 'Mine', 'nda': 'No'})
        self.assertEqual(review_answers.claim(self.engine, self.profile.id, 'Agent 1')['job']['job_id'], job)
        review_answers.release(self.engine, self.profile.id, job, 'Agent 1', 'partial')
        mine = next(j for j in review_answers.queue(self.engine, self.profile.id)['jobs'] if j['job_id'] == job)
        self.assertEqual((mine['section'], mine['form']), ('ready', 'open'))

    def test_the_airport_and_open_application_follow_the_real_form(self):
        job, _ = self.park()
        desk = lambda: [(t['desk'], t['step']) for t in terminal.terminal(self.engine, self.profile.id)['floor']
                        if t['job_id'] == job]
        self.assertEqual(desk(), [(4, 'Waiting for your answers')])
        with self.assertRaises(ValueError):
            review_answers.mark(self.engine, self.profile.id, job, 'show')
        review_answers.save(self.engine, self.profile.id, job, {'why': 'Mine', 'nda': 'No'})
        self.assertEqual(desk(), [(4, 'Queued to fill')])
        review_answers.claim(self.engine, self.profile.id, 'Agent 1')
        review_answers.release(self.engine, self.profile.id, job, 'Agent 1', 'open', tab='Form', tab_id='tab-7')
        self.assertEqual(desk(), [(5, 'Ready for you to review and submit')])
        review_answers.mark(self.engine, self.profile.id, job, 'show')
        woken = review_answers.wait(self.engine, self.profile.id, 0)
        self.assertEqual([s['tab_id'] for s in woken['show']], ['tab-7'])
        self.assertEqual(review_answers.wait(self.engine, self.profile.id, 0)['show'], [])
        review_answers.mark(self.engine, self.profile.id, job, 'submitted')
        self.assertEqual(desk(), [])  # sent: off the floor, listed apart
        self.assertEqual([c['job_id'] for c in review_answers.wait(self.engine, self.profile.id, 0)['confirm']], [job])
        self.assertEqual(review_answers.wait(self.engine, self.profile.id, 0)['confirm'], [])

    def test_a_blocked_form_is_not_retried_until_an_answer_changes(self):
        job, _ = self.park()
        review_answers.save(self.engine, self.profile.id, job, {'why': 'Mine', 'nda': 'No'})
        review_answers.claim(self.engine, self.profile.id, 'Agent 1')
        review_answers.release(self.engine, self.profile.id, job, 'Agent 1', 'blocked', note='Login needed')
        self.assertEqual((self.only()['section'], self.only()['status']), ('manual', 'Blocked: see the note'))
        self.assertIsNone(review_answers.claim(self.engine, self.profile.id, 'Agent 1')['job'])
        review_answers.save(self.engine, self.profile.id, job, {'why': 'New'})
        self.assertEqual(self.only()['section'], 'ready')

    def test_consent_and_unlisted_options_are_refused(self):
        job, _ = self.park()
        for bad in ({'ok': 'I agree'}, {'nda': 'Maybe'}, {'unknown': 'x'}):
            with self.assertRaises(ValueError):
                review_answers.save(self.engine, self.profile.id, job, bad)

    def queued(self, n):
        url = URL.replace('8000001', f'800030{n}')
        job, app = self.add(company=f'Queued {n}', url=url)
        review_answers.add(self.engine, self.profile.id, {'form_url': url, 'job_id': job, 'queued': True})
        return job, app

    def stored(self, job):
        return review_answers._mine(review_answers._read(self.engine), self.profile.id)['jobs'][job]

    def age(self, job, key):
        data = review_answers._read(self.engine)
        review_answers._mine(data, self.profile.id)['jobs'][job][key]['at'] = '2000-01-01T00:00:00+00:00'
        review_answers._write(self.engine, data)

    def test_dispatch_hands_out_two_jobs_once_answered_first(self):
        jobs = [self.queued(n)[0] for n in range(3)]
        answered, _ = self.park()
        review_answers.save(self.engine, self.profile.id, answered, {'why': 'Mine', 'nda': 'No'})
        first = review_answers.dispatch(self.engine, self.profile.id)['fill']
        self.assertEqual([(f['worker'][:8], f['job_id']) for f in first], [('worker-1', answered), ('worker-2', jobs[0])])
        self.assertEqual(review_answers.dispatch(self.engine, self.profile.id)['fill'], [])
        self.assertIsNone(review_answers.claim(self.engine, self.profile.id, 'third')['job'])
        review_answers.release(self.engine, self.profile.id, answered, first[0]['worker'], 'open')
        self.assertEqual([f['job_id'] for f in review_answers.dispatch(self.engine, self.profile.id)['fill']], [jobs[1]])

    def test_a_lapsed_claim_is_recovered_first(self):
        jobs = [self.queued(n)[0] for n in range(3)]
        review_answers.claim(self.engine, self.profile.id, 'worker-1', jobs[2])
        self.age(jobs[2], 'claim')
        taken = review_answers.dispatch(self.engine, self.profile.id)['fill']
        self.assertEqual((taken[0]['job_id'], taken[0]['recovered']), (jobs[2], True))

    def test_drafts_are_asked_once_and_retried_only_if_nothing_came_back(self):
        job, _ = self.park()
        self.assertEqual(review_answers.wait(self.engine, self.profile.id, 0)['draft'], [job])
        asked = review_answers.dispatch(self.engine, self.profile.id)['draft']
        self.assertEqual([q['id'] for q in asked[0]['questions']], ['nda'])
        self.assertEqual(review_answers.dispatch(self.engine, self.profile.id)['draft'], [])
        self.assertEqual(review_answers.wait(self.engine, self.profile.id, 0)['draft'], [])

    def test_a_filled_form_is_reviewed_once_and_a_failed_one_is_refilled(self):
        job, _ = self.queued(1)
        worker = review_answers.dispatch(self.engine, self.profile.id)['fill'][0]['worker']
        review_answers.release(self.engine, self.profile.id, job, worker, 'open')
        self.assertEqual([r['job_id'] for r in review_answers.dispatch(self.engine, self.profile.id)['review']], [job])
        self.assertEqual(review_answers.dispatch(self.engine, self.profile.id)['review'], [])
        review_answers.checked(self.engine, self.profile.id, job, False, 'Wrong resume')
        again = review_answers.dispatch(self.engine, self.profile.id)['fill']
        self.assertEqual((again[0]['job_id'], again[0]['recovered']), (job, True))
        review_answers.release(self.engine, self.profile.id, job, again[0]['worker'], 'open')
        review_answers.checked(self.engine, self.profile.id, job, True)
        self.assertTrue(self.stored(job)['reviewed_at'])
        self.assertEqual(review_answers.dispatch(self.engine, self.profile.id)['review'], [])

    def test_a_stale_worker_cannot_release_its_successor_and_a_renewed_claim_stays(self):
        job, _ = self.queued(1)
        old = review_answers.dispatch(self.engine, self.profile.id)['fill'][0]['worker']
        review_answers.renew(self.engine, self.profile.id, job, old)
        self.assertEqual(review_answers.dispatch(self.engine, self.profile.id)['fill'], [])
        self.age(job, 'claim')
        new = review_answers.dispatch(self.engine, self.profile.id)['fill'][0]['worker']
        self.assertNotEqual(old, new)
        with self.assertRaises(ValueError):
            review_answers.release(self.engine, self.profile.id, job, old, 'open')

    def test_queuing_again_or_resaving_keeps_work_in_hand(self):
        job, _ = self.park()
        review_answers.save(self.engine, self.profile.id, job, {'why': 'Mine', 'nda': 'No'})
        review_answers.claim(self.engine, self.profile.id, 'a')
        again = review_answers.add(self.engine, self.profile.id, {'form_url': URL, 'job_id': job, 'queued': True})
        self.assertEqual((again['result'], self.only()['section'], self.only()['questions'][0]['answer']),
                         ('already queued', 'working', 'Mine'))
        review_answers.release(self.engine, self.profile.id, job, 'a', 'partial')
        review_answers.add(self.engine, self.profile.id, {'form_url': URL, 'job_id': job, 'questions': QUESTIONS})
        self.assertEqual(self.only()['form'], 'open')

    def test_an_answer_changed_while_filling_is_filled_again(self):
        job, _ = self.park()
        review_answers.save(self.engine, self.profile.id, job, {'why': 'Mine', 'nda': 'No'})
        review_answers.claim(self.engine, self.profile.id, 'a')
        review_answers.save(self.engine, self.profile.id, job, {'why': 'Changed'})
        review_answers.release(self.engine, self.profile.id, job, 'a', 'open')
        self.assertEqual(self.only()['section'], 'ready')

    def test_a_copy_of_a_reported_submission_is_not_claimed(self):
        first, _ = self.queued(1)
        second, _ = self.queued(2)
        pipeline.link(self.engine, self.profile.id, second, first, 'user_confirmed', {})
        review_answers.mark(self.engine, self.profile.id, first, 'submitted')
        self.assertIsNone(review_answers.claim(self.engine, self.profile.id, 'a')['job'])

    def test_a_submitted_job_locks(self):
        job, app = self.park()
        self.confirm(app, url=URL)
        self.assertEqual((self.only()['locked'], self.only()['status']), (True, 'Already submitted'))
        for call in (lambda: review_answers.save(self.engine, self.profile.id, job, {'why': 'x'}),
                     lambda: review_answers.release(self.engine, self.profile.id, job, 'Agent 1', 'open')):
            with self.assertRaises(ValueError):
                call()

    def test_reporting_a_submission_locks_without_a_receipt(self):
        job, _ = self.park()
        review_answers.mark(self.engine, self.profile.id, job, 'submitted')
        self.assertTrue(self.only()['locked'])
        self.assertIsNone(review_answers.claim(self.engine, self.profile.id, 'Agent 1')['job'])

    def test_unreadable_file_is_left_alone(self):
        path = self.engine.workspace.path(review_answers.ANSWERS_FILE)
        path.write_text('{broken', encoding='utf-8')
        with self.assertRaises(ValueError):
            review_answers.queue(self.engine, self.profile.id)
        self.assertEqual(path.read_text(encoding='utf-8'), '{broken')


class ReviewRecoveryTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp
    add = base.PipelineTests.add
    confirm = base.PipelineTests.confirm
    park = ReviewAnswerTests.park

    def answered(self, number):
        job, app = self.park(url=URL.replace('001', f'{number:03}'), company=f'Company {number}')
        review_answers.save(self.engine, self.profile.id, job, {'why': 'Mine', 'nda': 'No'})
        return job

    def view(self, job):
        return next(j for j in review_answers.queue(self.engine, self.profile.id)['jobs'] if j['job_id'] == job)

    def fill_all_slots(self):
        jobs = [self.answered(n) for n in range(1, review_answers.OPEN_FORM_LIMIT + 2)]
        for _ in jobs[:-1]:
            taken = review_answers.claim(self.engine, self.profile.id, 'lead')['job']['job_id']
            review_answers.release(self.engine, self.profile.id, taken, 'lead', 'open', tab='Form', tab_id='t')
        return jobs, next(j for j in jobs if self.view(j)['section'] == 'ready')

    def test_a_full_queue_says_why_and_a_freed_slot_dispatches(self):
        jobs, last = self.fill_all_slots()
        self.assertIn('Waiting for a free form slot: 5 of 5', self.view(last)['status'])
        self.assertEqual(review_answers.wait(self.engine, self.profile.id, 0)['claimable'], [])
        review_answers.mark(self.engine, self.profile.id, next(j for j in jobs if j != last), 'submitted')
        self.assertEqual(review_answers.wait(self.engine, self.profile.id, 0)['claimable'], [last])
        self.assertEqual(self.view(last)['status'], 'Waiting for Claude')
        self.assertTrue(self.view(last)['progress_at'])

    def test_an_abandoned_claim_expires_and_answers_survive(self):
        job = self.answered(1)
        self.assertEqual(self.view(job)['status'], 'Waiting for Claude')
        review_answers.claim(self.engine, self.profile.id, 'gone')
        self.assertIn('In progress: gone', self.view(job)['status'])
        later = pipeline._now() + review_answers.CLAIM_FOR
        with mock.patch.object(pipeline, '_now', lambda: later):
            taken = review_answers.claim(self.engine, self.profile.id, 'new')['job']
        self.assertEqual((taken['job_id'], taken['questions'][0]['answer']), (job, 'Mine'))

    def test_workers_running_together_never_share_a_job(self):
        jobs = {self.answered(n) for n in (1, 2, 3)}
        with ThreadPoolExecutor(6) as pool:
            taken = list(pool.map(lambda n: review_answers.claim(self.engine, self.profile.id, f'w{n}')['job'], range(6)))
        ids = [t['job_id'] for t in taken if t]
        self.assertEqual((len(set(ids)), len(ids)), (review_answers.WORKER_LIMIT, review_answers.WORKER_LIMIT))
        self.assertLessEqual(set(ids), jobs)

    def test_rechecking_an_open_form_keeps_its_tab(self):
        job = self.answered(1)
        review_answers.claim(self.engine, self.profile.id, 'lead')
        review_answers.release(self.engine, self.profile.id, job, 'lead', 'open', tab='Form', tab_id='t1')
        review_answers.release(self.engine, self.profile.id, job, 'lead', 'open')
        self.assertEqual((self.view(job)['tab'], bool(self.view(job)['checked_at'])), ('Form', True))


class ReviewRouteTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp
    dashboard = test_dashboard.DashboardTests.dashboard
    call = test_dashboard.DashboardTests.call

    def test_queue_needs_the_token(self):
        self.dashboard(legacy_preparation=None)
        self.assertEqual(self.call('/api/review-queue')[1]['jobs'], [])
        self.assertEqual(self.call('/api/review-queue', token=False)[0], 401)


if __name__ == '__main__':
    unittest.main()


class SkippedJobTests(unittest.TestCase):
    def test_a_skipped_job_is_locked_and_never_claimed(self):
        self.assertEqual(review_answers._section({'reported_submitted_at': '', 'questions': [], 'answers': {}}, 'skipped'), 'done')
        self.assertEqual(review_answers._claimable(
            {'a': {'reported_submitted_at': '', 'questions': [], 'answers': {}}}, {'a': 'skipped'}), [])
