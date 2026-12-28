"""The terminal view: flights of ten confirmations, desks that only report recorded work, and no record changes."""
import json
import unittest
import urllib.request

from ai_job_engine import terminal
import test_dashboard
import test_engine as fixtures
import test_pipeline as base


class TerminalTests(unittest.TestCase):
    def setUp(self):
        fixtures.EngineTests.setUp(self)
        self.start_counting()

    def start_counting(self):
        terminal.terminal(self.engine, self.profile.id)

    add = base.PipelineTests.add
    step = base.PipelineTests.step
    confirm = base.PipelineTests.confirm
    made = 0

    def job(self):
        self.made += 1
        url = f'https://job-boards.greenhouse.io/exampleco/jobs/{8000000 + self.made}'
        job, app = self.add(company=f'Company {self.made}', url=url)
        return job, app, url

    def confirmed(self, count):
        for _ in range(count):
            _, app, url = self.job()
            self.confirm(app, url=url)

    def view(self):
        return terminal.terminal(self.engine, self.profile.id)

    def flights(self):
        flights = self.view()['flights']
        return flights['number'], len(flights['waiting']), [len(f['passengers']) for f in flights['departed']]

    def test_fourteen_wait_fifteen_depart_and_nobody_boards_twice(self):
        self.confirmed(14)
        self.assertEqual(self.flights(), (1, 14, []))
        self.confirmed(1)
        self.assertEqual(self.flights(), (2, 0, [15]))
        saved = self.engine.workspace.path(terminal.FLIGHTS_FILE).read_bytes()
        self.assertEqual(self.flights(), (2, 0, [15]))
        self.assertEqual(self.engine.workspace.path(terminal.FLIGHTS_FILE).read_bytes(), saved)
        self.confirmed(16)
        self.assertEqual(self.flights(), (3, 1, [15, 15]))
        view = self.view()
        ids = [p['id'] for f in view['flights']['departed'] for p in f['passengers']] + [p['id'] for p in view['flights']['waiting']]
        self.assertEqual((len(ids), len(set(ids)), view['metrics']['confirmed_total']), (31, 31, 31))

    def test_a_bigger_flight_keeps_departed_flights_and_those_waiting(self):
        from unittest.mock import patch
        with patch.object(terminal, 'FLIGHT_SIZE', 10):
            self.confirmed(12)
            self.assertEqual(self.flights(), (2, 2, [10]))
        self.confirmed(12)
        self.assertEqual(self.flights(), (2, 14, [10]))
        self.confirmed(1)
        self.assertEqual(self.flights(), (3, 0, [10, 15]))

    def test_confirmations_from_before_go_live_never_board(self):
        self.engine.workspace.path(terminal.FLIGHTS_FILE).unlink()
        self.confirmed(12)
        self.assertEqual(self.flights(), (1, 0, []))
        self.assertEqual(self.view()['metrics']['confirmed_total'], 12)
        self.confirmed(1)
        self.assertEqual(self.flights(), (1, 1, []))

    def test_unreadable_flight_file_is_left_alone(self):
        self.confirmed(10)
        path = self.engine.workspace.path(terminal.FLIGHTS_FILE)
        path.write_text('{broken', encoding='utf-8')
        flights = self.view()['flights']
        self.assertTrue(flights['error'])
        self.assertEqual((flights['departed'], path.read_text(encoding='utf-8')), ([], '{broken'))

    def test_uncertain_closed_and_linked_copies_do_not_board_or_walk(self):
        job, app, url = self.job()
        self.step(job, 'autofill', 'uncertain', reason='The form closed without a result')
        other, _, _ = self.job()
        self.step(other, 'verify', 'closed', reason='Gone')
        view = self.view()
        self.assertEqual((view['floor'], view['flights']['waiting'], view['metrics']['confirmed_total']), ([], [], 0))
        self.assertEqual({t['kind'] for t in view['set_aside']}, {'uncertain', 'closed'})
        first, first_app, first_url = self.job()
        self.confirm(first_app, url=first_url)
        copy, _, _ = self.job()
        from ai_job_engine import pipeline
        pipeline.link(self.engine, self.profile.id, copy, first, 'user_confirmed')
        self.assertEqual(len(self.view()['flights']['waiting']), 1)

    def test_desks_only_report_recorded_work(self):
        stations = self.view()['stations']
        self.assertEqual({s['status'] for s in stations}, {'unknown'})
        job, _, url = self.job()
        self.step(job, 'verify', 'started')
        check_in = self.view()['stations'][1]
        self.assertEqual((check_in['status'], check_in['assignment']), ('working', 'Company 1: Data Engineer'))
        self.step(job, 'verify', evidence={'official_url': url, 'checked_at': base.ago(minutes=5), 'proof': 'Apply button'})
        view = self.view()
        self.assertEqual((view['floor'][0]['desk'], view['stations'][1]['status']), (2, 'queued'))
        self.step(job, 'autofill', evidence={'form_url': url, 'fields_filled': 3, 'blank': []})
        view = self.view()
        self.assertEqual((view['floor'][0]['desk'], view['stations'][4]['status'], view['metrics']['ready']), (5, 'you', 1))
        self.assertIsNotNone(view['stations'][4]['last'])

    def test_progress_counts_only_recorded_steps(self):
        job, _, url = self.job()
        self.step(job, 'verify', evidence={'official_url': url, 'checked_at': base.ago(minutes=5), 'proof': 'Apply button'})
        self.step(job, 'autofill', evidence={'form_url': url, 'fields_filled': 3, 'blank': []})
        view = self.view()
        self.assertEqual((view['floor'][0]['done'], view['steps']), (3, 7))
        self.confirmed(1)
        self.assertEqual([row['done'] for row in self.view()['confirmed']], [2])

    def test_reading_the_view_changes_no_record(self):
        self.confirmed(10)
        job, _, _ = self.job()
        self.step(job, 'verify', 'started')

        def dump():
            with self.engine.db.connect() as conn:
                return list(conn.iterdump())

        before = dump()
        self.view()
        self.view()
        self.assertEqual(dump(), before)


class TerminalRouteTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp
    dashboard = test_dashboard.DashboardTests.dashboard
    call = test_dashboard.DashboardTests.call
    add = base.PipelineTests.add

    def test_view_needs_the_token_and_the_artwork_is_served(self):
        self.add()
        self.dashboard(legacy_preparation=None)
        status, view = self.call('/api/terminal')
        self.assertEqual((status, len(view['stations']), view['metrics']['discovered']), (200, 6, 0))
        self.assertEqual(self.call('/api/terminal', token=False)[0], 401)
        with urllib.request.urlopen(self.server.origin + '/terminal.png') as response:
            self.assertEqual(response.headers['Content-Type'], 'image/png')
            self.assertIn("img-src 'self'", response.headers['Content-Security-Policy'])
            self.assertTrue(response.read().startswith(b'\x89PNG'))


if __name__ == '__main__':
    unittest.main()
