"""Disposable runtime for the original V3 workflow and dashboard."""
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from .config import AISettings, Workspace
from .dashboard_lifecycle import DashboardPresence
from .dashboard_server import DashboardServer
from .dashboard_workflow import DashboardWorkflow
from .evidence import import_bank
from .fixture_browser import PlaywrightEmployerBrowser
from .models import AUTOMATIC_DOCUMENT_PREPARATION_NOTE, Profile, Role, SearchPreferences
from .services import BANK, EMAIL, LIVE_FORMS, FixtureMailbox, FixturePostingTransport, FormServer, ScriptedWriter, fixture_sources
from .workflow import Engine
from .workflow_owner import workflow_owner


OWNER = "73dda24e-dc70-4480-8ca0-841292196884"


class Demo:
    def __init__(self, *, headless=False, network=None):
        self.headless, self.network = headless, network
        self.stack = ExitStack()

    def __enter__(self):
        try:
            self.start()
        except BaseException:
            self.stack.close()
            raise
        return self

    def start(self):
        self.root = Path(self.stack.enter_context(TemporaryDirectory(prefix="aje-v3-synthetic-")))
        workspace = Workspace(self.root, project_root=self.root)
        self.stack.enter_context(workflow_owner(workspace))
        self.engine = Engine(workspace)
        workspace.save_settings(AISettings(
            operational_since=datetime.now(timezone.utc).isoformat(), preparation_enabled=True,
            verify_rendered_layout=False, email_confirmation_auto_check=True,
        ))
        self.owner = OWNER
        self.profile = Profile(
            id=OWNER, name="Example Applicant", email=EMAIL, location="Portland, OR",
            roles=[Role(employer="Example Transit Lab", title="Data Analyst", dates="2021–2025")],
            search_preferences=SearchPreferences(
                target_titles=["Data Engineer", "Analytics Engineer"],
                location_priorities=[["Portland, OR"]], discover_job_alerts=True,
                job_alert_providers=["linkedin"], preference_notes=[AUTOMATIC_DOCUMENT_PREPARATION_NOTE],
                preparation_workers=3, max_qualified=8,
            ),
        )
        bank = self.root / "synthetic-evidence.md"
        bank.write_text(BANK, encoding="utf-8")
        import_bank(workspace, self.engine.db, self.profile, bank, "Synthetic fixture bootstrap")
        self.mailbox = self.engine.fixture_mailbox = FixtureMailbox()
        self.writer = self.engine.fixture_writer = ScriptedWriter()
        self.transport = FixturePostingTransport()
        self.sources = fixture_sources(self.engine, self.owner, self.mailbox, self.transport)
        self.forms = FormServer()
        self.run_server(self.forms, self.forms.thread)
        self.workflow = DashboardWorkflow(
            self.engine, self.owner, source=self.sources, form_checker=self.forms.check, writer=self.writer,
            browser_factory=lambda: PlaywrightEmployerBrowser(
                self.forms.origin, LIVE_FORMS, self.acknowledge, headless=self.headless,
            ),
        )
        self.stack.callback(self.stop_workflow)
        self.dashboard = DashboardServer(self.workflow, port=0, presence=DashboardPresence())
        self.dashboard.fixture_actions = {
            'revised-posting': self.release_revision, 'ambiguous-receipt': self.add_ambiguous_receipt,
        }
        self.run_server(self.dashboard, Thread(target=self.dashboard.serve_forever, name="fixture-dashboard", daemon=True))
        self.monitor = Thread(target=self.dashboard.monitor_tabs, name="fixture-dashboard-presence", daemon=True)
        self.stack.callback(self.stop_monitor)
        self.monitor.start()

    def release_revision(self):
        from .evidence import load_facts
        from .posting_resolution import FOUND, supplied_lead
        from .qualification import evaluate
        from .services import POSTINGS

        db = self.engine.db
        latest = db.latest_discovery_batch(self.owner)
        if not latest or latest['status'] != 'COMPLETED' or self.workflow.work_task or self.workflow.enabled:
            raise ValueError('Finish the synthetic search before adding the revised posting.')
        item = next(item for item in POSTINGS if item.form == 'revision')
        lead = supplied_lead({'url': 'https://www.linkedin.com/jobs/view/7532011/',
                              'company': item.company, 'title': item.title,
                              'location': 'Portland, OR', 'requisition': str(item.number)})
        self.sources.checkpoint = lambda: True
        resolver = self.engine.fixture_resolver
        resolver.registry['sableridgeresearch'] = [item.url.rsplit('/jobs/', 1)[0]]
        job = resolver.resolve(lead, [])
        if job.provenance.get('official_verification') != FOUND:
            raise ValueError('The fixture resolver did not verify the revised posting.')
        batch = self.engine.start_discovery(self.owner, source=self.sources)
        db.claim_discovery(batch, self.owner, self.engine._worker_id)
        try:
            job_id, _ = db.ingest_discovered(batch, self.owner, job)
            profile = db.profile(self.owner)
            _, facts = load_facts(self.engine.workspace, db, self.owner)
            db.save_qualification(batch, job_id, evaluate(job, profile, facts, profile.search_preferences))
        except Exception:
            db.finish_discovery(batch, self.engine._worker_id, 'FAILED', 'Fixture revision failed.')
            raise
        db.finish_discovery(batch, self.engine._worker_id, 'COMPLETED')
        return 'Sable Ridge Research has a verified full posting. Open its application to improve document tailoring.'

    def add_ambiguous_receipt(self):
        if not any(row['company'] == 'Juniper Signal Lab' and row.get('session_available') for row in self.workflow.rows()):
            raise ValueError('Wait for the Juniper Signal Lab fixture form.')
        self.mailbox.ambiguous_receipt()
        with self.workflow.mail.lock:
            self.workflow.mail.next_check = 0
        return 'Added a synthetic employer-only receipt. Review any uncertain match in Applications.'

    def acknowledge(self, requisition):
        self.mailbox.acknowledge(requisition)
        with self.workflow.mail.lock:
            self.workflow.mail.next_check = 0

    def run_server(self, server, thread):
        if self.network:
            self.network.ports.add(server.server_port)
            self.stack.callback(self.network.ports.discard, server.server_port)
        self.stack.callback(server.server_close)
        self.stack.callback(thread.join)
        self.stack.callback(server.shutdown)
        thread.start()

    def stop_monitor(self):
        self.dashboard.closing.set()
        self.monitor.join()

    def stop_workflow(self):
        self.workflow.cancel_work.set()
        self.workflow.finished.set()
        self.workflow.coordinator.join()
        self.workflow.browser.submit(self.close_forms).result()
        self.workflow.shutdown()

    def close_forms(self):
        from .browser_recovery import release_closed_form
        controllers = list(self.engine._retained_employers.values())
        active = getattr(self.engine, "_employer", None)
        if active and active not in controllers:
            controllers.append(active)
        for controller in controllers:
            if controller.browser:
                controller.browser.close()
            if controller.session_id:
                session = self.engine.db.employer_session(controller.session_id, self.owner)
                if session["state"] != "CLOSED":
                    self.engine.db.mark_submission_unknown(session['application_id'], self.owner)
                    release_closed_form(self.engine.db, session, self.owner, allow_requeue=False)

    def __exit__(self, exc_type, exc, traceback):
        return self.stack.__exit__(exc_type, exc, traceback)
