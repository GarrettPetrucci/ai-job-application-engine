"""Bounded Home projection over discovery, worker and saved browser evidence."""
from collections import deque
from datetime import datetime, timezone
import time


ACTIVE_LANE_STATES = {'active', 'waiting', 'stalled'}
DOCUMENT_STEPS = {
    'writing': ('Writing', 'Not started'),
    'validation': ('Drafted', 'Checking facts and structure'),
    'documents': ('Formatting', 'Facts checked'),
    'layout_wait': ('Created', 'Waiting for Word'),
    'layout': ('Created', 'Checking layout'),
    'complete': ('Saved', 'Reviewing package status'),
}

BROWSER_STEPS = {
    'opening': 'Opening the employer page',
    'navigation': 'Navigating to the application',
    'recognition': 'Recognizing rendered form fields',
    'filling': 'Filling approved fields',
    'attachment': 'Handling approved attachments',
    'verification': 'Verifying completed fields and attachments',
    'handoff': 'Preparing human handoff',
}


def recent_results(rows, decisions):
    """Show actionable saved applications first, then a few search opportunities."""
    from .search_results import _job_row
    from .review_queue import REVIEW_TOTAL
    from .qualification_policy import FIT_LABELS

    fit = {'Strong Match':0,'Growth Opportunity':1,'Reach':2,'Super Reach':3,'Strong':0,'Target':1}
    applications = sorted((row for row in rows if row.get('review_level')),
                          key=lambda row:fit.get(row.get('match_category'),4))
    results = [dict(company=row['company'],title=row['title'],label=row['review_level'],
                    note=row.get('match_category'),application=row['application_id'],filter=REVIEW_TOTAL)
               for row in applications[:4]]
    used = {row['job_id'] for row in rows if row.get('review_level')}
    if len(results)<4:
        opportunities = sorted((_job_row(*decision) for decision in decisions
                                if decision[0]['job_id'] not in used and decision[3]['fit'] in FIT_LABELS.values()),
                               key=lambda row:(not row['actionable'],fit.get(row['fit'],4)))
        for job in opportunities:
            if job['excluded']:
                continue
            if not (job['actionable'] or (job['readiness']=='Needs Verification' and not job['reviewed_blocker']
                                         and job['gate'] not in {'Archived or held for manual review','Outside eligibility or career scope'})):
                continue
            results.append(dict(company=job['company'],title=job['title'],label=job['readiness'],note=job['fit'],search=True))
            if len(results)==4:break
    if len(results)<4:
        results.extend(dict(company=row['company'],title=row['title'],label='Needs Attention',note=row.get('match_category'),
                            application=row['application_id'],filter='Needs Attention')
                       for row in rows if row['display_status']=='Needs Attention' and not row.get('archived') and not row.get('candidate'))
    return results[:4]


class HomeProgress:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.search = {}
        self.browser = {}
        self.last_time = None
        self.last_progress = None
        self.signatures = {}
        self.journal = deque(maxlen=24)

    def _remember(self, topic, key, label, *, history=True):
        if self.signatures.get(topic) == key:
            return
        self.signatures[topic] = key
        self.last_progress = self.clock()
        self.last_time = datetime.now(timezone.utc).isoformat(timespec='seconds')
        if history and label and (not self.journal or self.journal[-1]['label'] != label):
            self.journal.append({'label': label, 'time': self.last_time})

    def begin_search(self):
        self.search = {}
        for key in ('search', 'screened'):
            self.signatures.pop(key, None)

    def event(self, event, activity):
        if getattr(event, 'lanes', None) is not None:
            for lane in activity.lanes.values():
                title = lane['employer']+' — '+lane['title']
                key = (lane['job_id'], lane['state'], lane.get('step'), lane.get('result'), lane['stage'])
                failed = lane['state']=='failed' or lane.get('step')=='failed'
                step = 'A document or form check failed; saved work is available for review.' if failed else lane['stage']
                self._remember('lane-'+str(lane['id']),key,title+' · '+step)
            return
        if getattr(event, 'batch_limit', None) is None:
            return
        stage, step = event.stage, event.step
        label = {'screening': 'Screening job descriptions', 'qualification': 'Evaluating qualifications'}.get(step,stage)
        if event.source:
            self.search['source'] = event.source
        if event.employer and event.title:
            self.search['role'] = event.employer+' — '+event.title
        elif stage=='Discovering jobs' or step=='screening':
            self.search.pop('role',None)
        self.search.update(stage=label,complete=bool(event.discovery_complete))
        key = (label,self.search.get('source'),self.search.get('role'))
        self._remember('search',key,label+(' · '+self.search['role'] if event.employer and event.title else ''))
        counts = tuple(event.counts.get(k,0) for k in ('discovered','screened','potential'))
        self._remember('screened',counts,'',history=False)

    def browser_step(self, role, message):
        stage = BROWSER_STEPS.get(getattr(message, 'step', None), 'Preparing employer forms')
        key = (role,stage)
        self._remember('browser-stage',key,role+' · '+stage)
        self._remember('browser-event',(key,message),'',history=False)
        self.browser = {'role':role,'stage':stage}

    def notice(self, label):
        self._remember('notice',label,label)

    def snapshot(self, activity, *, work_active, browser_active, browser, status, search_status,
                 problem, limit, document_limit, blocked):
        now = self.clock()
        lanes = []
        for lane in activity.lanes.values():
            if lane.get('task') != 'documents':
                continue
            state = lane['state']
            if state in ACTIVE_LANE_STATES and not work_active:
                continue
            quiet = now-lane['progress_at']
            if state=='active' and quiet>=90:
                state='stalled'
            artifact, validation = DOCUMENT_STEPS.get(lane.get('step'), ('Pending','Pending'))
            if state=='completed':
                artifact, validation = ('Ready','Cleared') if lane.get('result')=='READY' else ('Saved','Review needed')
            elif state=='failed' or lane.get('step')=='failed':
                artifact, validation = 'Incomplete', 'Preparation failed'
            lanes.append({**{key:lane[key] for key in ('id','employer','title')}, 'state':state,
                          'stage':'Document worker failed' if validation=='Preparation failed' else lane['stage'],
                          'resume':artifact,'cover_letter':artifact,'validation':validation})
        active_docs = sum(lane['state'] in ACTIVE_LANE_STATES for lane in lanes)
        feasibility = next((lane for lane in activity.lanes.values() if work_active and lane.get('task')=='feasibility'
                            and lane['state'] in ACTIVE_LANE_STATES),None)
        held = any(lane['state']=='stalled' for lane in lanes) or (
            (work_active or browser_active) and self.last_progress is not None and now-self.last_progress>=90)
        if held and not problem and status=='Running':
            problem = 'No recent progress was reported. The last recorded step is shown while the worker waits.'
        if status=='Paused':stage = 'Paused'
        elif status=='Stopping' or search_status=='STOPPING':stage = 'Stopping'
        elif browser['confirmed']:stage = 'Application confirmed'
        elif browser['released']:stage = 'Ready for human handoff'
        elif blocked and not (work_active or browser_active):stage = 'Blocked'
        elif problem and held:stage = 'Waiting for progress'
        elif browser_active:stage = self.browser.get('stage','Preparing employer forms')
        elif active_docs:stage = 'Generating resumes and cover letters'
        elif feasibility:stage = 'Checking employer form feasibility'
        elif work_active:stage = self.search.get('stage') or 'Starting the next work step'
        elif search_status=='COMPLETED':stage = 'Completed'
        elif search_status=='FAILED':stage = 'Last search ended with issues'
        elif search_status=='STOPPED':stage = 'Stopped'
        else:stage = 'Idle'
        if not problem and any(lane.get('state')=='failed' for lane in activity.lanes.values()):
            problem = 'A preparation step could not finish. See the recorded activity and saved application.'
        browser_task = self.browser if browser_active else {}
        if feasibility and not browser_active:
            browser_task = {'role':feasibility['employer']+' — '+feasibility['title'],'stage':'Checking employer form feasibility'}
        return {'stage':stage,'search':self.search.copy(),'last_progress':self.last_time,'problem':problem,
                'batch_limit':limit,'document_workers':active_docs,'document_limit':document_limit,
                'browser_workers':int(browser_active or feasibility is not None),'browser_task':browser_task,
                'lanes':lanes,'events':list(reversed(self.journal))}
