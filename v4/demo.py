"""Repeatable synthetic demo: fictional applicant, employers and postings in a throwaway folder.

    python demo.py              print the checks, then serve the dashboard (Ctrl+C stops and deletes it)
    python demo.py --checks     print the checks and exit
    python demo.py --port 8790  pick the port (default 8790)

Nothing is read from your own files, no account is contacted, and nothing is submitted.
"""
import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
import socket
import sys
import tempfile
from threading import Thread
import time
from unittest.mock import patch
import webbrowser

sys.path.insert(0, str(Path(__file__).resolve().parent / 'src'))

from ai_job_engine import local_quality, pipeline, receipts, review_answers, saved_documents, terminal  # noqa: E402
from ai_job_engine.config import Workspace  # noqa: E402
from ai_job_engine.dashboard_server import DashboardServer  # noqa: E402
from ai_job_engine.dashboard_workflow import DashboardWorkflow  # noqa: E402
from ai_job_engine.evidence import import_bank  # noqa: E402
from ai_job_engine.models import Profile  # noqa: E402
from ai_job_engine.workflow import Engine  # noqa: E402

COMPANIES = ['Harrowgate Grid', 'Velloway Health', 'Dunlin & Ash', 'Sorrel Point Bank', 'Fennimore Labs', 'Brindle Rail',
             'Copperfen Energy', 'Juniper Vale', 'Larkspur Media', 'Ashgrove Credit', 'Kestrel Foods', 'Pellmarsh Studios',
             'Wexford Robotics', 'Mossgate Labs', 'Osprey Quill', 'Tallowmere', 'Quillfeather Freight', 'Bramblewick Care',
             'Solstice Harbor', 'Ninebark Analytics', 'Rookery Systems', 'Amberline Travel', 'Thistlecroft Legal',
             'Marlowe Pine', 'Foxglove Transit']
TITLES = ['Data Engineer', 'Analytics Engineer', 'Data Platform Engineer', 'BI Developer']
BANK = """Riley Example — Approved Career Bank (entirely fictional)
## Northwind Freight — Shipment Quality Framework
### What I Built
- Built SQL and Python checks that validated 40 daily shipment files before reporting.
### Technologies
- SQL
- Python
### Ownership
- Wrote the checks independently; another team maintained the source systems.
## Personal Projects - Garden Sensor Tracker
### What I Built
- Built a SQLite tracker for garden sensor readings, directed with AI-assisted coding.
### Technologies
- Python
- SQLite
"""
BAD_DRAFT = ('At Northwind Freight I ran Spark pipelines in production and saved 4000 hours. '
             'I am thrilled and passionate about your mission.')


def offline():
    """Refuse any connection that leaves this computer, so the demo cannot reach a feed, account or employer."""
    connect = socket.socket.connect

    def local_only(sock, address):
        if isinstance(address, tuple) and address[0] not in ('127.0.0.1', '::1', 'localhost'):
            raise OSError(f'the demo is offline: refused a connection to {address[0]}')
        return connect(sock, address)

    socket.socket.connect = local_only


def ago(**delta):
    return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat()


class Demo:
    def __init__(self, home):
        self.engine = Engine(Workspace(Path(home), 'dev'))
        profile = Profile(id='8ddf80e2-445e-46db-b757-a14ca3cff444', name='Riley Example', email='riley@example.test',
                          roles=[{'employer': 'Northwind Freight', 'title': 'Data Analyst', 'dates': '2024 to Present',
                                  'location': 'Remote'}])
        source = Path(home) / 'career_bank.md'
        source.write_text(BANK, encoding='utf-8')
        import_bank(self.engine.workspace, self.engine.db, profile, source, 'Demo reviewer')
        self.owner = profile.id
        terminal.terminal(self.engine, self.owner)  # flights count confirmations made after this first read

    def job(self, n):
        url = f'https://job-boards.greenhouse.io/exampleco/jobs/{6000000 + n}'
        added = receipts.add_application(self.engine, self.owner, company=COMPANIES[n], title=TITLES[n % len(TITLES)],
                                         url=url, different_posting=True)
        return added['job_id'], added['application_id'], url

    def step(self, job, stage, outcome='passed', **options):
        pipeline.record(self.engine, self.owner, job, stage, outcome, **options)

    def confirm(self, application, url):
        return receipts.record_receipt(self.engine, self.owner, application_id=application, kind='confirmation_page',
                                       submitted_at=ago(minutes=2), destination=url,
                                       evidence='Thank you for applying. We received your application. (demo)')

    def seed(self):
        for n in range(17):  # one departed flight of fifteen, two waiting
            job, application, url = self.job(n)
            self.confirm(application, url)
            saved_documents.save(self.engine, self.owner, job)  # as the record-receipt command does
        for n, depth in zip(range(17, 22), range(1, 6)):
            job, _, url = self.job(n)
            proof = {'official_url': url, 'checked_at': ago(minutes=20), 'proof': 'Apply button present'}
            self.step(job, 'verify', 'passed' if depth > 1 else 'started', evidence=proof if depth > 1 else {})
            if depth > 2:
                self.step(job, 'fit', evidence={'fit': 'Reach', 'supported': ['SQL'], 'gaps': ['dbt']})
            if depth == 3:
                self.step(job, 'documents', 'started')
            if depth == 4:
                self.step(job, 'autofill', 'started')
            if depth == 5:
                self.step(job, 'autofill', evidence={'form_url': url, 'fields_filled': 14, 'blank': []})
                review_answers.add(self.engine, self.owner, {'job_id': job, 'form_url': url, 'form_note':
                    'Filled; only your consent and Submit are left.', 'questions': [
                        {'id': 'submit', 'kind': 'submit', 'text': 'Review the filled form and submit it.'}]})
        job, _, url = self.job(22)
        review_answers.add(self.engine, self.owner, {'job_id': job, 'form_url': url, 'form_note': 'Waiting on you.',
            'questions': [
                {'id': 'why', 'kind': 'text', 'char_limit': 600, 'text': 'Why does this role interest you?',
                 'suggestion': 'I built file validation checks at Northwind Freight, and this role asks for the same care '
                               'at a larger scale.'},
                {'id': 'arrangement', 'kind': 'choice', 'text': 'Preferred work arrangement?',
                 'options': ['Hybrid', 'On-site', 'Remote']},
                {'id': 'consent', 'kind': 'employer', 'text': 'I certify that my answers are accurate.'}]})
        job, _, _ = self.job(23)
        self.step(job, 'verify', 'closed', reason='Posting says it is closed')

    def checks(self):
        lines = ['', 'Duplicate protection']
        url = 'https://job-boards.greenhouse.io/exampleco/jobs/6000000'
        again = receipts.add_application(self.engine, self.owner, company=COMPANIES[0], title=TITLES[0],
                                         url=url + '?gh_src=newsletter')
        lines.append(f"  same posting under a tracking link: new record created = {again['created']}")
        found = pipeline.check_duplicate(self.engine, self.owner, again['job_id'])
        lines.append(f"  duplicate = {found['duplicate']}: {found['detail']}")

        lines += ['', 'Evidence checks on a deliberately bad draft (deterministic, no model)']
        lines += [f'  {code}: {detail}' for code, detail in local_quality.lint(BAD_DRAFT, 'letter', BANK)]

        lines += ['', 'Recovery: a worker takes a queued job and then stops responding']
        job, _, form = self.job(24)
        review_answers.add(self.engine, self.owner, {'job_id': job, 'form_url': form, 'queued': True})
        first = review_answers.dispatch(self.engine, self.owner)['fill'][0]
        lines.append(f"  handed to {first['worker'][:8]}: {first['company']}")
        with patch.object(review_answers, 'CLAIM_FOR', timedelta(0)):
            review_answers.supervise(self.engine, self.owner)
        second = review_answers.dispatch(self.engine, self.owner)['fill'][0]
        lines.append(f"  claim lapsed, so the job was handed out again: {second['company']}")
        lines += ['', 'What Home says about the queue',
                  '  ' + review_answers.queue(self.engine, self.owner)['watcher']['text']]
        print('\n'.join(lines), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--port', type=int, default=8790)
    parser.add_argument('--checks', action='store_true')
    parser.add_argument('--no-browser', action='store_true')
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors='replace')
    offline()
    with tempfile.TemporaryDirectory(prefix='job-engine-demo-', ignore_cleanup_errors=True) as home:
        demo = Demo(home)
        demo.seed()
        demo.checks()
        if args.checks:
            return
        workflow = DashboardWorkflow(demo.engine, demo.owner)
        try:
            with DashboardServer(workflow, args.port) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                print('\nFictional data only. Open:', server.launch_url, flush=True)
                if not args.no_browser:
                    webbrowser.open(server.launch_url)
                try:
                    while thread.is_alive():
                        time.sleep(1)
                except KeyboardInterrupt:
                    pass
                finally:
                    server.shutdown()
        finally:
            workflow.shutdown()


if __name__ == '__main__':
    main()
