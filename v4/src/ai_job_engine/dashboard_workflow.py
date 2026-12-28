"""Coordinate the existing preparation and handoff services without a GUI toolkit."""
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
from threading import Event, RLock, Thread, local
import time

from . import review_answers
from .application_queue import FORM_CAPACITY, duplicate_reason, preparation_decisions, preparation_funnel, prepare_queued_form, process_batch
from .application_folders import sync_package
from .browser_recovery import browser_presence, open_existing_window, reconcile, release_closed_form, saved_submission_evidence
from . import config
from .chatgpt import ChatGPTUnavailable
from .employer import PlaywrightEmployerBrowser
from .gui_activity import ActivityState, collect_snapshot
from .gui_presentation import dashboard_counts, present_application
from .dashboard_progress import HomeProgress, recent_results
from .dashboard_settings import DashboardMail
from .models import SearchPreferences
from .preparation_review import form_progress


class DashboardWorkflow:
    def __init__(self, engine, owner, *, source=None, browser_factory=None, form_checker=None, writer=None,
                 allow_attachments=True, preparation_limit=None, legacy_preparation=None):
        self.engine, self.owner = engine, owner
        self.legacy_preparation = config.LEGACY_PREPARATION if legacy_preparation is None else legacy_preparation
        self.source, self.form_checker, self.writer = source, form_checker, writer
        self.allow_attachments = allow_attachments
        self.preparation_limit = preparation_limit
        self.preparation_remaining = 0
        self.browser_factory = browser_factory or (lambda: PlaywrightEmployerBrowser(browser_channel='chrome'))
        self.lock = RLock()
        self.view_lock = RLock()
        self.view_cache = {}
        self.view_generation = 0
        self.finished = Event()
        self.cancel_work = Event()
        self.pause_work = Event()
        self.suspend_search = Event()
        self.work = ThreadPoolExecutor(1, thread_name_prefix='dashboard-work')
        self.browser = ThreadPoolExecutor(1, thread_name_prefix='dashboard-browser')
        # Retention belongs to the operational V3 workspace. Legacy supervised
        # workspaces still use their original single-form handoff.
        self.retain_forms = bool(engine.workspace.operational_since())
        self.engine._retained_employers = {}
        self.engine._retained_browser_selection = local()
        self.retained_handoffs = {}
        self.browser_runtime = None
        self.work_task = self.browser_task = None
        self.remaining_sources = []
        self.browser_operation = ''
        self.pending_browser_action = None
        self.mode = ''
        self.batch_id = None
        self.enabled = self.documents_checked = self.stopping = False
        self.dashboard_absent = False
        self.next_check = self.next_observation = 0
        self.form_attempts = {}
        self.capacity_deferred = set()
        self.form_retry_requests = set()
        self.active_form = ''
        self.form_stage = ''
        self.retrieving_listing = ''
        self.activity = ActivityState()
        self.home_progress = HomeProgress()
        self.mail = DashboardMail(engine,owner)
        self.problem = ''
        self.notice = ''
        self.coordinator = Thread(target=self._loop, name='dashboard-workflow', daemon=True)
        self.coordinator.start()

    def _active_session(self):
        return self.engine.db.active_employer_session()

    def _owned_browser(self, session):
        retained = self.engine._retained_employers.get(session['id']) if session else None
        if retained:
            return retained.browser
        controller = getattr(self.engine, '_employer', None)
        if session and controller and controller.session_id == session['id']:
            return controller.browser
        return None

    def _progress(self, event):
        # A paused document coordinator may call back as it drains in-flight work.
        with self.lock:
            self.activity.update(event)
            self.home_progress.event(event, self.activity)
            if getattr(event,'batch_limit',None) is not None:
                listing = event.listing_id if event.step=='posting' else ''
                if listing != self.retrieving_listing:
                    self.retrieving_listing = listing
                    self.invalidate_views()

    def _checkpoint(self):
        while self.pause_work.is_set() and not self.cancel_work.is_set():
            self.cancel_work.wait(.15)
        return not self.cancel_work.is_set()

    def _run_search(self, batch, source_positions):
        automatic = (self.legacy_preparation and self.engine.db.profile(self.owner).search_preferences.automatic_document_preparation
                     and self.engine.workspace.settings().preparation_enabled)
        return self.engine.run_discovery(batch, self.owner, source=self.source, check_forms=automatic and self.preparation_remaining > 0,
                                         form_checker=self.form_checker, writer=self.writer, progress=self._progress,
                                         source_positions=source_positions,documents_first=True,preparation_limit=self.preparation_remaining,
                                         suspend=self.suspend_search.is_set)

    def _work_batch(self, batch):
        return process_batch(self.engine, batch, self.owner, checker=self.form_checker, writer=self.writer,
                             checkpoint=self._checkpoint, progress=self._progress,documents_first=True,batch_only=True,
                             limit=self.preparation_remaining)

    def _begin_search(self, batch, source_positions=None):
        sandbox_mode = self.engine.db.discovery_batch(batch, self.owner)['mode']
        if sandbox_mode != ('live' if self.source is None or self.source.is_live else 'test'):
            raise ValueError('The saved search uses a different data source. Resume its saved preparation instead.')
        self.batch_id, self.mode = batch, 'search'
        self.suspend_search.clear()
        self.home_progress.begin_search()
        self.work_task = self.work.submit(self._run_search, batch, source_positions)

    def require_legacy_preparation(self):
        if not self.legacy_preparation:
            raise ValueError(config.LEGACY_PREPARATION_OFF)

    def control(self, action, *, posting_url=None, posting_details=None):
        if action == 'prepare':
            self.require_legacy_preparation()
        with self.lock:
            if self.stopping or self.dashboard_absent:
                raise ValueError('The dashboard is stopping.')
            if action in {'pause', 'stop'}:
                self._pause_or_stop(action)
                return
            latest = self.engine.db.latest_discovery_batch(self.owner, since=self.engine.workspace.operational_since())
            if action == 'resume' and self.pause_work.is_set() and self.enabled and self.batch_id:
                if self.mode == 'search' and latest and latest['status'] == 'PAUSED':
                    self.engine.control_discovery(self.batch_id, self.owner, 'resume')
                self.pause_work.clear()
                self.notice = 'Work resumed.'
                return
            if action == 'resume' and (self._active_session() or self.browser_task):
                raise ValueError('Finish or close the existing employer form before starting another workflow.')
            if self.work_task or self.browser_operation=='prepare':
                raise ValueError('An existing work step is still finishing.')
            if action in {'start','add-job'} and latest and latest['status'] in {'RUNNING', 'PAUSED', 'STOPPING'}:
                raise ValueError('Resume or stop the saved search before starting a new one.')
            if action == 'resume' and (not latest or latest['status'] not in {'RUNNING', 'PAUSED', 'FAILED'}):
                raise ValueError('There is no interrupted search to resume.')
            if action == 'prepare' and not latest:
                raise ValueError('There is no saved discovery queue to prepare.')
            if self.legacy_preparation:
                self.engine.recover_interrupted_documents(self.owner)
            self.remaining_sources = []
            saved_limit = self.engine.db.profile(self.owner).search_preferences.max_qualified
            self.preparation_remaining = (0 if not self.legacy_preparation else
                                          min(saved_limit, self.preparation_limit) if self.preparation_limit else saved_limit)
            if action in {'start','add-job'}:
                if action=='add-job' and not posting_url:
                    raise ValueError('Enter the HTTPS link to the exact posting.')
                self._begin_search(self.engine.start_discovery(self.owner, source=self.source, posting_url=posting_url,
                                                               posting_details=posting_details,
                                                               linkedin_only=action=='start' and self.source is None and bool(self.engine.workspace.operational_since())))
            elif action == 'resume':
                self._begin_search(latest['id'])
            elif action == 'prepare':
                self.batch_id = latest['id']
                self.mode = 'queue'
            else:
                raise ValueError('Unknown workflow action.')
            self.enabled, self.documents_checked = True, False
            self.problem = ''
            self.cancel_work.clear(); self.pause_work.clear(); self.form_attempts.clear(); self.form_retry_requests.clear()
            self.capacity_deferred.clear()
            self.next_check = 0
            self.notice = 'Continuing saved preparation.' if action == 'prepare' else 'Searching under your saved preferences.'

    def _pause_or_stop(self, action):
        if action == 'pause':
            if not self.enabled:
                raise ValueError('There is no running work to pause.')
            self.pause_work.set()
        else:
            self.enabled = False
            self.remaining_sources = []
            self.cancel_work.set(); self.pause_work.clear()
        latest = self.engine.db.latest_discovery_batch(self.owner, since=self.engine.workspace.operational_since())
        if latest and ((self.mode == 'search' and self.work_task) or action == 'stop'):
            states = {'RUNNING'} if action == 'pause' else {'RUNNING', 'PAUSED', 'STOPPING'}
            if latest['status'] in states:
                try:
                    self.engine.control_discovery(latest['id'], self.owner, action)
                except ValueError:
                    # Completion can win the race with a control request.
                    if self.engine.db.discovery_batch(latest['id'], self.owner)['status'] in states:
                        raise
        self.notice = 'Paused. In-flight steps may finish.' if action == 'pause' else 'Stopped. Saved work and existing Chrome are preserved.'

    def _prepare(self, app_id, retry=False, allow_open=True):
        app = self.engine.db.application(app_id,self.owner)
        role = app['company']+' — '+app['title']
        def progress(message):
            with self.lock:
                self.home_progress.browser_step(role,message)
                self.form_stage = message.get('message','') if isinstance(message,dict) else str(message)
                self.invalidate_views()
            self._progress(message)
        browser = self.browser_factory()
        if self.retain_forms and isinstance(browser,PlaywrightEmployerBrowser):
            browser.runtime_factory = self._shared_browser_runtime
        row = prepare_queued_form(self.engine, self.owner, app_id, browser=browser,
                                  checker=self.form_checker,allow_attachments=self.allow_attachments,progress=progress,retry=retry,
                                  allow_open=allow_open)
        if row is FORM_CAPACITY:
            return FORM_CAPACITY, retry
        if row and self.retain_forms and row['state'] != 'CLOSED':
            form_progress(progress,'handoff','Preserving the prepared form for review')
            handoff_ready = self._retain(row)
            self.invalidate_views()
            self.refresh_folder(app_id)
            return ('Prepared form saved for review in managed Chrome.' if handoff_ready else
                    'Form preparation ended. Review the saved documents and application status.')
        if row and row['state'] == 'READY_FOR_REVIEW' and not self.cancel_work.is_set() and not self.pause_work.is_set():
            form_progress(progress,'handoff','Preparing human handoff')
            result = self.engine.begin_human_handoff(app_id, self.owner, row['id'], progress=progress, reveal=False)
            if result['manual_control']:
                self.refresh_folder(app_id)
                return 'You control Chrome. Open the saved application when ready.'
        if row:
            self.refresh_folder(app_id)
        return 'Form preparation ended. Review the current application status.' if row else ''

    def _shared_browser_runtime(self):
        if self.browser_runtime is None:
            from playwright.sync_api import sync_playwright
            self.browser_runtime = sync_playwright().start()
        return self.browser_runtime

    def _retain(self, session):
        from .handoff import HumanHandoff

        controller = self.engine._employer
        browser = controller.browser
        details = json.loads(session['details_json'])
        if not browser or not getattr(browser,'live_session_available',False):
            self.engine.close_employer(self.owner)
            return False
        details['retained_form'] = True
        # A fresh navigation in a guarded form invalidates its verified values.
        # After handoff, navigation is under the applicant's control.
        page = getattr(browser,'page',None)
        if page and hasattr(page,'on'):
            def changed(frame):
                if frame == page.main_frame and not browser.manual_control:
                    browser.prepared_page_changed = True
            page.on('framenavigated',changed)
        self.engine._retained_employers[session['id']] = controller
        self.retained_handoffs[session['id']] = HumanHandoff(self.engine)
        try:
            self.engine.db.update_employer_session(session['id'],self.owner,session['state'],session['step'],details)
        except Exception:
            self.engine._retained_employers.pop(session['id'],None)
            self.retained_handoffs.pop(session['id'],None)
            raise
        del self.engine._employer
        return session['state']=='READY_FOR_REVIEW'

    def _observe_retained(self, sessions):
        for session in sessions:
            sid = session['id']
            browser = self._owned_browser(session)
            if not browser:
                try:
                    presence, _ = browser_presence(session)
                except (OSError,TypeError,ValueError):
                    continue
                if presence == 'gone':
                    release_closed_form(self.engine.db,session,self.owner)
                continue
            page = browser.page
            if not page:
                self._close_retained(session, recover=True)
                continue
            try:
                handoff = self.retained_handoffs[sid]
                if handoff.active and not page.is_closed():
                    self._use_retained(sid,handoff.observe,self.owner)
                elif not page.is_closed():
                    page.wait_for_timeout(1)
            except Exception:
                if browser.live_session_available and not page.is_closed():
                    raise
            if page.is_closed() or not browser.live_session_available or getattr(browser,'prepared_page_changed',False):
                self._close_retained(session, recover=True)

    def _close_retained(self, session, *, recover=False):
        db = self.engine.db
        sid = session['id']
        browser = self._owned_browser(session)
        browser.close()
        db.mark_submission_unknown(session['application_id'],self.owner)
        closed = db.employer_session(sid,self.owner)
        release_closed_form(db,closed,self.owner,allow_requeue=recover)
        self.engine._retained_employers.pop(sid,None)
        self.retained_handoffs.pop(sid,None)
        self.invalidate_views()
        from .browser_recovery import may_requeue_closed
        app_id = session['application_id']
        if (recover and may_requeue_closed(db.employer_session(sid,self.owner))
                and self.form_attempts.get(app_id)==1):
            with self.lock:
                if not (self.dashboard_absent or self.stopping or self.cancel_work.is_set()):
                    self.enabled = True
                    self.next_check = 0

    def _use_retained(self, sid, callback, *args, **kwargs):
        selection = self.engine._retained_browser_selection
        selection.controller = self.engine._retained_employers[sid]
        try:
            return callback(*args,**kwargs)
        finally:
            del selection.controller

    def _observe(self, session):
        browser = self._owned_browser(session)
        if not browser:
            return
        handoff = getattr(self.engine, '_handoff', None)
        try:
            if handoff and handoff.active:
                saved = self.engine.observe_human_handoff(self.owner)
                if saved and saved['step'] != session['step']:
                    self.refresh_folder(session['application_id'])
            elif browser.live_session_available and browser.page and not browser.page.is_closed():
                # Dispatch close/disconnect notifications on the owning Playwright
                # thread. This does not inspect the DOM or modify browser traffic.
                browser.page.wait_for_timeout(1)
        finally:
            if not browser.live_session_available:
                if handoff:
                    handoff.active = False
                self.engine.db.mark_submission_unknown(session['application_id'], self.owner)
                self._recheck(session)

    def _recheck(self, session):
        remaining = reconcile(self.engine, self.owner)
        browser = self._owned_browser(session)
        if not remaining and browser and not browser.live_session_available:
            try:
                browser.close()
            finally:
                self.engine._employer.browser = None
                self.engine._employer.session_id = None
        return remaining

    def _submit_browser(self, operation, callback, *args):
        self.browser_operation = operation
        if operation=='prepare':
            self.home_progress.browser = {}
            self.active_form = args[0]
            self.form_stage = 'Checking verified application destination'
            self.invalidate_views()
        self.browser_task = self.browser.submit(callback, *args)

    def browser_action(self, action, app_id):
        self.require_legacy_preparation()
        with self.lock:
            if self.stopping or self.pending_browser_action:
                raise ValueError('The browser worker is finishing the requested action.')
            session = self.engine.db.latest_employer_session(app_id,self.owner)
            if not session or session['applicant_id'] != self.owner or session['application_id'] != app_id:
                raise ValueError('This application does not own the existing employer browser.')
            if session['state']=='CLOSED':
                raise ValueError('The prepared form is closed. Review the saved application.')
            if self.browser_task:
                if action=='continue' and self._owned_browser(session) and json.loads(session['details_json']).get('retained_form'):
                    self.pending_browser_action = action, session
                    self.notice = 'Opening the saved form after the current browser step.'
                    return
                raise ValueError('The browser worker is finishing a step. Try again when it is idle.')
            self._submit_browser(action, self._browser_action, action, session)

    def _browser_action(self, action, session):
        if json.loads(session['details_json']).get('retained_form'):
            return self._retained_action(action,session)
        if action == 'recheck':
            remaining = self._recheck(session)
            return 'Browser slot released. Saved work is preserved.' if not remaining else 'The existing browser is still present or cannot safely be released.'
        browser = self._owned_browser(session)
        if action == 'close-preparation':
            if not browser or getattr(browser, 'manual_control', False):
                raise ValueError('Close the existing Chrome form yourself, then recheck the browser.')
            self.engine.close_employer(self.owner)
            return 'Preparation browser closed. Saved records remain available.'
        if not browser:
            return open_existing_window(session)['guidance']
        if getattr(browser, 'manual_control', False) and self.engine.db.submission_attempt(session['application_id'], self.owner):
            result = self.engine.continue_human_handoff(self.owner)
        else:
            result = self.engine.begin_human_handoff(session['application_id'], self.owner, session['id'], reveal=True)
        focused = (result.get('foreground') or {}).get('focused')
        detail = 'The existing Chrome tab is open.' if focused else 'Select the existing managed Chrome tab from the taskbar.'
        return ('You control Chrome. ' if result['manual_control'] else '') + detail

    def _retained_action(self, action, session):
        sid = session['id']
        browser = self._owned_browser(session)
        if action=='recheck':
            self._observe_retained([session])
            return 'Checked the saved employer form.'
        if not browser:
            return open_existing_window(session)['guidance']
        if action=='close-preparation':
            if browser.manual_control:
                raise ValueError('Close the existing Chrome form yourself to preserve manual submission tracking.')
            self._close_retained(session)
            return 'Preparation browser closed. Saved records remain available.'
        if not browser.page or getattr(browser,'prepared_page_changed',False) or browser.page.is_closed():
            raise ValueError('The prepared page is no longer available. Review the saved documents.')
        handoff = self.retained_handoffs[sid]
        attempt = self.engine.db.submission_attempt(session['application_id'],self.owner)
        if browser.manual_control and attempt:
            callback, args = handoff.continue_application, (self.owner,)
        else:
            callback, args = handoff.begin, (self.owner,session['application_id'],sid)
        try:
            result = self._use_retained(sid,callback,*args)
        except ValueError as error:
            if not browser.manual_control:
                try:
                    browser.foreground()
                except ValueError:
                    pass
                raise ValueError(f'{error} The automation guard is still active. '
                                 'Keep the existing Chrome window open to preserve its prepared work.') from None
            raise
        self.invalidate_views()
        return ('You control Chrome. The existing prepared form is open.' if result['manual_control'] else
                'The existing prepared form needs review.')

    def retry_form(self, app_id):
        with self.lock:
            self._require_form_preparation()
            if self.stopping or self.dashboard_absent or not self.row(app_id).get('can_retry_form'):
                raise ValueError('This application is unavailable for a safe form retry.')
            self._enqueue_form_retry(app_id)

    def _require_form_preparation(self):
        self.require_legacy_preparation()
        settings = self.engine.workspace.settings()
        if not (settings.preparation_enabled and settings.automatic_form_preparation
                and self.engine.db.profile(self.owner).search_preferences.automatic_document_preparation):
            raise ValueError('Enable automatic preparation and form filling in Settings.')

    def _enqueue_form_retry(self, app_id):
        self.form_retry_requests.add(app_id)
        self.form_attempts.pop(app_id,None)
        if not self.enabled:
            self.enabled = True
            self.mode, self.batch_id = 'form', None
            self.preparation_remaining = 0
            self.cancel_work.clear()
        self.next_check = 0
        self.notice = 'Form retry queued.'
        self.invalidate_views()

    def recover_unsubmitted(self, app_id, session_id, *, confirmed):
        from .email_confirmation import GmailConfirmationMailbox, check_unsubmitted_recovery_receipts
        from .gmail import GmailError

        if confirmed is not True:
            raise ValueError('Confirm that you did not submit this exact application.')
        self._require_form_preparation()
        if self.row(app_id).get('unsubmitted_recovery_session')!=session_id:
            raise ValueError('This session changed or has submission evidence. Keep it protected for reconciliation.')
        engine, owner = self.engine, self.owner
        db = engine.db
        with db.connect() as conn:
            session = db.unsubmitted_recovery_candidate(conn,app_id,owner,session_id=session_id)
        if not session:
            raise ValueError('This session changed or has submission evidence. Keep it protected for reconciliation.')
        app = db.application(app_id,owner)
        if duplicate_reason(engine,owner,app['job_id'],recovery_session_id=session_id):
            raise ValueError('A matching application has submission evidence. Keep this application protected.')
        try:
            if saved_submission_evidence(engine.workspace,session,app):
                raise ValueError('A saved employer acknowledgment or receipt requires reconciliation.')
            paths = engine.document_paths(app_id,owner,readable=False,run_id=session['document_run_id'])
        except (OSError,json.JSONDecodeError):
            raise ValueError('Saved evidence or documents could not be checked. The submission hold remains.') from None
        if not all(kind in paths for kind in ('resume','cover_letter')):
            raise ValueError('The original validated resume and cover letter are required for recovery.')
        receipt_check = 'Saved evidence checked'
        if engine.workspace.path('gmail',owner,'credentials.dpapi').is_file():
            try:
                client = engine.gmail_client(owner)
                status = client.status()
                if status.get('connected'):
                    conflict, count = check_unsubmitted_recovery_receipts(engine,owner,app_id,session_id,
                                                                           GmailConfirmationMailbox(client))
                    if conflict:
                        raise ValueError('A possible employer receipt conflicts with this confirmation. The submission hold remains.')
                    receipt_check = f'Gmail checked {count} candidate messages. No conflicting receipt found.'
            except GmailError as error:
                raise ValueError(str(error)) from None
        with self.lock:
            if self.stopping or self.dashboard_absent:
                raise ValueError('Reopen the dashboard to finish checking this application.')
            db.confirm_unsubmitted_recovery(app_id,owner,session_id,confirmed=confirmed,receipt_check=receipt_check)
            self.invalidate_views()
            if self.row(app_id).get('form_retry_eligible'):
                self._enqueue_form_retry(app_id)
                self.notice = 'Your confirmation is recorded. Form preparation is queued.'
            else:
                self.notice = 'Your confirmation is recorded. Review the saved documents and current posting status.'

    def _loop(self):
        while not self.finished.wait(.35):
            try:
                with self.lock:
                    check_saved = self._tick()
                if check_saved:
                    snapshot = self._snapshot()
                    with self.lock:
                        if (self.enabled and not self.stopping and not self.pause_work.is_set()
                                and (self.retain_forms or not self.work_task)):
                            self._schedule_saved_work(snapshot)
                self.mail.tick()
                self._supervise_queue()
            except Exception as error:
                with self.lock:
                    self.enabled = False
                    self.notice = 'Saved workflow paused after a local error (' + type(error).__name__ + ').'
                    self.problem = self.notice
                    self.home_progress.notice(self.notice)

    def _supervise_queue(self):
        """Free claims whose worker went silent, twice a minute. A problem here never pauses anything else."""
        if time.monotonic() < getattr(self, '_next_supervision', 0):
            return
        self._next_supervision = time.monotonic() + 30
        try:
            review_answers.supervise(self.engine, self.owner)
        except (ValueError, OSError, sqlite3.Error):
            pass  # the next pass tries again

    def _tick(self):
        if self.work_task and self.work_task.done():
            task, self.work_task = self.work_task, None
            self.retrieving_listing = ''
            self.invalidate_views()
            try:
                result = task.result()
                if self.mode=='search' and self.engine.db.discovery_batch(self.batch_id,self.owner)['status']=='STOPPED':
                    self.enabled = False
                    self.remaining_sources = []
                    self.cancel_work.set()
                if self.mode in {'search','queue'}:
                    summary = result.get('form_checks', {}) if self.mode == 'search' else result
                    self.preparation_remaining = max(0, self.preparation_remaining - summary.get('reviewed', 0))
                if result.get('form_checks', {}).get('coordinator_error') == 'ChatGPTUnavailable':
                    raise ChatGPTUnavailable('ChatGPT writer is unavailable.')
                if self.mode == 'search' and self.enabled:
                    self.remaining_sources = result['remaining_sources']
                    if not result.get('boards_succeeded') and result.get('provider_diagnostics'):
                        retries = [row['retry_at'] for row in result['provider_diagnostics'] if row.get('retry_at')]
                        self.notice = 'Sources unavailable for this search.'
                        if retries:
                            self.notice += ' Next provider retry at '+min(retries)+'.'
                elif self.mode == 'queue' and result.get('pending_documents'):
                    self.documents_checked = False
            except Exception as error:
                self.enabled = False
                if not self.cancel_work.is_set():
                    self.notice = ('Document preparation paused because ChatGPT is unavailable. Saved progress is preserved.'
                                   if isinstance(error, ChatGPTUnavailable) else
                                   'Work paused (' + type(error).__name__ + '). Saved progress is preserved.')
                    self.problem = self.notice
                    self.home_progress.notice(self.notice)
            self.activity.active_workers = 0
            self.activity.lanes = {key:lane for key,lane in self.activity.lanes.items()
                                   if lane.get('state') not in {'active','waiting','stalled'}}
        if self.browser_task and self.browser_task.done():
            task, self.browser_task = self.browser_task, None
            try:
                message = task.result()
                if isinstance(message,tuple) and message[0] is FORM_CAPACITY:
                    self.capacity_deferred.add(self.active_form)
                    self.form_attempts[self.active_form] = max(0,self.form_attempts.get(self.active_form,1)-1)
                    if message[1]:
                        self.form_retry_requests.add(self.active_form)
                elif message:
                    self.notice = message
                    if self.browser_operation=='prepare':self.home_progress.notice(message)
            except ValueError as error:
                self.notice = str(error)
                if self.browser_operation=='prepare':
                    self.problem = self.notice
                    self.home_progress.notice(self.notice)
            except Exception as error:
                self.notice = 'The browser step needs review (' + type(error).__name__ + '). Existing evidence is preserved.'
                if self.browser_operation=='prepare':
                    self.problem = self.notice
                    self.home_progress.notice(self.notice)
            self.browser_operation = ''
            self.active_form = ''
            self.invalidate_views()
        if not self.browser_task and self.pending_browser_action and not self.stopping:
            action, session = self.pending_browser_action
            self.pending_browser_action = None
            self._submit_browser(action,self._browser_action,action,session)
        if self.stopping or (self.work_task and not self.retain_forms):
            return
        retained = self.engine.db.retained_employer_sessions(self.owner) if self.retain_forms else []
        if not self.enabled and not retained and not getattr(getattr(self.engine, '_employer', None), 'browser', None):
            return
        now = time.monotonic()
        session = self._active_session()
        check_saved = self.enabled and not self.pause_work.is_set() and now >= self.next_check
        if not self.browser_task and now >= self.next_observation and (not check_saved or session):
            self.next_observation = now + 1
            if session and session['applicant_id']==self.owner:
                callback = self._observe if self._owned_browser(session) else self._recheck
                self._submit_browser('observe',callback,session)
            elif retained:
                self._submit_browser('observe',self._observe_retained,retained)
        if not check_saved:
            return
        self.next_check = now + 1
        return True

    def _schedule_saved_work(self, snapshot):
        since = self.engine.workspace.operational_since()
        pending = [row for row in snapshot['applications'] if self.legacy_preparation and self._is_active(row, since)
                   and ((row['application_id'] in self.form_retry_requests and row.get('form_retry_eligible'))
                        or (self.mode!='form' and row.get('automatic_form_pending')
                            and self.form_attempts.get(row['application_id'],0) < (2 if self.retain_forms else 1)))]
        browser_busy = self.browser_task or self._active_session()
        at_capacity = (self.retain_forms and len(self.engine.db.retained_employer_sessions(self.owner)) >=
                       self.engine.workspace.settings().retained_application_forms)
        if not at_capacity:
            self.capacity_deferred.clear()
        dispatchable = [row for row in pending if row['application_id'] not in self.capacity_deferred]
        if dispatchable and not browser_busy:
            dispatchable.sort(key=lambda row: (row['application_id'] not in self.form_retry_requests,
                self.form_attempts.get(row['application_id'],0),
                {'Strong Match': 0, 'Growth Opportunity': 1, 'Reach': 2, 'Super Reach': 3}.get(row.get('match_category'), 4)))
            app_id = dispatchable[0]['application_id']
            retry = app_id in self.form_retry_requests
            self.form_retry_requests.discard(app_id)
            self.form_attempts[app_id] = self.form_attempts.get(app_id,0)+1
            self._submit_browser('prepare', self._prepare, app_id, retry, not at_capacity)
        elif self.work_task:
            return
        elif snapshot['saved_documents_pending'] and self.preparation_remaining and not self.documents_checked and self.batch_id:
            self.mode = 'queue'
            self.documents_checked = True
            self.work_task = self.work.submit(self._work_batch, self.batch_id)
        elif self.remaining_sources and not browser_busy:
            self.documents_checked = False
            self.notice = 'Searching the next bounded batch.'
            next_batch=self.engine.start_discovery(self.owner,source=self.source,source_plan_from=self.batch_id)
            self._begin_search(next_batch, self.remaining_sources)
        elif pending and at_capacity:
            self.notice = 'The saved Chrome forms are at capacity. Close a finished form to continue automatic preparation.'
        elif not browser_busy:
            self.enabled = False
            if not self.notice.startswith('Sources unavailable'):
                self.notice = ('Preparation batch limit reached. Continue saved work for the next batch.'
                               if snapshot['saved_documents_pending'] and not self.preparation_remaining
                               else 'Saved work is up to date. Review the Applications queue.' if self.legacy_preparation
                               else 'Search finished. Claude checks the official postings next.')
            self.home_progress.notice(self.notice)

    def _snapshot(self, *, view_only=False):
        lanes = tuple(lane['job_id'] for lane in self.activity.lanes.copy().values()
                      if lane.get('state') in {'active', 'waiting', 'stalled'})
        return collect_snapshot(self.engine, self.owner, preparing_jobs=lanes, include_history=False, source_totals=False,
                                display_jobs=False,
                                check_pending=self.legacy_preparation and not view_only, include_statistics=not view_only,
                                documents_first=True)

    def pipeline_board(self):
        from .pipeline import board
        return self._cached_view('pipeline', lambda: board(self.engine, self.owner, protection=self.dashboard_protection()))

    def terminal_view(self):
        from .terminal import terminal
        search = self.engine.db.latest_discovery_batch(self.owner)
        funnel = self.state()['funnel']
        with self.lock:
            searching = bool(self.work_task and not self.work_task.done() and self.mode == 'search')
        name = (self.engine.db.profile(self.owner).name or '').split()
        view = self._cached_view(f'terminal:{searching}', lambda: terminal(
            self.engine, self.owner, protection=self.dashboard_protection(), searching=searching,
            search=dict(search) if search else None, user=name[0] if name else 'You'))
        view = {**view, 'metrics': dict(view['metrics'])}
        view['metrics'].update(discovered=funnel.get('discovered', 0), qualified=funnel.get('eligible', 0),
                               searched=bool(search))
        return view

    def view_stamp(self):
        from .dashboard_cache import workspace_stamp
        lanes = tuple((lane['job_id'], lane.get('state')) for lane in self.activity.lanes.copy().values())
        return workspace_stamp(self.engine, self.owner), self.view_generation, lanes

    def invalidate_views(self):
        self.view_generation += 1

    def _cached_view(self, name, loader):
        stamp = self.view_stamp()
        with self.view_lock:
            saved = self.view_cache.get(name)
            if saved and saved[0] == stamp and time.monotonic() < saved[1]:
                return saved[2]
            result = loader()
            # Any saved change moves the stamp. The age limit only covers what depends on the clock or on
            # running work, so an idle dashboard does not rebuild on every poll.
            keep = 8 if self.work_task or self.browser_task or self.legacy_preparation else 60
            self.view_cache[name] = (stamp, time.monotonic() + keep, result)
            return result

    def dashboard_protection(self):
        from .application_queue import submission_protection
        return self._cached_view('protection', lambda: submission_protection(self.engine, self.owner))

    def _view_snapshot(self):
        def load():
            snapshot = self._snapshot(view_only=True)
            return snapshot, self._present_rows(snapshot['applications'], protection=self.dashboard_protection())
        return self._cached_view('applications', load)

    def rows(self):
        return self._view_snapshot()[1]

    @staticmethod
    def _predates_workspace(row, since):
        field = 'discovery_batch_created_at' if row.get('candidate') else 'application_created_at'
        return bool(since and row.get(field, '') < since)

    def _is_active(self, row, since):
        return (not self._predates_workspace(row, since) or
                (not row.get('candidate') and not row.get('receipt')
                 and row.get('queue_note', {}).get('operational_restored_for') == since))

    def _present_rows(self, rows, *, protection=None):
        from .review_queue import review_rows
        projected = []
        for original in rows:
            row = dict(original)
            app_id = row['application_id']
            if row.get('automatic_form_pending') and (not self.legacy_preparation or self.retain_forms and (not self.enabled or
                    self.mode=='form' or self.form_attempts.get(app_id,0)>=2 and app_id!=self.active_form)):
                row.update(automatic_form_pending=False,status='Session Expired' if row.get('session_state') else 'Deferred')
            value = present_application(row)
            if self.retain_forms and not (row.get('archived') or row.get('receipt')):
                if app_id==self.active_form and row['status'] not in {'UNKNOWN','Confirmation pending'}:
                    value.update(display_status='Preparing',status='Preparing',preparation_active=True,
                                 progress_stage=self.form_stage,next_copy=self.form_stage)
                elif self.retrieving_listing and self.retrieving_listing==row.get('listing_id') and row['status'] not in {'UNKNOWN','Confirmation pending'}:
                    value.update(display_status='Preparing',status='Preparing',preparation_active=True,
                                 progress_stage='Retrieving posting',next_copy='Looking up the exact employer posting.')
                elif row.get('automatic_form_pending') or app_id in self.form_retry_requests:
                    value.update(display_status='Pending Form Preparation',automatic_form_pending=True,
                                 progress_stage='Queued · Waiting for a Chrome slot' if app_id in self.capacity_deferred else 'Queued · Application form',
                                 next_copy='Queued for the employer browser worker.')
                elif row.get('candidate') and self.enabled and self.preparation_remaining and row.get('queued_documents'):
                    value.update(display_status='Preparing',progress_stage='Queued · Document preparation',
                                 next_copy='Queued for resume and cover letter preparation.')
                elif row.get('preparation_active'):
                    lane=next((lane for lane in self.activity.lanes.copy().values() if lane.get('job_id')==row['job_id']),{})
                    value['progress_stage']=lane.get('stage') or 'Preparing documents'
                    value['next_copy']=value['progress_stage']
            projected.append(value)
        presented = review_rows(self.engine, self.owner, projected, protection=protection)
        since = self.engine.workspace.operational_since()
        for row in presented:
            row['historical'] = not self._is_active(row, since)
            row['from_history'] = self._predates_workspace(row, since)
            row['can_restore'] = row['historical'] and row.get('review_level') == 'Documents Ready'
            if row['historical'] or not self.legacy_preparation:
                row['can_retry_form'] = False
            if (self.legacy_preparation and not row['historical'] and self.retain_forms
                    and not row.get('archived') and row['status']=='UNKNOWN'):
                with self.engine.db.connect() as conn:
                    candidate = self.engine.db.unsubmitted_recovery_candidate(conn,row['application_id'],self.owner)
                if candidate:
                    row['unsubmitted_recovery_session'] = candidate['id']
        return presented

    def applications_state(self, *, history=False, every=False):
        snapshot, rows = self._view_snapshot()
        session = self._active_session()
        return {'legacy_preparation': self.legacy_preparation,
                'rows': [row for row in rows if every or row['from_history' if history else 'historical'] == history],
                'totals': {'current': sum(not row['historical'] and not row.get('archived') for row in rows),
                           'history': sum(row['from_history'] for row in rows), 'all': len(rows)},
                'browser': {'active': bool(session), 'released': snapshot['active_browser_released'],
                    'application': session['application_id'] if session and session['applicant_id'] == self.owner else ''},
                'status': 'Running' if self.work_task or self.browser_task else 'Idle'}

    def row(self, app_id):
        row = next((row for row in self.rows() if row['application_id'] == app_id), None)
        if not row:
            raise ValueError('The selected application is no longer available in this workspace.')
        return row

    def refresh_folder(self, app_id):
        try:
            return sync_package(self.engine,self.owner,self.row(app_id))
        except (OSError, ValueError, sqlite3.Error):
            return None  # Saved originals and recorded outcomes remain authoritative.

    def retry_preparation(self, app_id, run_id):
        self.require_legacy_preparation()
        with self.lock:
            if self.row(app_id)['historical']:
                raise ValueError('Historical preparation is parked. Review the saved failure in History.')
            if self.enabled or self.work_task or self.browser_task or self._active_session():
                raise ValueError('Wait for the current work or employer session to finish before retrying documents.')
            app = self.engine.db.application(app_id, self.owner)
            if app['status'] != 'FAILED' or app['latest_run_id'] != run_id:
                raise ValueError('Select the latest failed document preparation run.')
            self.problem = ''
            self.notice = 'Retrying the selected application’s resume and cover letter.'
            self.mode = 'retry'
            self.work_task = self.work.submit(self._retry_preparation, app_id, run_id)

    def improve_tailoring(self, app_id, run_id):
        self.require_legacy_preparation()
        with self.lock:
            if self.enabled or self.work_task or self.browser_task or self._active_session():
                raise ValueError('Wait until the workspace and employer browser are idle.')
            upgrade = self.engine.tailoring_upgrade(self.owner,app_id)
            if not upgrade or upgrade[0]!=run_id:
                raise ValueError('A verified full posting is required for this upgrade.')
            self.problem = ''
            self.notice = 'Preparing documents from the full employer posting.'
            self.mode = 'retry'
            self.work_task = self.work.submit(self._improve_tailoring,app_id,run_id)

    def _improve_tailoring(self, app_id, run_id):
        options = {'writer':self.writer} if self.writer else {}
        finished = self.engine.improve_tailoring(self.owner,app_id,run_id,progress=self._progress,**options)
        self.refresh_folder(app_id)
        with self.lock:
            self.notice = ('Full-posting documents are ready.' if finished else 'The previous validated documents are still available.')
            self.home_progress.notice(self.notice)
        return {}

    def _retry_preparation(self, app_id, run_id):
        options = {'writer': self.writer} if self.writer else {}
        try:
            result = self.engine.retry_failed_preparation(self.owner, app_id, run_id, progress=self._progress, **options)
        except ChatGPTUnavailable:
            raise
        except (ValueError, RuntimeError) as error:
            with self.lock:
                self.notice = 'Document retry needs attention. Open the application for validation details.'
                self.problem = self.notice
                self.activity.update({'stage': 'Document retry failed', 'message': self.notice})
                if self.engine.db.application(app_id,self.owner)['latest_run_id'] == run_id:
                    self.notice = str(error)
            return {}
        with self.lock:
            self.notice = ('Validated resume and cover letter are ready for review.' if result['status'] == 'READY'
                           else 'The documents were created and need validation review before use.')
        return {}

    def pursuit(self, app_id, action, *, reason=''):
        with self.lock:
            if self.work_task or (self.browser_task and self.browser_operation == 'prepare'):
                raise ValueError('Wait for the current preparation work to finish.')
            self.engine.queue_disposition(self.owner,self.row(app_id),action,reason=reason)
        return self.refresh_folder(app_id) is not None

    def restore(self, app_id):
        with self.lock:
            if self.enabled or self.work_task or self.browser_task or self._active_session():
                raise ValueError('Wait until the workspace is idle before restoring an application.')
            # Re-read posting, duplicate and document protection before allowing a restore.
            self.invalidate_views()
            row = self.row(app_id)
            if not row['can_restore']:
                raise ValueError('Only a historical package that passes the current posting and document checks can be restored.')
            db = self.engine.db
            db.save_queue_note(self.owner, 'job:' + row['job_id'], job_id=row['job_id'],
                               details={'operational_restored_for': self.engine.workspace.operational_since()})
            self.invalidate_views()

    def history_activity(self, offset):
        since = self.engine.workspace.operational_since()
        with self.engine.db.connect() as connection:
            rows = connection.execute('''SELECT created_at, company, title, stage, message FROM (
                SELECT e.created_at AS created_at, j.company, j.title, e.stage, e.message, 0 AS origin, e.id
                FROM events e JOIN applications a ON a.id=e.application_id
                JOIN jobs j ON j.id=a.job_id
                WHERE a.applicant_id=? AND a.created_at<?
                UNION ALL
                SELECT e.created_at, j.company, j.title, e.state, e.step, 1, e.id
                FROM employer_session_events e JOIN employer_sessions s ON s.id=e.session_id
                JOIN applications a ON a.id=s.application_id
                JOIN jobs j ON j.id=a.job_id
                WHERE a.applicant_id=? AND a.created_at<?)
                ORDER BY created_at DESC, origin, id DESC LIMIT 41 OFFSET ?''',
                (self.owner, since, self.owner, since, offset)).fetchall()
        return {'events': [dict(row) for row in rows[:40]], 'next': len(rows) > 40, 'offset': offset}

    def state(self):
        # The snapshot reads SQLite. Do not hold the control lock across that read.
        snapshot, all_rows = self._view_snapshot()
        rows = [row for row in all_rows if not row['historical']]
        session = self._active_session()
        own = session and session['applicant_id'] == self.owner
        search = snapshot['batch']
        def home_projection():
            from .preparation_workers import pending_document_rows
            protection = self.dashboard_protection()
            decisions = list(preparation_decisions(self.engine,self.owner,search,snapshot['jobs'],protection=protection)) if search else []
            summary = dict(snapshot['summary'])
            if search:
                with self.engine.db.connect() as connection:
                    summary['raw_postings'] = connection.execute('''SELECT COALESCE(SUM(json_extract(result_json,'$.raw_count')),0)
                        FROM discovery_fetches WHERE batch_id=? AND error IS NULL''',(search['id'],)).fetchone()[0]
            funnel = preparation_funnel(self.engine,self.owner,search,summary,snapshot['jobs'],decisions=decisions)
            prefs = self.engine.db.profile(self.owner).search_preferences
            pending = bool(self.legacy_preparation and search and prefs.automatic_document_preparation and self.engine.workspace.settings().preparation_enabled
                           and pending_document_rows(self.engine,search['id'],self.owner,prefs,protection=protection,
                                                     documents_first=True,batch_only=True))
            from .job_search import search_plan
            plan = search_plan(prefs, operational=True).sources
            sources = {'alerts': sorted({spec.board for spec in plan if spec.source == 'job_alert'}),
                       'nyc': any(spec.source == 'nyc' for spec in plan)}
            if search and 'linkedin' in sources['alerts']:
                linkedin = next(spec for spec in plan if spec.source=='job_alert' and spec.board=='linkedin')
                fetch = self.engine.db.discovery_fetch(search['id'], linkedin.cache_key)
                if fetch and fetch['result_json']:
                    alert_result = json.loads(fetch['result_json'])
                    sources['linkedin_status'] = alert_result.get('status','')
                    sources['linkedin_retained'] = alert_result.get('intake', {}).get('retained', 0)
            statistics = {} if self.engine.workspace.operational_since() else self.engine.application_statistics(self.owner)
            return funnel, recent_results(rows,decisions), pending, statistics, sources
        funnel, results, pending, statistics, sources = self._cached_view('home', home_projection)
        prefs = SearchPreferences.model_validate_json(search['preferences_json']) if search else None
        details = json.loads(session['details_json']) if own else {}
        summary = details.get('preparation_summary') or {}
        owning_row = next((row for row in rows if row['application_id']==session['application_id']),{}) if own else {}
        browser = {'active': bool(session), 'application': session['application_id'] if own else '',
                   'retained': sum(bool(row.get('retained_form') and row.get('session_available')) for row in rows),
                   'confirmed': owning_row.get('display_status')=='Applied',
                   'review_level': owning_row.get('review_level'),
                   'released': snapshot['active_browser_released'], 'label': snapshot['active_browser_label'],
                   'attention': snapshot['active_browser_attention'] or (session['step'] if own and session['state']=='BLOCKED' else ''),
                   'attachments': (summary.get('verified_attachments') if 'verified_attachments' in summary else
                                   sum(bool(item.get('verified_in_current_form',True)) for item in details.get('attachments',[]))) if own else None,
                   'remaining': [item['label'] for item in details.get('remaining_actions',details.get('questions',[])) if item.get('label')][:4],
                   'required_remaining': summary.get('remaining_required')}
        with self.lock:
            work_active = bool(self.work_task and not self.work_task.done())
            browser_active = bool(self.browser_operation == 'prepare' and self.browser_task and not self.browser_task.done())
            running = work_active or browser_active
            status = 'Stopping' if self.stopping or (running and self.cancel_work.is_set()) else 'Paused' if self.pause_work.is_set() else 'Running' if running else 'Idle'
            discovery = bool(work_active and self.mode == 'search' and status == 'Running' and not self.home_progress.search.get('complete'))
            counts = dashboard_counts(rows, discovery_active=discovery)
            from .review_queue import REVIEW_LEVELS, REVIEW_TOTAL
            counts.update({level: sum(row.get('review_level') == level for row in rows) for level in REVIEW_LEVELS})
            counts[REVIEW_TOTAL] = sum(counts[level] for level in REVIEW_LEVELS)
            notice = self.notice
            problem = self.problem or browser['attention'] or (search.get('error') if search and search['status']=='FAILED' and not work_active else '') or ''
            browser['can_close_preparation'] = bool(own and self._owned_browser(session) and not browser['released'])
            home = self.home_progress.snapshot(self.activity,work_active=work_active,browser_active=browser_active,
                browser=browser,status=status,search_status=search['status'] if search else '',problem=problem,
                limit=prefs.discovery_batch_limit if prefs else None,document_limit=snapshot['preparation_worker_limit'],
                blocked=bool(self.problem or browser['attention']))
            if (status == 'Idle' and not session and search and search['status'] in {'COMPLETED','FAILED'}
                and not funnel['forms'] and (not notice or notice.startswith('Saved work is up to date.'))):
                notice = f"{funnel['eligible']} broadly eligible in the last search." + (
                    ' No employer forms prepared.' if self.legacy_preparation else ' Claude checks the official postings next.')
            return {'counts': counts, 'status': status, 'mode': self.mode if self.enabled else '', 'notice': notice,
                    'search': search['status'] if search else '', 'statistics': statistics,
                    'funnel': funnel, 'sources': sources,
                    'legacy_preparation': self.legacy_preparation,
                    'saved_work': bool(pending or self.legacy_preparation and any(r.get('automatic_form_pending')
                        and self._is_active(r, self.engine.workspace.operational_since()) for r in snapshot['applications'])),
                    'browser': browser, 'home':home, 'home_results':results,
                    'activity': {'stage': self.activity.stage, 'counts': dict(self.activity.counts),
                                 'workers': self.activity.active_workers, 'limit': self.activity.batch_limit,
                                 'pending': self.activity.queue_length, 'lanes': self.activity.lane_lines(status == 'Running'),
                                 'recent': list(self.activity.recent)}, 'rows': rows}

    def _pause_for_shutdown(self):
        self.enabled = False
        self.remaining_sources = []
        self.suspend_search.set()
        self.cancel_work.set()
        self.pause_work.clear()
        self.mail.suspend(True)

    def dashboard_detached(self):
        """Drain ordinary work, but retain ownership of a protected employer form."""
        with self.lock:
            if not self.dashboard_absent:
                self.dashboard_absent = True
                self._pause_for_shutdown()
            session = self._active_session()
            if session and not self.browser_task and not self._owned_browser(session):
                session = reconcile(self.engine, session['applicant_id'])
            if session or self.browser_task or self.engine.db.retained_employer_sessions(self.owner):
                self.notice = ('Dashboard kept open for the employer form. Finish it in Chrome, '
                               'then reopen or close the Job Engine dashboard.')
                return False
            self.stopping = True
            return True

    def dashboard_connected(self):
        with self.lock:
            if self.dashboard_absent and not self.stopping:
                self.dashboard_absent = False
                self.mail.suspend(False)

    def request_shutdown(self):
        with self.lock:
            if self._active_session() or self.browser_task or self.engine.db.retained_employer_sessions(self.owner):
                raise ValueError('Preserve the existing employer form. Close it in Chrome, recheck the browser, and stop again.')
            self.stopping = True
            self._pause_for_shutdown()

    def shutdown(self):
        self.finished.set()
        self.coordinator.join()
        self.mail.close()
        self.browser.submit(self._stop_browser_runtime).result()
        self.browser.shutdown(wait=True)
        self.work.shutdown(wait=True)

    def _stop_browser_runtime(self):
        if self.browser_runtime:
            self.browser_runtime.stop()
            self.browser_runtime = None
