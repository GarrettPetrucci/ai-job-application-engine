"""Pipeline board: an append-only record of each step, and a read-only view over old and new records.

"Applied" is never an event. It is read only from confirmed_submissions.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid4, uuid5

from .database import normalized
from .discovery import canonical_url
from .posting_review import employer_link, reviewed_postings, _rechecks
from .receipt_platform import posting_identity

SCHEMA = """
CREATE TABLE IF NOT EXISTS pipeline_sessions (
 id TEXT PRIMARY KEY, applicant_id TEXT NOT NULL REFERENCES applicants(id),
 label TEXT NOT NULL, started_at TEXT NOT NULL, ended_at TEXT
);
CREATE TABLE IF NOT EXISTS pipeline_pods (
 id TEXT PRIMARY KEY, applicant_id TEXT NOT NULL REFERENCES applicants(id),
 origin_job_id TEXT NOT NULL REFERENCES jobs(id), created_at TEXT NOT NULL,
 UNIQUE(applicant_id, origin_job_id)
);
CREATE TABLE IF NOT EXISTS pipeline_pod_members (
 id INTEGER PRIMARY KEY, applicant_id TEXT NOT NULL REFERENCES applicants(id),
 job_id TEXT NOT NULL REFERENCES jobs(id), pod_id TEXT NOT NULL REFERENCES pipeline_pods(id),
 basis TEXT NOT NULL CHECK(basis IN ('origin','exact_alias','verified_same_posting','user_confirmed','separated')),
 evidence_json TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pipeline_events (
 id INTEGER PRIMARY KEY, event_key TEXT NOT NULL UNIQUE,
 applicant_id TEXT NOT NULL REFERENCES applicants(id),
 job_id TEXT NOT NULL REFERENCES jobs(id), application_id TEXT REFERENCES applications(id),
 stage TEXT NOT NULL CHECK(stage IN ('verify','duplicate_check','fit','documents','autofill','review')),
 outcome TEXT NOT NULL CHECK(outcome IN ('started','passed','closed','skipped','blocked','uncertain','reopened')),
 reason TEXT NOT NULL DEFAULT '', actor TEXT NOT NULL CHECK(actor IN ('python','claude','user')),
 session_id TEXT REFERENCES pipeline_sessions(id), evidence_json TEXT NOT NULL,
 occurred_at TEXT NOT NULL, recorded_at TEXT NOT NULL,
 CHECK(outcome IN ('started','passed') OR length(trim(reason))>0)
);
CREATE INDEX IF NOT EXISTS pipeline_events_job ON pipeline_events(applicant_id, job_id, id);
CREATE INDEX IF NOT EXISTS pipeline_members_job ON pipeline_pod_members(applicant_id, job_id, id)
"""

APPEND_ONLY = [f"""CREATE TRIGGER IF NOT EXISTS {table}_no_{verb.lower()} BEFORE {verb} ON {table}
 BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END"""
    for table in ('pipeline_events', 'pipeline_pods', 'pipeline_pod_members') for verb in ('UPDATE', 'DELETE')]
APPEND_ONLY += ["""CREATE TRIGGER IF NOT EXISTS pipeline_sessions_end_once BEFORE UPDATE ON pipeline_sessions
 WHEN OLD.ended_at IS NOT NULL OR NEW.ended_at IS NULL OR NEW.id<>OLD.id OR NEW.applicant_id<>OLD.applicant_id
  OR NEW.label<>OLD.label OR NEW.started_at<>OLD.started_at
 BEGIN SELECT RAISE(ABORT, 'a session can only be ended once'); END""",
    """CREATE TRIGGER IF NOT EXISTS pipeline_sessions_no_delete BEFORE DELETE ON pipeline_sessions
 BEGIN SELECT RAISE(ABORT, 'pipeline_sessions is append-only'); END"""]


def create_tables(conn):
    for statement in SCHEMA.split(';'):
        conn.execute(statement)
    for statement in APPEND_ONLY:
        conn.execute(statement)


STAGES = ('New job discovered', 'Official posting verified open', 'Duplicate and history check',
          'Career Bank fit and salary', 'Resume and cover letter', 'Autofill', 'Ready for your review', 'Applied')
STAGE_NUMBER = {'verify': 2, 'duplicate_check': 3, 'fit': 4, 'documents': 5, 'autofill': 6, 'review': 7}
LANES = ('closed', 'skipped', 'blocked', 'uncertain')
# The reasons that mark your own Skip application and its Restore.
NOT_PURSUING = 'Not pursuing: you skipped this application.'
RESTORED = 'Restored by you.'
EVIDENCE_KEYS = {
    'verify': {'official_url', 'checked_at', 'proof'},
    'duplicate_check': {'result', 'jobs'},
    'fit': {'fit', 'supported', 'gaps', 'salary', 'salary_source'},
    'documents': {'run_id', 'files'},
    'autofill': {'form_url', 'fields_filled', 'blank'},
    'review': {'note'},
}
DRAWN = 6
DISCOVERED_DRAWN = 4


def _now():
    return datetime.now(timezone.utc)


def _instant(value, what='time'):
    try:
        instant = datetime.fromisoformat(str(value).strip().replace('Z', '+00:00'))
    except ValueError:
        raise ValueError(f'Enter the {what} as an ISO time with its timezone.') from None
    if not instant.tzinfo or instant > _now() + timedelta(minutes=1):
        raise ValueError(f'The {what} needs a timezone and cannot be in the future.')
    return instant.astimezone(timezone.utc)


def _require_job(conn, job_id):
    row = conn.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
    if not row:
        raise ValueError('Unknown job. Add the posting first.')
    return row


def find_job(engine, url):
    wanted = canonical_url(url)
    with engine.db.connect() as conn:
        found = []
        for row in conn.execute("SELECT id,url FROM jobs WHERE url<>''"):
            try:
                if canonical_url(row['url'], allow_http=True) == wanted:
                    found.append(row['id'])
            except ValueError:
                pass
    if len(found) != 1:
        raise ValueError('That address matches ' + (str(len(found)) if found else 'no') + ' saved jobs. Use --job.')
    return found[0]


def start_session(engine, owner, label):
    identifier = str(uuid4())
    with engine.db.connect(transaction=True) as conn:
        conn.execute('INSERT INTO pipeline_sessions VALUES (?,?,?,?,NULL)',
                     (identifier, owner, label.strip()[:200] or 'Session', _now().isoformat()))
    return identifier


def end_session(engine, owner, session_id):
    with engine.db.connect(transaction=True) as conn:
        changed = conn.execute('UPDATE pipeline_sessions SET ended_at=? WHERE id=? AND applicant_id=? AND ended_at IS NULL',
                               (_now().isoformat(), session_id, owner)).rowcount
    if not changed:
        raise ValueError('No open session with that ID.')


def _checked_evidence(engine, owner, conn, job_id, application_id, stage, outcome, evidence):
    """Refuse anything but the listed fields, so answers, email text and demographics never get stored."""
    if not isinstance(evidence, dict) or set(evidence) - EVIDENCE_KEYS[stage]:
        raise ValueError(f'Evidence for {stage} may only hold: ' + ', '.join(sorted(EVIDENCE_KEYS[stage])))
    if len(json.dumps(evidence)) > 6000:
        raise ValueError('Evidence is too long. Summarize it.')
    if outcome != 'passed' and stage != 'duplicate_check':
        if evidence:
            raise ValueError('Only a passed step holds evidence. Put why in the reason.')
        return evidence

    def short(value):
        return isinstance(value, str) and len(value) <= 500

    for key, value in evidence.items():
        if key in ('supported', 'gaps', 'jobs'):
            good = isinstance(value, list) and all(map(short, value))
        elif key in ('files', 'blank'):
            good = isinstance(value, list) and all(isinstance(i, dict) and all(map(short, i.values())) for i in value)
        elif key == 'fields_filled':
            good = type(value) is int
        else:
            good = short(value)
        if not good:
            raise ValueError(f'Evidence {key} has the wrong kind of value.')
    if 'run_id' in evidence and 'files' in evidence:
        raise ValueError('Give a run ID or files, not both.')
    identity = evidence
    if stage == 'verify':
        if not employer_link(evidence.get('official_url')) or not str(evidence.get('proof', '')).strip():
            raise ValueError("Verification needs the employer's own posting address, not a job board, and what showed it open.")
        _instant(evidence.get('checked_at'), 'check time')
        identity = [evidence['official_url'], evidence['checked_at']]
    elif stage == 'fit':
        if (not str(evidence.get('fit', '')).strip() or not isinstance(evidence.get('supported'), list)
                or not isinstance(evidence.get('gaps'), list)):
            raise ValueError('Fit needs a label, the supported skills and the gaps.')
        if evidence.get('salary') and not evidence.get('salary_source'):
            raise ValueError('A salary needs its source.')
    elif stage == 'documents':
        if evidence.get('run_id'):
            if not conn.execute("SELECT 1 FROM runs WHERE id=? AND application_id=? AND status='COMPLETE'",
                                (evidence['run_id'], application_id)).fetchone():
                raise ValueError('That document run is not a finished run of this application.')
            identity = evidence['run_id']
        else:
            files = evidence.get('files')
            if not isinstance(files, list) or not files:
                raise ValueError('Documents need a run ID or the saved files with their SHA-256.')
            for item in files:
                path = Path(str(item.get('path', '')))
                if not path.is_file() or sha256(path.read_bytes()).hexdigest() != str(item.get('sha256', '')).lower():
                    raise ValueError('A document file is missing or does not match its SHA-256: ' + path.name)
            identity = sorted(item['sha256'].lower() for item in files)
    elif stage == 'autofill':
        blank = evidence.get('blank')
        if (not employer_link(evidence.get('form_url')) or type(evidence.get('fields_filled')) is not int
                or not isinstance(blank, list)
                or any(not isinstance(b, dict) or set(b) != {'field', 'reason'} for b in blank)):
            raise ValueError('Autofill needs the form address, the number of fields filled and each blank field with why.')
    elif stage == 'review':
        if not conn.execute("""SELECT 1 FROM pipeline_events WHERE applicant_id=? AND job_id=? AND stage='autofill'
                AND outcome='passed'""", (owner, job_id)).fetchone():
            raise ValueError('Record the finished autofill before review.')
    return identity


def record(engine, owner, job_id, stage, outcome, *, reason='', actor='claude', session_id=None, evidence=None,
           occurred_at=None):
    if stage not in EVIDENCE_KEYS or outcome not in ('started', 'passed', 'closed', 'skipped', 'blocked',
                                                     'uncertain', 'reopened'):
        raise ValueError('Unknown stage or outcome.')
    reason = (reason or '').strip()[:500]
    if outcome not in ('started', 'passed') and not reason:
        raise ValueError('Give the reason.')
    evidence = evidence or {}
    occurred = _instant(occurred_at) if occurred_at else _now()
    with engine.db.connect(transaction=True) as conn:
        _require_job(conn, job_id)
        app = conn.execute('SELECT id FROM applications WHERE applicant_id=? AND job_id=?', (owner, job_id)).fetchone()
        application_id = app['id'] if app else None
        if session_id and not conn.execute('SELECT 1 FROM pipeline_sessions WHERE id=? AND applicant_id=?',
                                           (session_id, owner)).fetchone():
            raise ValueError('Unknown session.')
        events = conn.execute('SELECT * FROM pipeline_events WHERE applicant_id=? AND job_id=? ORDER BY id',
                              (owner, job_id)).fetchall()
        identity = _checked_evidence(engine, owner, conn, job_id, application_id, stage, outcome, evidence)
        base = sha256(json.dumps([owner, job_id, stage, outcome, session_id, identity,
                                  '' if outcome == 'passed' else reason], sort_keys=True).encode()).hexdigest()
        encoded = json.dumps(evidence, sort_keys=True)
        # A passed step repeats until the job leaves the belt or returns to it. Anything else
        # repeats only while it is still the newest event, so a second block is never dropped.
        recent = events[-1:]
        if outcome == 'passed':
            recent = []
            for event in reversed(events):
                if event['outcome'] not in ('started', 'passed'):
                    break
                recent.append(event)
        if outcome in ('started', 'passed'):
            _, members = _members(owner, pod_map(conn, owner), job_id)
            for member in sorted(members):
                held = _disposition(conn.execute('SELECT * FROM pipeline_events WHERE applicant_id=? AND job_id=? ORDER BY id',
                                                 (owner, member)).fetchall())
                if held:
                    raise ValueError(f"Job {member} is {held['outcome']}: {held['reason']} Record reopened for it first.")
        for event in recent:
            if event['event_key'].partition(':')[0] == base:
                if event['evidence_json'] != encoded:
                    raise ValueError('This step was already recorded with different details.')
                return {'event': event['id'], 'result': 'unchanged'}
        if outcome == 'reopened' and actor != 'user' and (held := _disposition(events)) and (
                held['outcome'] == 'uncertain' or _dropped(held)):
            raise ValueError('Only you can reopen an uncertain job or one you skipped. Use --actor user after checking.')
        key = f"{base}:{events[-1]['id'] if events else 0}"
        cursor = conn.execute("""INSERT INTO pipeline_events(event_key,applicant_id,job_id,application_id,stage,outcome,
            reason,actor,session_id,evidence_json,occurred_at,recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (key, owner, job_id, application_id, stage, outcome, reason, actor, session_id, encoded,
             occurred.isoformat(), _now().isoformat()))
        return {'event': cursor.lastrowid, 'result': 'recorded'}


def _dropped(event):
    return event['outcome'] == 'skipped' and event['actor'] == 'user' and event['reason'] == NOT_PURSUING

def restore_skipped(engine, owner, job_id):
    """Lift your Skip application from one saved copy; every other hold on it stays."""
    with engine.db.connect() as conn:
        events = conn.execute('SELECT * FROM pipeline_events WHERE applicant_id=? AND job_id=? ORDER BY id',
                              (owner, job_id)).fetchall()
    if (held := _disposition(events)) and _dropped(held):
        record(engine, owner, job_id, 'fit', 'reopened', actor='user', reason=RESTORED)


def _disposition(events):
    """The closed, skipped, blocked or uncertain event still in force for one job. Only reopening clears it.

    Your Skip application is kept apart, so restoring it leaves any other hold as it was.
    """
    held = dropped = None
    for event in events:
        if event['outcome'] == 'reopened':
            if event['actor'] == 'user':
                dropped = None
                if event['reason'] == RESTORED:
                    continue
            if held and (held['outcome'] != 'uncertain' or event['actor'] == 'user'):
                held = None
        elif _dropped(event):
            dropped = event
        elif event['outcome'] not in ('started', 'passed') and (
                not held or held['outcome'] != 'uncertain' or event['outcome'] == 'uncertain'):
            held = event
    if held and held['outcome'] == 'uncertain':
        return held
    return dropped or held


def _pod_id(owner, job_id):
    return str(uuid5(NAMESPACE_URL, f'ai-job-engine:pod:{owner}:{job_id}'))


def pod_map(conn, owner):
    """job_id -> pod_id for every job in a pod other than its own."""
    pods, explicit = {}, {}
    for row in conn.execute('SELECT job_id,pod_id,basis FROM pipeline_pod_members WHERE applicant_id=? ORDER BY id', (owner,)):
        explicit[row['job_id']] = (row['pod_id'], row['basis'])
    # Saved jobs with the same exact address are one posting unless the user separated them.
    by_url = defaultdict(list)
    for row in conn.execute("SELECT id,url FROM jobs WHERE url<>'' ORDER BY created_at,id"):
        try:
            by_url[canonical_url(row['url'], allow_http=True)].append(row['id'])
        except ValueError:
            pass
    for jobs in by_url.values():
        if len(jobs) > 1:
            first = explicit.get(jobs[0], (_pod_id(owner, jobs[0]), ''))[0]
            for job_id in jobs:
                pods[job_id] = first
    pods.update({job_id: pod for job_id, (pod, _) in explicit.items()})
    return pods


def _members(owner, pods, job_id):
    pod = pods.get(job_id) or _pod_id(owner, job_id)
    found = {j for j, p in pods.items() if p == pod} | {job_id}
    return pod, found


def _address(url):
    try:
        return canonical_url(url, allow_http=True) if url else ''
    except ValueError:
        return ''


def link(engine, owner, job_id, same_as, basis, evidence=None):
    if basis not in ('verified_same_posting', 'user_confirmed', 'separated') or job_id == same_as:
        raise ValueError('Name two different jobs and how you know they are the same, or that they are separate.')
    evidence = evidence or {}
    if not isinstance(evidence, dict) or set(evidence) - {'official_url', 'proof'}:
        raise ValueError('Link evidence may only hold: official_url, proof')
    if basis == 'verified_same_posting' and not employer_link(evidence.get('official_url')):
        raise ValueError("A verified copy needs the employer's posting address.")
    stamp, encoded = _now().isoformat(), json.dumps(evidence, sort_keys=True)
    with engine.db.connect(transaction=True) as conn:
        _require_job(conn, job_id)
        _require_job(conn, same_as)
        pods = pod_map(conn, owner)
        if basis == 'verified_same_posting':
            known = set()
            for member in _members(owner, pods, same_as)[1]:
                addresses = [_require_job(conn, member)['url']]
                addresses += [r[0].removeprefix('url:') for r in conn.execute("""SELECT alias FROM job_identity_aliases
                    WHERE job_id=? AND ambiguous=0 AND alias LIKE 'url:%'""", (member,))]
                addresses += [json.loads(r[0]).get('official_url', '') for r in conn.execute("""SELECT evidence_json
                    FROM pipeline_events WHERE applicant_id=? AND job_id=? AND stage='verify' AND outcome='passed'""",
                    (owner, member))]
                known.update(filter(None, map(_address, addresses)))
            if _address(evidence['official_url']) not in known:
                raise ValueError('That address is not saved for the other job. Verify it first, or use user_confirmed.')

        def add(job, origin, how):
            pod = _pod_id(owner, origin)
            conn.execute('INSERT OR IGNORE INTO pipeline_pods VALUES (?,?,?,?)', (pod, owner, origin, stamp))
            conn.execute("""INSERT INTO pipeline_pod_members(applicant_id,job_id,pod_id,basis,evidence_json,created_at)
                VALUES (?,?,?,?,?,?)""", (owner, job, pod, how, encoded, stamp))

        if basis == 'separated':
            pod, members = _members(owner, pods, job_id)
            if same_as not in members:
                raise ValueError('Those jobs are not in one pod.')
            if pod == _pod_id(owner, job_id):
                add(same_as, same_as, 'separated')  # The named origin stays; the other copy leaves.
            else:
                add(job_id, job_id, 'separated')
        else:
            target, _ = _members(owner, pods, same_as)
            row = conn.execute('SELECT origin_job_id FROM pipeline_pods WHERE id=?', (target,)).fetchone()
            origin = row['origin_job_id'] if row else next(
                j for j in _members(owner, pods, same_as)[1] if _pod_id(owner, j) == target)
            if not row:
                add(origin, origin, 'origin')
            for member in sorted(_members(owner, pods, job_id)[1]):
                if member != origin:
                    add(member, origin, basis)
    return {'result': 'linked' if basis != 'separated' else 'separated'}


def check_duplicate(engine, owner, job_id, *, session_id=None):
    """Run the existing duplicate protection for every copy in the pod and record its answer."""
    from .application_queue import duplicate_reason

    with engine.db.connect() as conn:
        _require_job(conn, job_id)
        _, members = _members(owner, pod_map(conn, owner), job_id)
        uncertain = any((_disposition(conn.execute(
            'SELECT * FROM pipeline_events WHERE applicant_id=? AND job_id=? ORDER BY id', (owner, member)).fetchall())
            or {'outcome': ''})['outcome'] == 'uncertain' for member in members)
    reasons = ['A step was recorded as uncertain. Do not apply again.'] if uncertain else []
    reasons += [reason for member in sorted(members) if (reason := duplicate_reason(engine, owner, member))]
    if uncertain and len(reasons) == 1:
        # The uncertain step already holds the pod; a second hold would have to be reopened separately.
        return {'result': 'unchanged', 'duplicate': True, 'detail': reasons[0]}
    result = reasons[0] if reasons else 'No earlier application in any linked copy.'
    saved = record(engine, owner, job_id, 'duplicate_check', 'skipped' if reasons else 'passed',
                   reason=reasons[0] if reasons else '', actor='python', session_id=session_id,
                   evidence={'result': result, 'jobs': sorted(members)})
    return {**saved, 'duplicate': bool(reasons), 'detail': result}


# ---- read-only projection

def _evidence_label(row, receipt):
    if receipt:
        return 'Employer receipt' if receipt == 'verified_email' else {
            'confirmation_page': 'Confirmation page seen', 'email_seen': 'Email seen'}[receipt]
    return 'Employer receipt' if row['confirmation_type'].startswith('Employer') else 'Confirmed by you'


def _state(engine, owner, now, protection=None):
    """Everything the board and one pod's details are computed from."""
    from .application_queue import rejected_opportunity, submission_protection

    protected, historical = protection if protection is not None else submission_protection(engine, owner)
    s = {'now': now}
    with engine.db.connect() as conn:
        s['pods'] = pod_map(conn, owner)
        s['jobs'] = {r['id']: r for r in conn.execute('SELECT id,company,title,url,created_at FROM jobs')}
        protected = dict(protected)
        if historical:
            addresses = [(r['id'], _address(r['url'])) for r in s['jobs'].values()]
            addresses += [(r[0], r[1]) for r in conn.execute(
                "SELECT job_id,substr(alias,5) FROM job_identity_aliases WHERE ambiguous=0 AND alias LIKE 'url:%'")]
            for job_id, address in addresses:
                if address in historical:
                    protected.setdefault(job_id, historical[address])
        s['discovered'] = {r[0] for r in conn.execute("""SELECT DISTINCT b.job_id FROM batch_jobs b
            JOIN discovery_batches d ON d.id=b.batch_id WHERE d.applicant_id=?""", (owner,))}
        s['apps'] = {r['job_id']: r for r in conn.execute('SELECT * FROM applications WHERE applicant_id=?', (owner,))}
        s['events'] = defaultdict(list)
        for r in conn.execute('SELECT * FROM pipeline_events WHERE applicant_id=? ORDER BY id', (owner,)):
            s['events'][r['job_id']].append(r)
        receipts = {}
        later = set()
        for r in conn.execute("""SELECT r.application_id,r.kind,r.relation FROM submission_receipts r
                JOIN applications a ON a.id=r.application_id WHERE a.applicant_id=? ORDER BY r.id""", (owner,)):
            receipts[r['application_id']] = r['kind']
            if r['relation'] == 'later_submission':
                later.add(r['application_id'])
        attempts = {r['application_id']: r for r in conn.execute(
            'SELECT application_id,state,created_at,destination FROM supervised_submission_attempts WHERE applicant_id=?', (owner,))}
        sessions_uncertain = {r['application_id']: r['updated_at'] for r in conn.execute("""SELECT application_id,updated_at
            FROM employer_sessions WHERE applicant_id=? AND json_extract(details_json,'$.startup_recovery.submission_uncertain')=1""",
            (owner,))}
        confirmed = {r['application_id']: r for r in conn.execute("""SELECT s.*,
            (SELECT MIN(h.created_at) FROM submission_history h WHERE h.application_id=s.application_id) recorded_at
            FROM confirmed_submissions s JOIN applications a ON a.id=s.application_id WHERE a.applicant_id=?""", (owner,))}
        notes = {r['job_id']: r for r in conn.execute(
            "SELECT job_id,archived,details_json,updated_at FROM application_queue_notes WHERE applicant_id=? AND job_id<>''", (owner,))}
        s['session'] = conn.execute('SELECT * FROM pipeline_sessions WHERE applicant_id=? ORDER BY started_at DESC,rowid DESC LIMIT 1',
                                    (owner,)).fetchone()

    closed, latest = {}, {}
    try:
        reviews = [*reviewed_postings(engine.workspace, owner).values(),
                   *(value for _, value in _rechecks(engine.workspace, owner))]
    except (OSError, ValueError):
        reviews = []
    for review in reviews:
        job_id, checked = review.get('job_id'), _sortable(review.get('checked_at'))
        if job_id and review.get('availability') in ('Open', 'Closed') and checked >= latest.get(job_id, ''):
            latest[job_id] = checked
            closed[job_id] = (checked, review['availability'] == 'Closed')

    # Facts per job: (kind, time, text). Kinds: applied, uncertain, waiting, closed, skipped, blocked.
    facts = defaultdict(dict)
    s['confirmed'], s['receipts'] = {}, receipts
    for job_id, app in s['apps'].items():
        app_id = app['id']
        attempt = attempts.get(app_id)
        saved = confirmed.get(app_id)
        unresolved = bool(attempt and attempt['state'] != 'CONFIRMED' and app_id not in later)
        note = notes.get(job_id)
        report = json.loads(note['details_json'] or '{}').get('submission_report') if note else None
        if saved and not unresolved:
            facts[job_id]['applied'] = (saved['submitted_at'], _evidence_label(saved, receipts.get(app_id)))
            s['confirmed'][job_id] = saved
        elif unresolved:
            facts[job_id]['uncertain'] = (attempt['created_at'], 'An earlier attempt has no confirmation. Do not apply again.')
        elif app_id in sessions_uncertain:
            facts[job_id]['uncertain'] = (sessions_uncertain[app_id], 'A form closed without a known result. Do not apply again.')
        elif report:
            when = _sortable(report.get('reported_at'))
            if when and now - datetime.fromisoformat(when) < timedelta(hours=24):
                facts[job_id]['waiting'] = (report['reported_at'], 'Submitted; waiting for receipt')
            else:
                facts[job_id]['uncertain'] = (report['reported_at'], 'You reported submitting, but there is no receipt. Do not apply again.')
    for job_id, note in notes.items():
        details = json.loads(note['details_json'] or '{}')
        if note['archived'] or rejected_opportunity(details):
            facts[job_id]['skipped'] = (note['updated_at'], details.get('reason') or details.get('disposition') or 'Set aside')
    for job_id, (checked, found_closed) in closed.items():
        if found_closed:
            facts[job_id]['closed'] = (checked, 'The posting was found closed.')
    # Whatever duplicate protection holds is never shown as open to apply.
    for job_id in protected:
        if job_id in s['jobs'] and not {'applied', 'waiting', 'uncertain'} & set(facts.get(job_id, ())):
            facts[job_id]['uncertain'] = (s['jobs'][job_id]['created_at'], 'Protected by submission history. Do not apply.')
    s['facts'] = facts
    return s


def _position(s, members):
    """(kind, stage, since, text) for one pod. The most protective state of any copy wins."""
    facts = [(kind, value) for job in members for kind, value in s['facts'].get(job, {}).items()]
    events = sorted((e for job in members for e in s['events'].get(job, ())), key=lambda e: e['id'])
    latest = events[-1] if events else None
    reached = max(2, min(7, STAGE_NUMBER[latest['stage']] + (latest['outcome'] == 'passed'))) if latest else 1

    def newest(kind):
        return max((value for found, value in facts if found == kind), default=None, key=lambda v: _sortable(v[0]))

    for kind, stage in (('applied', 8), ('uncertain', 7), ('waiting', 7)):
        if found := newest(kind):
            return kind, stage, found[0], found[1]
    held = [event for job in members if (event := _disposition(s['events'].get(job, ())))]
    if held:
        event = max(held, key=lambda e: (e['outcome'] == 'uncertain', _dropped(e), e['id']))
        return event['outcome'], STAGE_NUMBER[event['stage']], event['occurred_at'], event['reason']
    # Only reopening, recorded after it, overrides an older closure or set-aside note.
    # Your own set-aside yields only to your own reopening.
    for kind in ('closed', 'skipped'):
        reopened = max((_sortable(e['occurred_at']) for e in events
                        if e['outcome'] == 'reopened' and e['reason'] != RESTORED
                        and (kind == 'closed' or e['actor'] == 'user')), default='')
        if (found := newest(kind)) and not reopened > _sortable(found[0]):
            return kind, reached, found[0], found[1]
    if latest:
        text = {'started': 'In progress', 'passed': 'Waiting for next step', 'reopened': 'Reopened'}[latest['outcome']]
        if _ready(latest):
            text = 'Ready for you to review and submit'
        return 'belt', reached, latest['occurred_at'], text
    apps = [s['apps'][j] for j in members if j in s['apps']]
    if any(a['status'] in ('READY', 'NEEDS_REVIEW') and a['latest_run_id'] for a in apps):
        return 'older', 2, max(a['updated_at'] for a in apps), 'Older package: check posting first'
    return 'new', 1, min(s['jobs'][j]['created_at'] for j in members), 'Waiting for verification'


def _ready(event):
    return event['outcome'] == 'passed' and event['stage'] in ('autofill', 'review')


def _groups(owner, s):
    """pod_id -> member job IDs, for jobs this applicant has seen."""
    relevant = s['discovered'] | set(s['apps']) | set(s['events']) | set(s['facts'])
    groups = defaultdict(set)
    for job_id in relevant:
        if job_id in s['jobs']:
            groups[s['pods'].get(job_id) or _pod_id(owner, job_id)].add(job_id)
    for job_id, pod in s['pods'].items():
        if pod in groups:
            groups[pod].add(job_id)
    return groups


def _card(s, pod_id, members, position):
    kind, stage, since, text = position
    # The copy with the most record names the pod.
    lead = max(members, key=lambda j: (j in s['confirmed'], len(s['events'].get(j, ())), j in s['apps'],
                                       s['jobs'][j]['created_at'], j))
    job = s['jobs'][lead]
    return {'id': pod_id, 'job_id': lead, 'company': job['company'], 'title': job['title'], 'stage': stage,
            'kind': kind, 'since': since, 'step': text, 'copies': len(members)}


def _session_window(session):
    if not session:
        return None
    return (datetime.fromisoformat(session['started_at']),
            datetime.fromisoformat(session['ended_at']) if session['ended_at'] else None)


def board(engine, owner, *, now=None, protection=None):
    now = now or _now()
    s = _state(engine, owner, now, protection)
    cards = [_card(s, pod, members, _position(s, members)) for pod, members in _groups(owner, s).items()]

    def newest_first(items):
        return sorted(items, key=lambda c: (_sortable(c['since']), c['id']), reverse=True)

    window = _session_window(s['session'])
    done = []
    today = now.astimezone().date()
    for card in cards:
        if card['kind'] != 'applied':
            continue
        saved = s['confirmed'][card['job_id']] if card['job_id'] in s['confirmed'] else None
        submitted = datetime.fromisoformat(card['since'].replace('Z', '+00:00'))
        is_today = submitted.astimezone().date() == today
        recorded = datetime.fromisoformat(saved['recorded_at']) if saved and saved['recorded_at'] else None
        in_session = bool(window and recorded and window[0] <= recorded and (window[1] is None or recorded <= window[1]))
        if is_today or in_session:
            done.append({**card, 'today': is_today, 'this_session': in_session})
    done = newest_first(done)
    stages = []
    for number, name in enumerate(STAGES, 1):
        if number == 8:
            here = done
        else:
            here = newest_first(c for c in cards if c['stage'] == number and c['kind'] in ('belt', 'waiting', 'new'))
        drawn = DISCOVERED_DRAWN if number == 1 else 2 if number == 8 else DRAWN
        stages.append({'number': number, 'name': name, 'count': len(here), 'pods': here[:drawn],
                       'older': sum(c['kind'] == 'older' for c in cards) if number == 2 else 0})
    lanes = {}
    for lane in LANES:
        here = newest_first(c for c in cards if c['kind'] == lane)
        lanes[lane] = {'count': len(here), 'pods': here[:DRAWN]}
    session = s['session']
    _describe(engine, s, [c for group in [*stages, *lanes.values()] for c in group['pods']])
    return {'stages': stages, 'lanes': lanes, 'done': done,
            'totals': {'active': sum(c['kind'] in ('belt', 'waiting') for c in cards),
                       'waiting_for_you': sum(c['kind'] == 'belt' and c['step'] == 'Ready for you to review and submit'
                                              for c in cards),
                       'completed': len(done)},
            'session': {'label': session['label'], 'started_at': session['started_at'],
                        'ended_at': session['ended_at']} if session else None}


def _describe(engine, s, cards):
    """Add location and verified salary to the few pods that are drawn."""
    with engine.db.connect() as conn:
        for card in cards:
            row = conn.execute('SELECT payload_json FROM job_observations WHERE job_id=? ORDER BY observed_at DESC LIMIT 1',
                               (card['job_id'],)).fetchone()
            card['location'] = json.loads(row[0]).get('location', '') if row else ''
            card['salary'] = next((salary for e in reversed(s['events'].get(card['job_id'], ()))
                                   if e['stage'] == 'fit' and e['outcome'] == 'passed'
                                   and (salary := json.loads(e['evidence_json']).get('salary'))), '')


def _sortable(value):
    try:
        instant = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return instant.astimezone(timezone.utc).isoformat()
    except ValueError:
        return ''


def pod_detail(engine, owner, pod_id, *, now=None, protection=None):
    now = now or _now()
    s = _state(engine, owner, now, protection)
    groups = _groups(owner, s)
    if pod_id not in groups:
        raise ValueError('That job is not on the board.')
    members = groups[pod_id]
    card = _card(s, pod_id, members, _position(s, members))
    events = sorted((e for job in members for e in s['events'].get(job, ())), key=lambda e: e['id'])
    passed = {e['stage']: json.loads(e['evidence_json']) for e in events if e['outcome'] == 'passed'}
    marks = ','.join('?' * len(members))
    with engine.db.connect() as conn:
        found_on = [r[0] for r in conn.execute(f'SELECT DISTINCT source FROM job_sources WHERE job_id IN ({marks})', tuple(members))]
        alerts = [r[0] for r in conn.execute(f"""SELECT DISTINCT json_extract(payload_json,'$.provenance.discovery_source')
            FROM job_observations WHERE job_id IN ({marks})""", tuple(members)) if r[0]]
        payload = conn.execute(f'SELECT payload_json FROM job_observations WHERE job_id IN ({marks}) ORDER BY observed_at DESC LIMIT 1',
                               tuple(members)).fetchone()
    observed = json.loads(payload[0]) if payload else {}
    job = s['jobs'][card['job_id']]
    official = passed.get('verify', {}).get('official_url') or passed.get('autofill', {}).get('form_url') or ''
    if not official and card['kind'] == 'applied':
        official = s['confirmed'][card['job_id']]['destination']
    route = posting_identity(official, job['company'], job['title']) if official else None
    applies_on = route[0].title() if route else (urlsplit(official).hostname or '') if official else ''
    role = (normalized(job['company']), normalized(job['title']))
    possible = sum((normalized(j['company']), normalized(j['title'])) == role for i, j in s['jobs'].items() if i not in members)
    fit = passed.get('fit')
    documents = passed.get('documents')
    autofill = passed.get('autofill')
    saved = s['confirmed'].get(card['job_id']) if card['kind'] == 'applied' else None
    receipt = {'proof': card['step'], 'submitted_at': saved['submitted_at'], 'destination': saved['destination'],
               'application_id': saved['application_id']} if saved else None
    return {**card, 'receipt': receipt, 'location': observed.get('location', ''), 'official_url': employer_link(official) if official else '',
            'listing_url': job['url'], 'applies_on': applies_on,
            'found_on': sorted(set(alerts or found_on)), 'found_at': min(s['jobs'][j]['created_at'] for j in members),
            'possible_copies': possible, 'job_ids': sorted(members),
            'fit': fit, 'documents': [Path(f['path']).name for f in documents.get('files', [])] if documents else [],
            'document_run': documents.get('run_id', '') if documents else '',
            'blanks': autofill['blank'] if autofill else [],
            'timeline': [{'stage': STAGE_NUMBER[e['stage']], 'name': STAGES[STAGE_NUMBER[e['stage']] - 1],
                          'outcome': e['outcome'], 'reason': e['reason'], 'actor': e['actor'], 'at': e['occurred_at']}
                         for e in events]}
