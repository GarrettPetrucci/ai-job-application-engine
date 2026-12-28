"""The queue supervisor and watcher: restarts, abandoned claims, duplicates and real advancement."""
from datetime import timedelta
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from ai_job_engine import pipeline, review_answers as ra
import test_engine as fixtures
import test_pipeline as base

ASK = [{'id': 'why', 'kind': 'text', 'text': 'Why us?', 'suggestion': 'A draft.'}]


class SupervisorTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp
    add = base.PipelineTests.add
    confirm = base.PipelineTests.confirm

    def park(self, n=1, questions=ASK):
        url = f'https://job-boards.greenhouse.io/exampleco/jobs/90000{n:02}'
        job, app = self.add(company=f'Company {n}', url=url)
        ra.add(self.engine, self.profile.id, {'form_url': url, 'job_id': job, 'questions': questions})
        return job, app

    def answer(self, job):
        ra.save(self.engine, self.profile.id, job, {'why': 'Because.'})

    def health(self):
        return ra.queue(self.engine, self.profile.id)['watcher']

    def state(self, job):
        return next(j for j in ra.queue(self.engine, self.profile.id)['jobs'] if j['job_id'] == job)['state']

    def later(self, **delta):
        real = pipeline._now
        return patch.object(pipeline, '_now', lambda: real() + timedelta(**delta))

    def wait(self, seconds=0):
        return ra.wait(self.engine, self.profile.id, seconds, every=.05)

    def test_statuses_say_who_has_the_next_move(self):
        job, _ = self.park()
        self.assertEqual((self.state(job), self.health()['state']), ('blocked', 'idle'))
        self.answer(job)
        self.assertEqual((self.state(job), self.health()['state']), ('waiting', 'waiting'))
        self.assertEqual(self.wait()['claimable'], [job])
        self.assertEqual(self.health()['state'], 'handed_over')
        ra.claim(self.engine, self.profile.id, 'w', job)
        self.assertEqual((self.state(job), self.health()['state']), ('active', 'active'))

    def test_handed_over_work_does_not_end_the_next_watcher_at_once(self):
        job, _ = self.park()
        self.answer(job)
        self.wait(5)
        start = time.monotonic()
        self.wait(1)  # nobody claimed it; a restarted watcher waits instead of waking Claude again
        self.assertGreaterEqual(time.monotonic() - start, .9)
        with self.later(minutes=31):
            start = time.monotonic()
            self.assertEqual(self.wait(5)['claimable'], [job])
            self.assertLess(time.monotonic() - start, 3)

    def test_work_left_over_wakes_claude_when_a_worker_frees_up(self):
        jobs = [self.park(n)[0] for n in (1, 2, 3)]
        for job in jobs:
            self.answer(job)
        self.assertEqual(len(self.wait(5)['claimable']), 3)
        for name, job in zip('ab', jobs):
            ra.claim(self.engine, self.profile.id, name, job)
        ra.release(self.engine, self.profile.id, jobs[0], 'a', 'none')
        ra.release(self.engine, self.profile.id, jobs[1], 'b', 'none')
        ra.claim(self.engine, self.profile.id, 'c', jobs[0])
        start = time.monotonic()
        self.assertIn(jobs[2], self.wait(5)['claimable'])
        self.assertLess(time.monotonic() - start, 3)
        self.assertFalse(ra._watching(self.engine))  # it has exited: nothing is watching now

    def test_abandoned_claims_are_recovered_then_failed_never_looped(self):
        job, _ = self.park()
        self.answer(job)
        for attempt in range(1, 4):
            with self.later(minutes=31 * (attempt - 1)):
                self.assertTrue(ra.claim(self.engine, self.profile.id, f'w{attempt}', job)['job'])
            with self.later(minutes=31 * attempt):
                result = ra.supervise(self.engine, self.profile.id)
                self.assertEqual(result['failed' if attempt == 3 else 'recovered'], [job])
                self.assertEqual(ra.supervise(self.engine, self.profile.id), {'recovered': [], 'failed': []})
        with self.later(minutes=200):
            self.assertEqual(self.state(job), 'failed')
            self.assertIsNone(ra.claim(self.engine, self.profile.id, 'w4', job)['job'])
            self.assertIn('failed', self.health()['text'])

    def test_a_confirmed_job_is_never_recovered_or_claimed(self):
        job, app = self.park()
        self.answer(job)
        ra.claim(self.engine, self.profile.id, 'w', job)
        self.confirm(app, url='https://job-boards.greenhouse.io/exampleco/jobs/9000001')
        with self.later(minutes=31):
            self.assertEqual(ra.supervise(self.engine, self.profile.id), {'recovered': [], 'failed': []})
            self.assertIsNone(ra.claim(self.engine, self.profile.id, 'x', job)['job'])
            self.assertEqual(self.wait()['claimable'], [])
            self.assertEqual(ra.dispatch(self.engine, self.profile.id)['fill'], [])

    def test_a_locked_database_is_ridden_out_and_a_lasting_fault_is_shown(self):
        job, _ = self.park()
        self.answer(job)
        real, calls = ra.supervise, []

        def locked_twice(*args):
            calls.append(1)
            if len(calls) < 3:
                raise sqlite3.OperationalError('database is locked')
            return real(*args)

        with patch.object(ra, 'supervise', locked_twice):
            self.assertEqual(self.wait(5)['claimable'], [job])
        with patch.object(ra, 'supervise', side_effect=sqlite3.OperationalError('database is locked')):
            with self.assertRaises(sqlite3.OperationalError):
                ra.wait(self.engine, self.profile.id, 5, every=.01, patience=3)
            self.assertEqual(self.health()['state'], 'failed')
        self.wait()
        self.assertNotEqual(self.health()['state'], 'failed')

    def watcher(self):
        root = Path(__file__).resolve().parents[1]
        code = ('import sys,json\n'
                'from ai_job_engine import cli, review_answers as ra\n'
                'e=cli.Engine(cli.Workspace(sys.argv[1],"dev",project_root=sys.argv[2]))\n'
                'print(json.dumps(ra.wait(e,sys.argv[3],60,every=.2)))')
        return subprocess.Popen([sys.executable, '-c', code, str(self.engine.workspace.home),
                                 str(self.engine.workspace.project_root), self.profile.id],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                env={**os.environ, 'PYTHONPATH': str(root / 'src')})

    def beating(self, process):
        for _ in range(150):
            seen = ra._watch(self.engine)  # a venv launcher's pid differs from the interpreter's
            if seen.get('pid') != os.getpid() and not seen.get('exited') and ra._watching(self.engine):
                return
            time.sleep(.1)
        process.kill()
        self.fail('no heartbeat: ' + str(process.communicate())[-900:])

    def test_a_killed_watcher_is_replaced_and_the_queue_still_advances(self):
        first, _ = self.park(1)
        second, _ = self.park(2)
        process = self.watcher()
        self.beating(process)
        self.assertEqual(self.wait(), {'already_watching': True})
        process.kill()
        process.communicate()
        self.answer(first)  # answered while nothing was watching
        process = self.watcher()
        out, err = process.communicate(timeout=60)
        self.assertEqual(json.loads(out)['claimable'], [first], err)
        ra.claim(self.engine, self.profile.id, 'w', first)
        ra.release(self.engine, self.profile.id, first, 'w', 'blocked', note='Sign-in required.')
        process = self.watcher()
        self.beating(process)
        self.answer(second)  # the live watcher picks this up by itself
        out, err = process.communicate(timeout=60)
        self.assertIn(second, json.loads(out)['claimable'], err)
