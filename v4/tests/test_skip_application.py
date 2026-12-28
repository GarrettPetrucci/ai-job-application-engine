"""Skip application: drop a whole job from the inbox, safely, and bring it back."""
import unittest

from ai_job_engine import pipeline, review_answers
import test_dashboard
import test_engine as fixtures
import test_pipeline as base

ASK = [{'id': 'why', 'kind': 'text', 'text': 'Why us?'}, {'id': 'more', 'kind': 'text', 'text': 'What else?'}]


class SkipApplicationTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp
    dashboard = test_dashboard.DashboardTests.dashboard
    add = base.PipelineTests.add
    confirm = base.PipelineTests.confirm

    def park(self, n=1, company='Harrowgate Grid', questions=ASK, form='open'):
        url = f'https://job-boards.greenhouse.io/exampleco/jobs/90000{n:02}'
        job, app = self.add(company=company, url=url)
        review_answers.add(self.engine, self.profile.id, {'form_url': url, 'job_id': job, 'questions': questions,
                                                          'form': form, 'tab': 'Form', 'tab_id': f'tab-{n}'})
        return job, app

    def entry(self, job):
        return review_answers._read(self.engine)[self.profile.id]['jobs'][job]

    def view(self, job):
        return next(j for j in review_answers.queue(self.engine, self.profile.id)['jobs'] if j['job_id'] == job)

    def mark(self, job, what='skip_application'):
        return review_answers.mark(self.engine, self.profile.id, job, what)

    def wait(self):
        return review_answers.wait(self.engine, self.profile.id, 0)

    def test_drop_frees_the_slot_keeps_everything_and_restores(self):
        job, _ = self.park()
        review_answers.save(self.engine, self.profile.id, job, {'why': 'Grid data.'})
        self.assertEqual(review_answers.queue(self.engine, self.profile.id)['open_forms'], 1)
        self.mark(job)
        view = self.view(job)
        self.assertEqual((view['section'], view['status'], view['not_pursuing']), ('done', 'Not pursuing', True))
        self.assertEqual(review_answers.queue(self.engine, self.profile.id)['open_forms'], 0)
        self.assertEqual(self.entry(job)['answers'], {'why': 'Grid data.'})
        result = self.wait()
        self.assertEqual([c['tab_id'] for c in result['close']], ['tab-1'])
        self.assertEqual((result['claimable'], result['draft'], result['review']), ([], [], []))
        self.assertIsNone(review_answers.claim(self.engine, self.profile.id, 'w', job)['job'])
        for attempt in (lambda: review_answers.save(self.engine, self.profile.id, job, {'more': 'x'}),
                        lambda: review_answers.add(self.engine, self.profile.id, {
                            'job_id': job, 'form_url': view['form_url'], 'questions': ASK}),
                        lambda: pipeline.record(self.engine, self.profile.id, job, 'autofill', 'started')):
            with self.assertRaises(ValueError):
                attempt()
        # Only the user can bring it back.
        with self.assertRaises(ValueError):
            pipeline.record(self.engine, self.profile.id, job, 'fit', 'reopened', reason='no', actor='claude')
        self.mark(job, 'restore')
        self.assertEqual(self.view(job)['section'], 'questions')
        self.assertEqual(self.entry(job)['answers'], {'why': 'Grid data.'})
        pipeline.record(self.engine, self.profile.id, job, 'autofill', 'started')

    def test_a_quick_restore_still_closes_the_tab_and_keeps_a_block(self):
        job, _ = self.park(form='none')
        review_answers.save(self.engine, self.profile.id, job, {'why': 'a', 'more': 'b'})
        review_answers.claim(self.engine, self.profile.id, 'worker-1', job)
        review_answers.release(self.engine, self.profile.id, job, 'worker-1', 'blocked', note='Sign-in required.')
        opened, _ = self.park(2, 'Velloway Health')
        for each in (job, opened):
            self.mark(each)
            self.mark(each, 'restore')
        self.assertEqual([c['tab_id'] for c in self.wait()['close']], ['tab-2'])
        self.assertIsNone(review_answers.claim(self.engine, self.profile.id, 'w', job)['job'])

    def test_a_worker_on_the_form_keeps_its_slot_until_it_lets_go(self):
        job, _ = self.park(form='none')
        review_answers.save(self.engine, self.profile.id, job, {'why': 'a', 'more': 'b'})
        review_answers.claim(self.engine, self.profile.id, 'worker-1', job)
        self.assertEqual(self.mark(job)['worker'], 'worker-1')
        self.assertTrue(self.view(job)['stopping'])
        self.assertEqual(review_answers.queue(self.engine, self.profile.id)['open_forms'], 1)
        self.assertEqual([s['worker'] for s in self.wait()['stop']], ['worker-1'])
        self.assertEqual(self.wait()['stop'], [])
        with self.assertRaises(ValueError):
            review_answers.renew(self.engine, self.profile.id, job, 'worker-1')
        with self.assertRaises(ValueError):
            review_answers.checked(self.engine, self.profile.id, job, True)
        with self.assertRaises(ValueError):
            self.mark(job, 'restore')
        with self.assertRaises(ValueError):
            review_answers.release(self.engine, self.profile.id, job, 'worker-2', 'none')
        done = review_answers.release(self.engine, self.profile.id, job, 'worker-1', 'open', tab_id='tab-9')
        self.assertEqual(done['result'], 'not pursuing')
        self.assertEqual(review_answers.queue(self.engine, self.profile.id)['open_forms'], 0)
        self.assertEqual([c['tab_id'] for c in self.wait()['close']], ['tab-9'])
        self.mark(job, 'restore')

    def test_a_submitted_application_is_never_cancelled(self):
        reported, _ = self.park(1)
        self.mark(reported, 'submitted')
        applied, app = self.park(2, 'Velloway Health')
        self.confirm(app, url=self.view(applied)['form_url'])
        for job in (reported, applied):
            with self.assertRaises(ValueError):
                self.mark(job)
            self.assertFalse(self.view(job)['not_pursuing'])
        # A submission that lands after the drop still wins.
        late, app = self.park(3, 'Brindle Rail')
        self.mark(late)
        self.confirm(app, url=self.view(late)['form_url'])
        self.assertEqual(self.view(late)['status'], 'Already submitted')
        self.assertFalse(self.view(late)['not_pursuing'])
        with self.assertRaises(ValueError):
            self.mark(late, 'restore')

    def test_restore_keeps_other_holds_and_only_undoes_the_button(self):
        job, _ = self.park()
        pipeline.record(self.engine, self.profile.id, job, 'verify', 'blocked', reason='No AI applications.')
        self.mark(job)
        self.mark(job, 'restore')
        with self.assertRaises(ValueError) as refused:
            pipeline.record(self.engine, self.profile.id, job, 'autofill', 'started')
        self.assertIn('No AI applications', str(refused.exception))
        other, _ = self.park(2, 'Velloway Health')
        pipeline.record(self.engine, self.profile.id, other, 'fit', 'skipped', reason='Location excluded.')
        self.assertFalse(self.view(other)['not_pursuing'])
        with self.assertRaises(ValueError):
            self.mark(other, 'restore')

    def test_a_passed_duplicate_check_does_not_outlive_the_skip_on_a_copy(self):
        url = 'https://job-boards.greenhouse.io/exampleco/jobs/9000001'
        first, _ = self.park()
        second, _ = self.add(company='Harrowgate Grid', url=url + '?gh_src=x')
        copies = next(g for g in review_answers._groups(self.engine, self.profile.id) if first in g)
        self.assertIn(second, copies)
        pipeline.record(self.engine, self.profile.id, second, 'duplicate_check', 'passed')
        self.mark(first)
        with self.assertRaises(ValueError):
            pipeline.record(self.engine, self.profile.id, second, 'duplicate_check', 'passed')

    def test_a_copy_reported_submitted_blocks_the_skip(self):
        first, _ = self.park()
        second, _ = self.add(
            company='Harrowgate Grid', url='https://job-boards.greenhouse.io/exampleco/jobs/9000001?gh_src=x')
        review_answers.add(self.engine, self.profile.id, {'job_id': second, 'questions': ASK,
            'form_url': 'https://job-boards.greenhouse.io/exampleco/jobs/9000001'})
        self.mark(first, 'submitted')
        with self.assertRaises(ValueError):
            self.mark(second)

    def test_button_drops_the_job_and_restore_returns_it(self):
        from playwright.sync_api import sync_playwright, expect
        first, _ = self.park(1)
        self.park(2, 'Velloway Health', form='none')
        self.dashboard()
        with sync_playwright() as playwright:
            chrome = playwright.chromium.launch(channel='chrome', headless=True)
            page = chrome.new_page(viewport={'width': 1440, 'height': 920})
            page.goto(self.server.launch_url)
            inbox, queue = page.locator('#review-inbox'), page.locator('#review-queue')
            expect(inbox.locator('h3')).to_have_text('Needs your answer (4)')
            page.once('dialog', lambda d: d.dismiss())
            inbox.get_by_role('button', name='Skip application').click()
            expect(inbox.locator('h3')).to_have_text('Needs your answer (4)')
            page.once('dialog', lambda d: d.accept())
            inbox.get_by_role('button', name='Skip application').click()
            expect(inbox.locator('h3')).to_have_text('Needs your answer (2)')
            expect(inbox.locator('.ib-who')).to_contain_text('Velloway Health')
            expect(queue.get_by_text('Not pursuing (1)')).to_be_visible()
            queue.get_by_role('button', name='Restore').click()
            expect(inbox.locator('h3')).to_have_text('Needs your answer (4)')
            expect(queue.get_by_text('Not pursuing (1)')).to_have_count(0)
            chrome.close()
