"""Read and edit saved settings and schedule explicitly authorized mail reads."""
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
import logging
from threading import RLock, Thread
from time import monotonic

from .email_confirmation import GmailConfirmationMailbox, check_confirmations
from .gmail import GmailError, libraries
from .models import SearchPreferences

DISCOVERY_PROVIDERS = ('nyc','himalayas','jobicy','remotive','remoteok','greenhouse','lever','ashby','smartrecruiters','adzuna')
GMAIL_STATUS_TIMEOUT = 3
LOG = logging.getLogger(__name__)

class DashboardMail:
    def __init__(self, engine, owner):
        self.engine, self.owner = engine, owner
        self.lock = RLock()
        self.worker = ThreadPoolExecutor(1,thread_name_prefix='dashboard-mail')
        self.task = None
        self.status_task = None
        self.message = ''
        self.problem = ''
        self.diagnostics = {}
        self.next_check = 0
        self.closed = False
        self.suspended = False

    def status(self):
        with self.lock:
            if self.status_task is None or self.status_task.done():
                self.status_task = Future()
                Thread(target=self._read_status,args=(self.status_task,),name='gmail-status',daemon=True).start()
            task = self.status_task
        try:
            result = task.result(timeout=GMAIL_STATUS_TIMEOUT)
        except TimeoutError:
            LOG.warning('Gmail status timed out while reading local credential storage.')
            result = {'configured':False,'connected':False,'available':False,'storage_blocked':True,
                      'status':'Gmail status timed out. Wait for any credential operation to finish, then select Retry status.'}
        with self.lock:
            return {**result,'busy':bool(self.task and not self.task.done()),'message':self.message,'problem':self.problem,
                    'diagnostics':self.diagnostics}

    def _read_status(self, task):
        result = {'configured':False,'connected':False,'status':'Gmail not connected','storage_blocked':False}
        try:
            result.update(self.engine.gmail_client(self.owner).status())
            try:
                libraries()
                result['available'] = True
            except GmailError as error:
                result.update(available=False,dependency_warning=str(error))
        except GmailError as error:
            result.update(available=False,storage_blocked=True,status=str(error))
        except Exception:
            LOG.warning('Gmail status could not read the local configuration.')
            result.update(available=False,storage_blocked=True,
                          status='Gmail settings could not be read. Open the dashboard under the Windows account that set up Gmail, then select Retry status.')
        task.set_result(result)

    def _run(self, operation):
        try:
            result = operation()
        except GmailError as error:
            with self.lock:
                self.problem = str(error)
        except Exception:
            with self.lock:
                self.problem = 'The mail action could not finish. Review the saved status and try Check Now again.'
        else:
            with self.lock:
                self.message = result

    def _start(self, operation):
        with self.lock:
            if self.closed or self.suspended or (self.task and not self.task.done()):
                raise ValueError('A Gmail operation is already running.')
            self.message,self.problem = 'Working…',''
            self.diagnostics = {}
            self.task = self.worker.submit(self._run,operation)

    def _check(self):
        mailbox = GmailConfirmationMailbox(self.engine.gmail_client(self.owner))
        counts = check_confirmations(self.engine,self.owner,mailbox)
        with self.lock:
            self.diagnostics = counts['diagnostics']
        return (f"Checked {counts['checked']} eligible applications. Confirmed {counts['confirmed']}. "
                f"Matches for review: {counts['review']}."
                f" Receipt emails identified: {counts['receipt_messages']}."
                + (' Excel update is pending.' if counts['export_pending'] else ''))

    def action(self, name, data):
        client = self.engine.gmail_client(self.owner)
        if name=='import':
            def import_client():
                result = client.import_client_data(data.get('client'))
                if result.get('replacement_pending'):
                    return 'Replacement client saved securely. Select Connect Gmail to authorize it. The previous connection is preserved.'
                return 'Google Desktop OAuth client saved securely. Select Connect Gmail to authorize it.'
            self._start(import_client)
        elif name=='connect':
            status = self.status()
            if status.get('storage_blocked'):
                raise GmailError(status['status'])
            if not status['available'] or not status['configured']:
                raise ValueError('Install the Gmail integration and import a Google Desktop OAuth client first.')
            def connect():
                client.cancel.clear()
                result = client.connect(self.engine.db.profile(self.owner).email)
                with self.lock:
                    self.next_check = 0
                return result['status']
            self._start(connect)
        elif name=='check':
            status = self.status()
            if status.get('storage_blocked'):
                raise GmailError(status['status'])
            if status.get('replacement_pending'):
                raise GmailError('Select Connect Gmail to authorize the replacement client before checking mail.')
            if not status['connected']:
                raise ValueError('Connect the approved Gmail account before checking.')
            self._start(self._check)
        elif name=='disconnect':
            # Unlinking must remain available if a connection or bounded scan is active.
            # The credential store's epoch invalidates an in-flight OAuth result.
            client.cancel.set()
            result = client.disconnect()
            return {'message':result['status'],'gmail':result}
        else:
            raise ValueError('Unknown email action.')
        return {'message':'Email action started.'}

    def tick(self):
        now = monotonic()
        with self.lock:
            if self.closed or self.suspended or now<self.next_check or self.task and not self.task.done():
                return
            self.next_check = now+300
        try:
            if not self.engine.workspace.settings().email_confirmation_auto_check:
                return
            status = self.status()
            if status['connected'] and not status.get('replacement_pending'):
                self._start(self._check)
        except Exception:
            # Mail failures must not pause preparation or change other jobs.
            with self.lock:
                if not (self.task and not self.task.done()):
                    self.problem = 'Automatic email checking could not start. Review the Gmail connection.'

    def suspend(self, suspended):
        with self.lock:
            self.suspended = suspended

    def close(self):
        with self.lock:
            self.closed = True
            if self.task and not self.task.done():
                self.engine.gmail_client(self.owner).cancel.set()
        self.worker.shutdown(wait=True,cancel_futures=True)


def read_settings(workflow, *, include_mail=True):
    engine, owner = workflow.engine,workflow.owner
    profile = engine.db.profile(owner)
    settings = engine.workspace.settings()
    prefs = profile.search_preferences
    providers = ('nyc',) if engine.workspace.operational_since() else DISCOVERY_PROVIDERS
    from .job_search import adzuna_credentials
    return {'profile':{key:getattr(profile,key) for key in ('name','email','location','linkedin','github')},
            'search':{key:getattr(prefs,key) for key in ('target_titles','include_us_remote','salary_attractive_min','preparation_workers')},
            'full_time_only':prefs.full_time_only,'location_priorities':prefs.location_priorities,
            'legacy_preparation':workflow.legacy_preparation,
            'preparation_enabled':settings.preparation_enabled,
            'automatic_form_preparation':settings.automatic_form_preparation,
            'automatic_document_attachment':settings.automatic_document_attachment,
            'retained_application_forms':settings.retained_application_forms,
            'writing': {'writer':settings.writer,'model':settings.chatgpt_model if settings.writer=='chatgpt' else '',
                        'reasoning':settings.chatgpt_reasoning_effort, 'ollama_fallback':settings.chatgpt_ollama_fallback},
            'discovery':{key:getattr(prefs,key) for key in ('discover_job_alerts','job_alert_lookback_days','max_discovery_jobs','max_qualified')},
            'job_alert_providers':sorted(prefs.job_alert_providers),
            'providers':[{'id':provider,'enabled':provider not in prefs.disabled_sources,
                          'status':'Configuration missing' if provider=='adzuna' and not all(adzuna_credentials()) else 'Available to plan'}
                         for provider in providers],
            'email_confirmation_auto_check':settings.email_confirmation_auto_check,
            **({'gmail':workflow.mail.status()} if include_mail else {})}


def save_settings(workflow, data):
    engine, owner = workflow.engine,workflow.owner
    section = data.get('section')
    if section=='preparation':
        workflow.require_legacy_preparation()
    with workflow.lock:
        if section in {'search','preparation','discovery'} and (workflow.enabled or workflow.work_task or workflow.browser_task or workflow._active_session()):
            raise ValueError('Wait until work is idle and the employer form is closed before changing these settings.')
        if section=='profile':
            value = data.get('github')
            if not isinstance(value,str) or len(value)>160:
                raise ValueError('Enter an approved GitHub profile URL or leave it blank.')
            engine.set_github(owner,value.strip())
        elif section=='search':
            prefs = engine.db.profile(owner).search_preferences.model_dump()
            for key in ('target_titles','include_us_remote','salary_attractive_min'):
                prefs[key] = data.get(key)
            engine.set_search_preferences(owner,SearchPreferences.model_validate(prefs))
        elif section=='discovery':
            from .job_intake import JOB_BOARDS
            allowed = ('nyc',) if engine.workspace.operational_since() else DISCOVERY_PROVIDERS
            enabled = data.get('discover_job_alerts')
            providers = data.get('providers')
            alerts = data.get('job_alert_providers')
            if (type(enabled) is not bool or not isinstance(providers,list) or not isinstance(alerts,list)
                    or any(provider not in allowed for provider in providers)
                    or any(provider not in JOB_BOARDS for provider in alerts)):
                raise ValueError('Choose valid discovery and job-alert providers.')
            if enabled and (not alerts or not workflow.mail.status().get('connected')):
                raise ValueError('Connect Gmail and select at least one job-alert provider.')
            prefs = engine.db.profile(owner).search_preferences.model_dump()
            disabled = (set(prefs['disabled_sources']) - set(allowed)) | (set(allowed) - set(providers))
            prefs.update(disabled_sources=sorted(disabled),discover_job_alerts=enabled,
                         job_alert_providers=alerts,job_alert_lookback_days=data.get('job_alert_lookback_days'),
                         max_discovery_jobs=data.get('max_discovery_jobs'),max_qualified=data.get('max_qualified'))
            engine.set_search_preferences(owner,SearchPreferences.model_validate(prefs))
        elif section in {'preparation','email'}:
            key = 'preparation_enabled' if section=='preparation' else 'email_confirmation_auto_check'
            enabled = data.get(key)
            if type(enabled) is not bool:
                raise ValueError('Choose on or off for this setting.')
            if section=='email' and enabled:
                gmail = workflow.mail.status()
                if not (gmail['available'] and gmail['connected'] and not gmail.get('replacement_pending')):
                    raise ValueError('Connect the approved Gmail account before enabling automatic checks.')
            config = engine.workspace.settings().model_dump()
            config[key] = enabled
            if section == 'preparation':
                for flag in ('automatic_form_preparation','automatic_document_attachment'):
                    if flag in data:
                        if type(data[flag]) is not bool:
                            raise ValueError('Choose on or off for each preparation setting.')
                        config[flag] = data[flag]
                if 'retained_application_forms' in data:
                    retained = data['retained_application_forms']
                    if type(retained) is not int or not 1 <= retained <= 8:
                        raise ValueError('Choose between one and eight retained forms.')
                    config['retained_application_forms'] = retained
                if 'max_qualified' in data:
                    size = data['max_qualified']
                    if type(size) is not int or size < 1:
                        raise ValueError('Enter a positive whole-number preparation batch size.')
                    prefs = engine.db.profile(owner).search_preferences.model_copy(update={'max_qualified':size})
                    engine.set_search_preferences(owner,prefs)
            engine.workspace.save_settings(config)
            if section=='email':
                workflow.mail.next_check = 0
        else:
            raise ValueError('Choose a supported settings section.')
    return {'message':'Settings saved.'}
