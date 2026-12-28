"""The Home review inbox in a real browser, on made-up jobs in a throwaway workspace."""
import os
from pathlib import Path
import unittest

from ai_job_engine import review_answers
import test_dashboard
import test_engine as fixtures
import test_pipeline as base

WHY = 'Why does the mission of Harrowgate Grid resonate with you?'


class ReviewInboxTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp
    dashboard = test_dashboard.DashboardTests.dashboard
    add = base.PipelineTests.add
    confirm = base.PipelineTests.confirm

    def park(self, n, company, questions):
        url = f'https://job-boards.greenhouse.io/exampleco/jobs/90000{n:02}'
        job, _ = self.add(company=company, url=url)
        review_answers.add(self.engine, self.profile.id, {'form_url': url, 'job_id': job, 'questions': questions,
                                                          'form': 'open' if n in (1, 3, 4, 5) else 'none'})
        return job

    def test_answer_skip_revisit_and_refresh(self):
        from playwright.sync_api import sync_playwright, expect
        first = self.park(1, 'Harrowgate Grid', [
            {'id': 'why', 'kind': 'text', 'text': WHY, 'suggestion': 'A drafted answer about reliable grid data.'},
            {'id': 'office', 'kind': 'choice', 'text': 'Can you work in the office three days a week?',
             'options': ['Yes', 'No'], 'suggestion': 'Yes'}])
        self.park(2, 'Velloway Health', [{'id': 'video', 'kind': 'text', 'text': 'Link a one-minute video.',
                                          'needs_user': 'Only you can record it.'}])
        self.park(3, 'Brindle Rail', [{'id': 'send', 'kind': 'submit', 'text': 'Submit the application'}])
        saved = lambda job: review_answers._mine(review_answers._read(self.engine), self.profile.id)['jobs'][job]['answers']
        self.dashboard()
        with sync_playwright() as playwright:
            chrome = playwright.chromium.launch(channel='chrome', headless=True)
            page = chrome.new_page(viewport={'width': 1440, 'height': 920})
            page.goto(self.server.launch_url)
            inbox = page.locator('#review-inbox')
            box = inbox.locator('textarea')
            expect(inbox.locator('h3')).to_have_text('Needs your answer (3)')
            expect(box).to_have_value('A drafted answer about reliable grid data.')
            shots = os.environ.get('AIJE_DASHBOARD_TEST_SCREENSHOTS')
            for width, height in ((1440, 920), (960, 920)):
                page.set_viewport_size({'width': width, 'height': height})
                self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
                expect(box).to_be_visible()
                if shots:
                    page.screenshot(path=Path(shots) / f'inbox-{width}.png')
            page.set_viewport_size({'width': 1440, 'height': 920})
            # Skipping saves nothing; Previous comes back to it.
            inbox.get_by_role('button', name='Skip for now').click()
            expect(inbox.locator('.ib-q')).to_have_text('Can you work in the office three days a week?')
            self.assertEqual(saved(first), {})
            inbox.get_by_role('button', name='Previous').click()
            expect(inbox.locator('.ib-q')).to_have_text(WHY)
            # What is typed survives a reload and is not saved until the button is pressed.
            box.fill('My own words.')
            page.reload()
            expect(box).to_have_value('My own words.')
            self.assertEqual(saved(first), {})
            inbox.get_by_role('button', name='Save & continue').click()
            expect(inbox.locator('.ib-q')).to_have_text('Can you work in the office three days a week?')
            self.assertEqual(saved(first), {'why': 'My own words.'})
            inbox.get_by_role('button', name='Approve & continue').click()
            expect(inbox.locator('.ib-q')).to_have_text('Link a one-minute video.')
            expect(inbox.locator('h3')).to_have_text('Needs your answer (1)')
            self.assertEqual(saved(first), {'why': 'My own words.', 'office': 'Yes'})
            # The last answer queues the job for a worker by itself.
            self.assertIn(first, review_answers.wait(self.engine, self.profile.id, 0)['claimable'])
            expect(inbox.get_by_role('button', name='Save & continue')).to_be_disabled()
            expect(page.locator('#review-queue').get_by_text('Brindle Rail')).to_be_visible()
            chrome.close()

    def test_copy_for_ai_review_copies_text_and_changes_nothing(self):
        from playwright.sync_api import sync_playwright, expect
        self.park(1, 'Harrowgate Grid', [
            {'id': 'why', 'kind': 'text', 'text': WHY, 'suggestion': 'A drafted answer.\nSecond line.', 'char_limit': 600},
            {'id': 'own', 'kind': 'text', 'text': 'What did you like?', 'needs_user': 'Only you know.'}])
        state = lambda: review_answers._read(self.engine)
        before = state()
        self.dashboard()
        with sync_playwright() as playwright:
            chrome = playwright.chromium.launch(channel='chrome', headless=True)
            context = chrome.new_context(permissions=['clipboard-read', 'clipboard-write'])
            page = context.new_page()
            page.goto(self.server.launch_url)
            inbox = page.locator('#review-inbox')
            copy = inbox.get_by_role('button', name='Copy for AI Review')
            posts = []
            page.on('request', lambda request: request.method != 'GET' and posts.append(request.url))
            copy.click()
            expect(inbox.get_by_role('button', name='Copied')).to_be_visible()
            read = lambda: page.evaluate('navigator.clipboard.readText()').replace('\r\n', '\n')
            head = f'Company: Harrowgate Grid\n\nJob title: {self.title_of(1)}\n\nQuestion: {WHY}\n\nCharacter limit: 600\n\n'
            self.assertEqual(read(), head + 'Suggested answer:\nA drafted answer.\nSecond line.')
            # What is on screen is what gets copied, including an unsaved edit.
            inbox.locator('textarea').fill('My edit.')
            copy.click()
            expect(inbox.get_by_role('button', name='Copied')).to_be_visible()
            self.assertEqual(read(), head + 'Suggested answer:\nMy edit.')
            self.assertEqual(posts, [])
            self.assertEqual(state(), before)
            inbox.get_by_role('button', name='Skip for now').click()
            expect(inbox.locator('.ib-q')).to_have_text('What did you like?')
            expect(copy).to_have_count(0)
            chrome.close()

    def title_of(self, n):
        jobs = review_answers.queue(self.engine, self.profile.id)['jobs']
        return next(j['title'] for j in jobs if j['form_url'].endswith(f'90000{n:02}'))

    def test_finishes_one_open_application_before_the_next(self):
        from playwright.sync_api import sync_playwright, expect
        ask = lambda *names: [{'id': n, 'kind': 'text', 'text': n, 'suggestion': f'Draft for {n}'} for n in names]
        self.park(2, 'Aardvark Closed', ask('closed'))
        self.park(4, 'Birch Open', ask('birch one', 'birch two'))
        single = self.park(5, 'Cedar Open', ask('cedar'))
        self.dashboard()
        with sync_playwright() as playwright:
            chrome = playwright.chromium.launch(channel='chrome', headless=True)
            page = chrome.new_page(viewport={'width': 1440, 'height': 920})
            page.goto(self.server.launch_url)
            inbox = page.locator('#review-inbox')
            question = inbox.locator('.ib-q')
            approve = inbox.get_by_role('button', name='Approve & continue')
            expect(question).to_have_text('cedar')
            approve.click()
            expect(question).to_have_text('birch one')
            self.assertIn(single, review_answers.wait(self.engine, self.profile.id, 0)['claimable'])
            approve.click()
            expect(question).to_have_text('birch two')
            approve.click()
            expect(question).to_have_text('closed')
            chrome.close()
