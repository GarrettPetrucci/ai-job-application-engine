"""Private Windows loopback interface for the existing engine."""
from base64 import b64decode
import binascii
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from select import select
import secrets
import shutil
import subprocess
from threading import Event, Lock, Thread
from time import monotonic, sleep
from urllib.parse import parse_qs, unquote, urlsplit

from .application_queue import document_folder, document_paths
from .dashboard_workflow import DashboardWorkflow
from .dashboard_lifecycle import DashboardPresence, DashboardRendezvous, IDENTIFIER
from .dashboard_settings import read_settings, save_settings
from .discovery import canonical_url
from .manual_opportunity import public_link
from .employer_confirmation import confirmation_routes, record_confirmation
from .email_confirmation import record_reported_confirmation, review_confirmation_email
from .receipts import record_receipt
from . import review_answers, saved_documents
from .pipeline import pod_detail
from .gui_presentation import application_matches
from .posting_review import POSTING_HOLDS
from .review_queue import REVIEW_TOTAL
from .search_results import SearchResults


STATIC = Path(__file__).with_name('dashboard_static')
ASSETS = {'/': ('index.html', 'text/html'), '/app.css': ('app.css', 'text/css'),
          '/settings.js': ('settings.js', 'application/javascript'),
          '/terminal.js': ('terminal.js', 'application/javascript'),
          '/review-queue.js': ('review-queue.js', 'application/javascript'), '/terminal.css': ('terminal.css', 'text/css'),
          '/terminal-art.js': ('terminal-art.js', 'application/javascript'),
          '/terminal.png': ('terminal.png', 'image/png'),
          '/app.js': ('app.js', 'application/javascript'), '/search-results.js': ('search-results.js', 'application/javascript')}
ROW_FIELDS = ('application_id', 'company', 'title', 'location', 'salary', 'match_category', 'display_status',
              'archived', 'candidate', 'documents_generated', 'session_available', 'handoff_released',
              'preparation_summary', 'can_record_confirmation', 'automatic_form_pending', 'review_level',
              'review_documents', 'review_destination', 'posting_checked_at', 'historical', 'can_restore',
              'progress_stage','can_retry_form','retained_form','unsubmitted_recovery_session')
APPLICATION_PAGE_SIZE = 50


def _filters(row):
    filters = [label for label in ('All', 'In Progress', 'Needs Attention', 'Applied') if application_matches(row, label)]
    if row.get('review_level'):
        filters.extend((REVIEW_TOTAL, row['review_level']))
    if row['display_status']=='Confirmation pending':
        filters.append('Confirmation pending')
    if row.get('archived') or row['display_status'] == 'Deferred':
        filters.append('Archived/Deferred')
    if row['display_status'] == 'Not Pursuing':
        filters.append('Not Pursuing')
    if not row.get('archived') and row['display_status']=='Manual Completion':
        filters.append('Manual Completion')
    if not row.get('archived') and row['display_status'] in POSTING_HOLDS:
        filters.append(row['display_status'])
    return filters


def _public_row(row):
    review = (row.get('queue_note') or {}).get('confirmation_review') or {}
    return {**{key: row.get(key) for key in ROW_FIELDS}, 'filters': _filters(row),
            'email_review_id':review.get('message_id_sha256')}


def _application_detail(workflow, app_id):
    row = workflow.row(app_id)
    upgrade = workflow.engine.tailoring_upgrade(workflow.owner,app_id) if workflow.legacy_preparation and not (row.get('candidate') or row.get('historical') or row.get('receipt')) else None
    source_url,source_name=row.get('source_url',''),row.get('source_name','')
    posting = {}
    with workflow.engine.db.connect() as conn:
        if not row.get('candidate') and not row.get('history_database'):
            bound = conn.execute('''SELECT o.payload_json,
                json_extract(r.configuration_json,'$.preparation_context.qualification.score') AS score
                FROM applications a JOIN runs r ON r.id=a.latest_run_id
                LEFT JOIN job_observations o ON o.id=json_extract(r.configuration_json,'$.source_observation_id')
                AND o.job_id=a.job_id WHERE a.id=? AND a.applicant_id=?''',(app_id,workflow.owner)).fetchone()
            if bound:
                posting = json.loads(bound['payload_json'] or '{}')
                posting['score'] = bound['score']
        if row.get('job_id') and not source_url:
            observation=conn.execute('''SELECT o.payload_json FROM batch_jobs b JOIN discovery_batches d ON d.id=b.batch_id
                JOIN job_observations o ON o.id=b.observation_id WHERE d.applicant_id=? AND b.job_id=?
                AND json_extract(o.payload_json,'$.provenance.discovery_url') IS NOT NULL
                ORDER BY d.created_at DESC LIMIT 1''',(workflow.owner,row['job_id'])).fetchone()
            if observation:
                provenance=json.loads(observation[0]).get('provenance',{})
                source_url,source_name=provenance.get('discovery_url',''),provenance.get('discovery_source','')
        history = [] if row.get('candidate') or row.get('history_database') else [dict(event) for event in conn.execute('''
            SELECT e.state, e.step, e.created_at FROM employer_session_events e
            JOIN employer_sessions s ON s.id=e.session_id
            WHERE s.application_id=? AND s.applicant_id=? ORDER BY e.created_at DESC LIMIT 18''', (app_id, workflow.owner))]
        submissions = [] if row.get('candidate') or row.get('history_database') else [dict(event) for event in conn.execute('''
            SELECT h.status, h.created_at FROM submission_history h JOIN applications a ON a.id=h.application_id
            WHERE a.id=? AND a.applicant_id=? ORDER BY h.created_at DESC LIMIT 10''', (app_id, workflow.owner))]
        failure = conn.execute('''SELECT r.id,r.validation_json,r.error,
            EXISTS(SELECT 1 FROM processing_queue q WHERE q.applicant_id=a.applicant_id AND q.job_id=a.job_id
                AND q.status='FAILED' AND q.batch_id=json_extract(r.configuration_json,'$.preparation_context.discovery_batch_id')
                AND q.observation_id=json_extract(r.configuration_json,'$.source_observation_id')) AS queue_matches
            FROM applications a JOIN runs r ON r.id=a.latest_run_id
            WHERE a.id=? AND a.applicant_id=? AND a.status='FAILED' AND r.status='FAILED' ''',
            (app_id, workflow.owner)).fetchone()
    receipt = row.get('receipt') or {}
    reference=None
    if source_url:
        allowed={'jobicy.com':'Jobicy','www.jobicy.com':'Jobicy','remotive.com':'Remotive',
                 'www.remotive.com':'Remotive','adzuna.com':'Jobs by Adzuna','www.adzuna.com':'Jobs by Adzuna',
                 'himalayas.app':'Himalayas','data.cityofnewyork.us':'NYC Open Data',
                 'linkedin.com':'LinkedIn','www.linkedin.com':'LinkedIn','indeed.com':'Indeed','www.indeed.com':'Indeed',
                 'glassdoor.com':'Glassdoor','www.glassdoor.com':'Glassdoor',
                 'ziprecruiter.com':'ZipRecruiter','www.ziprecruiter.com':'ZipRecruiter'}
        try:
            source_url=canonical_url(source_url)
            name=allowed.get(urlsplit(source_url).hostname)
            if name and (name==source_name or source_name==name+' job alert'):
                reference={'url':source_url,'name':name}
            elif posting.get('provenance',{}).get('applicant_import') and public_link(source_url):
                reference={'url':source_url,'name':'Applicant-supplied listing'}
        except ValueError:
            pass
    pending = row['display_status']=='Confirmation pending'
    manual=row.get('manual_destination')
    if pending or row.get('review_level') or row.get('archived') or not manual or not public_link(manual.get('url')):manual=None
    report = row.get('queue_note',{}).get('submission_report',{})
    review = row.get('queue_note',{}).get('confirmation_review',{})
    diagnostics = None
    if failure:
        hard = [item for item in json.loads(failure['validation_json'] or '{}').get('issues', []) if item.get('severity') == 'HARD_FAIL']
        retryable = (workflow.legacy_preparation and failure['queue_matches'] and not row.get('archived') and not row.get('historical') and not row.get('has_submission_attempt')
                     and not row.get('receipt') and not pending)
        diagnostics = {'run': failure['id'], 'retryable': bool(retryable), 'issues': [
            {key: str(item.get(key) or '')[:800] for key in ('rule','message','quote')} for item in hard[:8]],
            'reason': str(failure['error'] or '')[:800],
            'next': ('Review the existing failure details.' if not retryable else
                     'Review the highlighted claims and retry only this application’s documents.' if hard else
                     'Check the writing provider, approved template, and document renderer before retrying.')}
    manual_receipt = True if pending else row.get('can_record_confirmation',False)
    return {**{key: row.get(key) for key in ROW_FIELDS}, 'next': row['next_copy'], 'match': row.get('match', ''),
            'job_description':posting.get('description',''), 'fit_score':posting.get('score'),
            'can_record_confirmation':manual_receipt,
            'email_review':{key: review[key] for key in ('sender_domain','received_at','reasons','can_confirm','message_id_sha256')}
                           if pending and review.get('message_id_sha256') else None,
            'discovery_reference':reference,
            'manual_destination':manual,
            'completed_fields':row.get('completed_fields',[]),
            'completed_attachments':row.get('completed_attachments',[]),
            'cover_letter_requested':row.get('cover_letter_requested'),
            'historical_preparation_summary':row.get('historical_preparation_summary',{}),
            'preparation_failure':diagnostics,
            'issues': row.get('current_issues', []), 'history': history, 'submissions': submissions,
            'pursuit_reason':row.get('pursuit_reason',''),
            'can_report_submission':bool(row.get('review_level') and not row.get('session_available')),
            'tailoring_upgrade_run':upgrade[0] if upgrade else None,
            'technical': {'saved_status': row['status'], 'reference': row['application_id'], 'confirmed_at': row.get('confirmed_at'),
                          'receipt': receipt.get('receipt_id'), 'source': receipt.get('confirmation_source'),
                          'export_pending': bool(row.get('export_pending'))}}


def _document_preview(path):
    from docx import Document
    document = Document(path)
    return {'name': path.name, 'paragraphs': [{'text': p.text, 'style': p.style.name} for p in document.paragraphs if p.text.strip()],
            'tables': [[[c.text for c in row.cells] for row in table.rows] for table in document.tables]}


def _session_token(workspace):
    """Kept with the private data so an open tab still works after a restart. Delete the file to sign tabs out."""
    path = workspace.path('dashboard-session.txt')
    try:
        saved = path.read_text(encoding='ascii').strip()
        if re.fullmatch(r'[\w-]{43}', saved):
            return saved
    except (OSError, UnicodeError):
        pass
    token = secrets.token_urlsafe(32)
    path.write_text(token, encoding='ascii')
    return token


class DashboardServer(ThreadingHTTPServer):
    def __init__(self, workflow, port=8765, *, presence=None, rendezvous=None):
        super().__init__(('127.0.0.1', port), DashboardRequest)
        self.workflow = workflow
        self.search_results = SearchResults(workflow.engine, workflow.owner, review_rows=workflow.rows,
                                            stamp=workflow.view_stamp, protection=workflow.dashboard_protection)
        self.token = _session_token(workflow.engine.workspace)
        self.host = '127.0.0.1:' + str(self.server_port)
        self.origin = 'http://' + self.host
        self.actions = Lock()
        self.presence, self.rendezvous = presence, rendezvous
        self.closing = Event()

    @property
    def launch_url(self):
        if self.presence:
            return self.origin + '/#launch=' + self.presence.grant()
        return self.origin + '/#session=' + self.token

    def monitor_tabs(self):
        while not self.closing.wait(.5):
            with self.actions:
                if self.workflow.stopping:
                    return
                if self.presence.expired() and self.workflow.dashboard_detached():
                    break
        else:
            return
        self.shutdown()


class DashboardRequest(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, *_):
        pass  # Requests may contain private evidence. Never write request data to a log.

    def _reply(self, status, payload, content_type='application/json', name=None):
        if isinstance(payload, dict):
            payload = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        if payload is not None:
            self.send_header('Content-Length', str(len(payload)))
        else:
            self.send_header('Connection', 'close')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        if name:
            from urllib.parse import quote
            self.send_header('Content-Disposition', "attachment; filename*=UTF-8''" + quote(name))
        try:
            self.end_headers()
            if payload is not None:
                self.wfile.write(payload)
        except (ConnectionError, TimeoutError):
            # A tab can close or navigate away while a read is in flight.
            pass

    def _check_origin(self, *, write=False):
        if self.headers.get_all('Host') != [self.server.host]:
            self._reply(403, {'error': 'Use the original loopback dashboard address.'})
            return False
        origins = self.headers.get_all('Origin')
        if (write or origins) and origins != [self.server.origin]:
            self._reply(403, {'error': 'This action must originate in the local dashboard.'})
            return False
        return True

    def _authorize(self):
        supplied = self.headers.get_all('Authorization') or []
        if len(supplied) != 1 or not secrets.compare_digest(supplied[0].encode('utf-8'), ('Bearer ' + self.server.token).encode()):
            self._reply(401, {'error': 'Open the private dashboard tab from the launcher.'})
            return False
        return True

    def _input(self):
        if self.headers.get_content_type() != 'application/json' or self.headers.get('Transfer-Encoding'):
            raise ValueError('Expected a JSON dashboard action.')
        values = self.headers.get_all('Content-Length')
        if not values or len(values) != 1 or not values[0].isdecimal() or not 1 <= int(values[0]) <= 16_010_000:
            raise ValueError('The request exceeds the supported confirmation attachment size.')
        data = json.loads(self.rfile.read(int(values[0])))
        if not isinstance(data, dict):
            raise ValueError('Expected a JSON dashboard action.')
        return data

    def do_GET(self):
        if not self._check_origin():
            return
        path = urlsplit(self.path).path
        if path in ASSETS:
            filename, content_type = ASSETS[path]
            self._reply(200, (STATIC / filename).read_bytes(),
                        content_type if content_type.startswith('image/') else content_type + '; charset=utf-8')
            return
        if not self._authorize():
            return
        if path == '/api/tab-presence' and self.server.presence:
            self._tab_presence()
            return
        workflow = self.server.workflow
        try:
            if path == '/api/pipeline':
                self._reply(200, {**workflow.pipeline_board(), 'legacy_preparation': workflow.legacy_preparation})
                return
            if path == '/api/terminal':
                self._reply(200, {**workflow.terminal_view(), 'legacy_preparation': workflow.legacy_preparation})
                return
            if path == '/api/review-queue':
                self._reply(200, review_answers.queue(workflow.engine, workflow.owner))
                return
            if path == '/api/submitted-documents':
                self._reply(200, saved_documents.listing(workflow.engine, workflow.owner))
                return
            if saved := re.fullmatch(r'/api/submitted-documents/([0-9a-f-]{36})/([^/]{1,300})', path):
                name, body = saved_documents.document(workflow.engine, workflow.owner, saved[1], unquote(saved[2]))
                self._reply(200, body, 'application/octet-stream', name=name)
                return
            if pod := re.fullmatch(r'/api/pipeline/pod/([0-9a-f-]{36})', path):
                self._reply(200, pod_detail(workflow.engine, workflow.owner, pod[1],
                                            protection=workflow.dashboard_protection()))
                return
            if path == '/api/search-results' or path.startswith('/api/search-results/'):
                self._search_results(path)
                return
            if path=='/api/settings':
                preferences_only = parse_qs(urlsplit(self.path).query).get('scope') == ['preferences']
                self._reply(200,read_settings(workflow,include_mail=not preferences_only))
                return
            if path=='/api/settings/gmail':
                self._reply(200,workflow.mail.status())
                return
            if path=='/api/history/activity':
                params = parse_qs(urlsplit(self.path).query)
                offset = max(0, min(1_000_000, int(params.get('offset', ['0'])[0])))
                self._reply(200, workflow.history_activity(offset))
                return
            if path in {'/api/state', '/api/applications'}:
                params = parse_qs(urlsplit(self.path).query)
                history_view = path == '/api/applications' and params.get('scope') == ['history']
                every = path == '/api/applications' and params.get('scope') == ['all']
                category = params.get('filter', ['All'])[0][:32]
                query = params.get('query', [''])[0][:120].strip().casefold()
                offset = max(0, min(1_000_000, int(params.get('offset', ['0'])[0])))
                state = (workflow.applications_state(history=history_view, every=every)
                         if path == '/api/applications' else workflow.state())
                state['environment'] = workflow.engine.workspace.environment.upper()
                all_rows = state['rows']
                state['browser']['confirmed'] = any(row['application_id']==state['browser']['application']
                    and row['display_status']=='Applied' for row in all_rows)
                if path == '/api/state':
                    # Every confirmed record, including earlier and archived ones: the same ones Home counts.
                    state['applied_total'] = sum(row['display_status']=='Applied' for row in workflow.rows())
                if path == '/api/state' and params.get('scope') == ['home']:
                    state.pop('activity',None)
                    state.update(page={'offset':0,'size':APPLICATION_PAGE_SIZE,'total':0},rows=[])
                    self._reply(200,state)
                    return
                def shown(row, wanted):
                    # A confirmed application stays under Applied even after it is archived.
                    return ((history_view or every) and wanted == 'All' or wanted in _filters(row)
                            or wanted == 'Applied' and row['display_status'] == 'Applied')
                matched = [row for row in all_rows if shown(row, category)
                           and query in (row['company']+' '+row['title']).casefold()]
                if path == '/api/applications':
                    state['filter_counts'] = {name: sum(shown(row, name) for row in all_rows) for name in
                        ('All', 'Ready for My Review', 'Applied', 'Needs Attention', 'Confirmation pending', 'Archived/Deferred')}
                offset = min(offset, max(0, (len(matched)-1)//APPLICATION_PAGE_SIZE)*APPLICATION_PAGE_SIZE)
                state['page'] = {'offset':offset,'size':APPLICATION_PAGE_SIZE,'total':len(matched)}
                state['rows'] = [_public_row(row) for row in matched[offset:offset+APPLICATION_PAGE_SIZE]]
                self._reply(200, state)
                return
            match = re.fullmatch(r'/api/application/([^/]{1,330})(?:/(resume|cover_letter)/(preview|download|path))?', path)
            app_id = unquote(match[1]) if match else ''
            if not re.fullmatch(r'[A-Za-z0-9_:-]{1,110}', app_id):
                self._reply(404, {'error': 'This dashboard route does not exist.'})
                return
            _, kind, operation = match.groups()
            if not kind:
                self._reply(200, _application_detail(workflow, app_id))
                return
            document = document_paths(workflow.engine, workflow.owner, workflow.row(app_id), readable=False).get(kind)
            if not document or document.suffix.lower() != '.docx':
                raise ValueError('The selected document is unavailable.')
            if operation == 'preview':
                self._reply(200, _document_preview(document))
            elif operation == 'path':
                self._reply(200, {'path': str(document.resolve())})
            else:
                self._reply(200, document.read_bytes(), 'application/vnd.openxmlformats-officedocument.wordprocessingml.document', document.name)
        except (ValueError, OSError, KeyError):
            self._reply(404, {'error': 'The saved application or document is unavailable.'})
        except Exception:
            self._reply(500, {'error': 'The dashboard could not read the saved state. Try refreshing.'})

    def _search_results(self, path):
        results = self.server.search_results

        try:
            params = parse_qs(urlsplit(self.path).query, max_num_fields=16)

            def param(name, default=''):
                return params.get(name, [default])[0]

            history = param('scope') == 'history'
            if path == '/api/search-results/batches':
                self._reply(200, results.batches(int(param('offset', '0')), history=history))
            elif path == '/api/search-results':
                self._reply(200, results.page(param('batch')[:110], param('view'), param('query')[:120],
                                             param('sort'), param('direction') == 'desc', int(param('offset', '0')),
                                             history=history))
            elif match := re.fullmatch(r'/api/search-results/([A-Za-z0-9_-]{1,110})/([A-Za-z0-9_-]{1,110})', path):
                mode = param('evidence')
                self._reply(200, results.detail(*match.groups(), evidence_mode=mode if mode in {'summary','only'} else 'full'))
            else:
                self._reply(404, {'error': 'This Search Results route does not exist.'})
        except (ValueError, KeyError):
            self._reply(404, {'error': 'The saved batch or job is unavailable.'})

    def _tab_presence(self):
        # An authenticated response stream keeps its lease even if Chrome
        # freezes timers. Either endpoint closing the socket ends the lease.
        from contextlib import ExitStack
        with ExitStack() as tab:
            with self.server.actions:
                if self.server.workflow.stopping:
                    self._reply(503, {'error': 'The dashboard is stopping. Reopen it from the launcher.'})
                    return
                tab.enter_context(self.server.presence.tab())
                self.server.workflow.dashboard_connected()
            self.close_connection = True
            self._reply(200, None, 'application/octet-stream')
            try:
                while not self.server.closing.is_set():
                    self.wfile.write(b'\n')
                    if select([self.connection], [], [], 3)[0]:
                        return
            except (ConnectionError, OSError):
                return

    def _launch_action(self, path):
        if path == '/internal/reopen':
            if not self._check_origin():
                return
            if self.headers.get('Origin') or self.headers.get('Sec-Fetch-Site'):
                self._reply(403, {'error': 'Use the Windows launcher to reopen the dashboard.'})
                return
        elif not self._check_origin(write=True):
            return
        try:
            if self.headers.get('Content-Length', '').isdigit() and int(self.headers['Content-Length']) <= 1024:
                data = self._input()
                with self.server.actions:
                    if self.server.workflow.stopping:
                        self._reply(503, {'error': 'The dashboard is finishing its shutdown.'})
                        return
                    if path == '/internal/reopen':
                        reply = self.server.rendezvous.respond(data.get('nonce'), data.get('proof'), self.server.presence.grant)
                    else:
                        grant = data.get('grant')
                        reply = ({'session': self.server.token} if isinstance(grant, str) and IDENTIFIER.fullmatch(grant)
                                 and self.server.presence.redeem(grant) else None)
                    if reply:
                        self._reply(200, reply)
                        return
        except (ValueError, OSError):
            pass
        self._reply(403, {'error': 'Use the launcher to open an authorized dashboard tab.'})

    def do_POST(self):
        path = urlsplit(self.path).path
        if ((path == '/api/launch' and self.server.presence) or
                (path == '/internal/reopen' and self.server.rendezvous)):
            self._launch_action(path)
            return
        if not self._check_origin(write=True) or not self._authorize():
            return
        try:
            data = self._input()
            with self.server.actions:
                outcome = self._action(path, data)
                self.server.workflow.invalidate_views()
            self._reply(200, outcome)
            if outcome.get('stopping'):
                Thread(target=self.server.shutdown, daemon=True).start()
        except (ValueError, UnicodeError, binascii.Error) as error:
            self._reply(409, {'error': str(error) if not isinstance(error, (json.JSONDecodeError, UnicodeError, binascii.Error)) else 'The dashboard action or image could not be read.'})
        except Exception:
            self._reply(500, {'error': 'The dashboard action could not finish. Saved records are available for review.'})

    def _action(self, path, data):
        workflow = self.server.workflow
        if workflow.stopping or workflow.dashboard_absent:
            raise ValueError('The dashboard is stopping.')
        if path == '/api/stop-server':
            workflow.request_shutdown()
            return {'stopping': True, 'message': 'Stopping the local dashboard.'}
        if path=='/api/settings':
            return save_settings(workflow,data)
        if path == '/api/review-answers':
            return review_answers.save(workflow.engine, workflow.owner, data.get('job_id'), data.get('answers'),
                                       data.get('reusable') or [])
        if path == '/api/review-mark':
            return review_answers.mark(workflow.engine, workflow.owner, data.get('job_id'), data.get('what'))
        if path.startswith('/api/settings/gmail/'):
            operation = path.rsplit('/',1)[-1]
            result = workflow.mail.action(operation,data)
            if operation=='disconnect':
                save_settings(workflow,{'section':'email','email_confirmation_auto_check':False})
            return result
        if path in {'/api/start', '/api/pause', '/api/resume', '/api/stop', '/api/prepare'}:
            workflow.control(path.removeprefix('/api/'))
            return {'message': workflow.notice}
        if path=='/api/add-job':
            url=data.get('url')
            if not isinstance(url,str) or not 1<=len(url)<=2048:
                raise ValueError('Enter the HTTPS link to the exact job posting.')
            details=data.get('posting_details')
            if details is not None and (not isinstance(details,dict) or len(str(details))>200_000):
                raise ValueError('Enter posting details under 200,000 characters.')
            workflow.control('add-job',posting_url=url.strip(),posting_details=details)
            return {'message':'Checking the posting and qualifying it under your saved preferences.'}
        app_id = data.get('application')
        if not isinstance(app_id, str):
            raise ValueError('Select a saved application.')
        if path in {'/api/continue', '/api/recheck', '/api/close-preparation'}:
            workflow.browser_action(path.removeprefix('/api/'), app_id)
            return {'message': 'Working on the existing managed browser.'}
        if path == '/api/retry-form':
            workflow.retry_form(app_id)
            return {'message':workflow.notice}
        if path == '/api/recover-unsubmitted':
            session_id = data.get('session')
            if not isinstance(session_id,str) or not re.fullmatch(r'[0-9a-f-]{36}',session_id):
                raise ValueError('Select the exact closed application session.')
            workflow.recover_unsubmitted(app_id,session_id,confirmed=data.get('confirmed'))
            return {'message':workflow.notice}
        if path in {'/api/retry-preparation','/api/improve-tailoring'}:
            run_id = data.get('run')
            if not isinstance(run_id, str) or len(run_id) != 36:
                raise ValueError('Select the latest failed document preparation run.')
            if path=='/api/improve-tailoring':
                workflow.improve_tailoring(app_id,run_id)
            else:
                workflow.retry_preparation(app_id, run_id)
            return {'message': workflow.notice}
        if path in {'/api/not-pursuing','/api/reconsider'}:
            archiving = path == '/api/not-pursuing'
            refreshed = workflow.pursuit(app_id,'Not Pursuing' if archiving else 'Reconsider',reason=data.get('reason',''))
            message = 'Application archived as Not Pursuing.' if archiving else 'Application reconsidered under its existing review rules.'
            return {'message': message + ('' if refreshed else ' The document copies could not be refreshed.')}
        if path == '/api/restore':
            workflow.restore(app_id)
            return {'message': 'Saved documents restored to Ready for Review.'}
        row = workflow.row(app_id)
        if path=='/api/report-submission':
            if data.get('witnessed') is not True or not row.get('review_level') or row.get('session_available'):
                raise ValueError('Select the prepared application and confirm you personally submitted it.')
            stamp = data.get('submitted_at')
            if stamp is not None and not isinstance(stamp,str):
                raise ValueError('Enter a valid submission date or leave it blank.')
            with workflow.lock:
                if workflow.browser_task and workflow.browser_operation=='prepare':
                    raise ValueError('Wait for the active browser preparation step to finish.')
                destination = (row.get('review_destination') or {}).get('url')
                workflow.engine.db.report_manual_submission(app_id,workflow.owner,submitted_at=stamp,destination=destination)
            workflow.refresh_folder(app_id)
            return {'message':'Submission reported. Waiting for verified employer confirmation.'}
        if path == '/api/documents-folder':
            import os
            try:
                os.startfile(document_folder(workflow.engine,workflow.owner,row))
            except (AttributeError, OSError, ValueError):
                raise ValueError('The saved documents folder could not be opened.') from None
            return {'message': 'Opened the saved documents folder.'}
        if path == '/api/confirmation':
            url = data.get('url'); image = data.get('screenshot')
            if 'kind' in data:
                again = data.get('submitted_again')
                if (not row.get('can_record_confirmation') or data.get('witnessed') is not True
                        or not all(isinstance(data.get(key), str) for key in ('kind', 'url', 'submitted_at', 'evidence'))
                        or again not in (None, True, False) or (image and not isinstance(image, str))):
                    raise ValueError('Complete the confirmation form for an uncertain application.')
                result = record_receipt(workflow.engine, workflow.owner, application_id=app_id, kind=data['kind'],
                    submitted_at=data['submitted_at'], destination=url, evidence=data['evidence'],
                    screenshot=b64decode(image, validate=True) if image else None, submitted_again=again)
                workflow.refresh_folder(app_id)
                return {'message': 'Confirmation recorded.' + (' Excel export is pending.' if result.get('export_pending') else '')}
            if not row.get('can_record_confirmation') or not isinstance(url, str) or (image and not isinstance(image, str)):
                raise ValueError('Select an uncertain application that supports confirmation review.')
            record = record_reported_confirmation if row['display_status']=='Confirmation pending' else record_confirmation
            result = record(workflow.engine, workflow.owner, app_id, url,
                witnessed=data.get('witnessed') is True, screenshot=b64decode(image, validate=True) if image else None)
            workflow.refresh_folder(app_id)
            return {'message': 'Employer confirmation recorded.' + (' Excel export is pending.' if result['export_pending'] else '')}
        if path in {'/api/confirmation-email/confirm','/api/confirmation-email/dismiss'}:
            if row['display_status']!='Confirmation pending':
                raise ValueError('Select an application with a pending email match.')
            return review_confirmation_email(workflow.engine,workflow.owner,app_id,data.get('email_match'),
                                             dismiss=path.endswith('/dismiss'),witnessed=data.get('witnessed') is True)
        raise ValueError('This local action is unavailable.')


def chrome_executable():
    import os
    binary = shutil.which('chrome.exe') or shutil.which('google-chrome')
    if binary:
        return binary
    for root in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA'):
        if os.environ.get(root):
            candidate = Path(os.environ[root]) / 'Google' / 'Chrome' / 'Application' / 'chrome.exe'
            if candidate.is_file():
                return str(candidate)
    return None


def _open_dashboard(url, open_browser):
    if not open_browser:
        print('Open this one-use address in Chrome within 45 seconds: ' + url, flush=True)
        return
    chrome = chrome_executable()
    if not chrome:
        raise ValueError('Chrome was not found. Install Chrome to open Job Engine.')
    try:
        subprocess.Popen([chrome, url])
    except OSError:
        raise ValueError('Chrome could not be started. Reopen Chrome and run the launcher again.') from None


def launch_dashboard(workspace, *, port=8765, open_browser=True, applicant=None, allow_attachments=True):
    from contextlib import ExitStack
    from .workflow import Engine
    from .workflow_owner import WorkspaceBusy, workflow_owner

    if not 1 <= port <= 65535:
        raise ValueError('Choose a dashboard port from 1 to 65535.')
    existing = DashboardRendezvous(workspace, port, applicant)
    deadline = monotonic() + 12
    while True:
        with ExitStack() as owner:
            try:
                owner.enter_context(workflow_owner(workspace, check_legacy=True))
            except WorkspaceBusy:
                url = existing.existing_url()
                if url:
                    if not allow_attachments:
                        raise ValueError('Stop the existing dashboard before launching a verification process with employer uploads disabled.') from None
                    _open_dashboard(url, open_browser)
                    return
                if monotonic() >= deadline:
                    raise ValueError('Job Engine is finishing shutdown or was started by an older launcher. '
                                     'If a dashboard is already open, use Stop dashboard after any employer form is finished. '
                                     'Then run the launcher again.') from None
            else:
                serve_dashboard(Engine(workspace), port=port, open_browser=open_browser, applicant=applicant,
                                allow_attachments=allow_attachments)
                return
        sleep(.25)


def serve_dashboard(engine, *, port=8765, open_browser=True, applicant=None, allow_attachments=True):
    if not applicant:
        profiles = engine.db.profiles()
        if len(profiles) != 1:
            raise ValueError('This workspace needs exactly one profile or an explicit --applicant ID.')
        applicant = profiles[0].id
    engine.db.profile(applicant)
    workflow = DashboardWorkflow(engine, applicant, allow_attachments=allow_attachments)
    rendezvous = DashboardRendezvous(engine.workspace, port, applicant)
    try:
        try:
            server = DashboardServer(workflow, port, presence=DashboardPresence(), rendezvous=rendezvous)
        except OSError:
            raise ValueError(f'Job Engine could not open its local dashboard on port {port}. '
                             'The port may already be in use.') from None
        with server, rendezvous.publish():
            _open_dashboard(server.launch_url, open_browser)
            monitor = Thread(target=server.monitor_tabs, name='dashboard-presence', daemon=True)
            monitor.start()
            try:
                while True:
                    try:
                        server.serve_forever(poll_interval=.2)
                        break
                    except KeyboardInterrupt:
                        try:
                            workflow.request_shutdown()
                            break
                        except ValueError as error:
                            print(str(error), flush=True)
            finally:
                server.closing.set()
                monitor.join()
    finally:
        workflow.shutdown()
