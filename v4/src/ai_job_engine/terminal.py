"""The airport terminal view: six desks over the pipeline records, and flights of fifteen confirmations.

Nothing here writes to the database. The one file it writes, terminal_flights.json, remembers when flight
counting began (the first time the terminal was read) and which confirmed applications already filled a
flight, so nobody boards twice. Deleting it changes no record; counting just starts again from then.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from threading import Lock

from . import career_relevance
from . import expired
from . import pipeline

FLIGHT_SIZE = 15
FLIGHTS_FILE = 'terminal_flights.json'
WORKING_FOR = timedelta(minutes=30)
STATIONS = (
    ('Job Discovery', 'Python searches the job sources and saves new postings', 'Python'),
    ('Posting & Duplicate Check', 'Claude checks the official posting and career fit; Python checks for duplicates', 'Claude and Python'),
    ('Resume & Cover Letter', 'Claude prepares the resume and cover letter', 'Claude'),
    ('Application Autofill', 'Claude fills the employer form in the built-in browser', 'Claude'),
    ('Final Review', 'You review the form and submit it yourself', ''),
    ('Submission Confirmation', 'Python records the employer confirmation', 'Python'),
)
# Pipeline step a job is waiting for -> desk. Step 8 (applied) is the gate.
DESK_OF_STEP = {1: 1, 2: 2, 3: 2, 4: 2, 5: 3, 6: 4, 7: 5, 8: 6}
DESK_OF_STAGE = {'verify': 2, 'duplicate_check': 2, 'fit': 2, 'documents': 3, 'autofill': 4, 'review': 5}
# Progress counts only what is on record: the saved posting, each of these steps passed, and a confirmed submission.
COUNTED_STEPS = ('verify', 'duplicate_check', 'fit', 'documents', 'autofill')
TOTAL_STEPS = len(COUNTED_STEPS) + 2
_flights_lock = Lock()


def _read_flights(path):
    return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}


def flights(engine, owner, confirmed, now):
    """Seal every full group of FLIGHT_SIZE, oldest first. `confirmed` is one passenger per pod.

    Only confirmations recorded since counting began can board.
    """
    path = engine.workspace.path(FLIGHTS_FILE)
    with _flights_lock:
        try:
            data = _read_flights(path)
            began = owner not in data
            entry = data.setdefault(owner, {'since': pipeline._sortable(now.isoformat()), 'flights': []}) if began else data[owner]
            since, sealed = entry['since'], entry['flights']
            seen = {value for flight in sealed for p in flight['passengers'] for value in (p['id'], *p['job_ids'])}
        except (OSError, ValueError, KeyError, TypeError):
            # Never overwrite a record we cannot read: that could board the same people again.
            return {'error': 'The saved flight list cannot be read. No flight will depart.', 'size': FLIGHT_SIZE,
                    'number': 0, 'waiting': [], 'departed': []}
        waiting = sorted((p for p in confirmed if p['recorded_at'] >= since and p['id'] not in seen
                          and not seen.intersection(p['job_ids'])),
                         key=lambda p: (p['recorded_at'], p['id']))
        added = False
        while len(waiting) >= FLIGHT_SIZE:
            sealed.append({'number': len(sealed) + 1, 'sealed_at': now.isoformat(),
                           'passengers': waiting[:FLIGHT_SIZE]})
            waiting, added = waiting[FLIGHT_SIZE:], True
        if added or began:
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
            os.replace(temporary, path)
    return {'error': '', 'size': FLIGHT_SIZE, 'number': len(sealed) + 1, 'waiting': waiting, 'departed': sealed}


def _done(s, members, confirmed=False):
    passed = {e['stage'] for job in members for e in s['events'].get(job, ()) if e['outcome'] == 'passed'}
    return 1 + len(passed & set(COUNTED_STEPS)) + confirmed


def _traveler(s, card, members):
    app = s['apps'].get(card['job_id'])
    return {'id': card['id'], 'job_id': card['job_id'], 'company': card['company'], 'title': card['title'],
            'desk': DESK_OF_STEP[card['stage']], 'step': card['step'], 'since': card['since'],
            'kind': card['kind'], 'application_id': app['id'] if app else '', 'done': _done(s, members)}


def _inventory(engine, owner, s):
    with engine.db.connect() as conn:
        seen = conn.execute("SELECT job_id, json_extract(payload_json,'$.location'), "
                            "json_extract(payload_json,'$.source') FROM job_observations ORDER BY rowid").fetchall()
        confirmed = conn.execute('SELECT a.job_id, s.destination FROM confirmed_submissions s '
                                 'JOIN applications a ON a.id=s.application_id WHERE a.applicant_id=?', (owner,)).fetchall()
    jobs, sources = s['jobs'], {row[0]: row[2] for row in seen}
    closed, live = expired.load(engine.db.path.with_name(expired.FILE))
    result = career_relevance.counts(pipeline._groups(owner, s), jobs, {row[0]: row[1] for row in seen}, sources,
                                     closed, live, {r[0] for r in confirmed} | set(s['apps']))
    result['applied_from'] = career_relevance.applied_from([(r[0], r[1]) for r in confirmed], jobs, sources)
    return result


def terminal(engine, owner, *, now=None, protection=None, search=None, searching=False, user='You'):
    now = now or pipeline._now()
    s = pipeline._state(engine, owner, now, protection)
    today = now.astimezone().date()
    floor, ready, set_aside, confirmed, backlog = [], 0, [], [], {'new': 0, 'older': 0}
    applied = []
    confirmed_today = 0
    groups = pipeline._groups(owner, s)
    from . import review_answers
    queued = review_answers.placements(engine, owner)
    for pod, members in groups.items():
        position = pipeline._position(s, members)
        card = pipeline._card(s, pod, members, position)
        kind = card['kind']
        place = next((queued[j] for j in sorted(members) if j in queued), None)
        if place and place[1] == review_answers.AWAITING_PROOF and kind != 'applied':
            continue  # Already sent: listed under "Submitted, no email yet", with nothing for anyone to do.
        if place and kind not in ('applied', 'uncertain', 'waiting', 'closed', 'skipped'):
            ready += place[1] == 'Ready for you to review and submit'
            floor.append({**_traveler(s, card, members), 'desk': place[0], 'step': place[1], 'kind': 'belt'})
        elif kind in backlog:
            backlog[kind] += 1
        elif kind in pipeline.LANES:
            set_aside.append({**_traveler(s, card, members), 'desk': DESK_OF_STEP[card['stage']]})
        elif kind == 'applied':
            submitted = datetime.fromisoformat(card['since'].replace('Z', '+00:00'))
            confirmed_today += submitted.astimezone().date() == today
            saved = [s['confirmed'][j] for j in members if j in s['confirmed']]
            first = min(saved, key=lambda row: (row['recorded_at'] or row['submitted_at'], row['application_id']))
            confirmed.append({'id': first['application_id'], 'pod': pod, 'job_ids': sorted(members),
                              'company': card['company'], 'title': card['title'],
                              'submitted_at': first['submitted_at'], 'proof': card['step'],
                              'recorded_at': pipeline._sortable(first['recorded_at'] or first['submitted_at'])})
            applied.append({'id': pod, 'company': card['company'], 'title': card['title'], 'desk': 6,
                            'step': card['step'], 'since': first['submitted_at'], 'done': _done(s, members, True)})
        else:
            traveler = _traveler(s, card, members)
            ready += card['step'] == 'Ready for you to review and submit'
            floor.append(traveler)
    floor.sort(key=lambda t: (pipeline._sortable(t['since']), t['id']), reverse=True)

    events = sorted((e for job in s['events'] for e in s['events'][job]), key=lambda e: e['id'])

    def company(job_id):
        return s['jobs'][job_id]['company'] if job_id in s['jobs'] else 'Unknown employer'

    def described(event):
        return {'at': event['occurred_at'], 'who': event['actor'], 'company': company(event['job_id']),
                'what': f"{pipeline.STAGES[pipeline.STAGE_NUMBER[event['stage']] - 1]}: {event['outcome']}",
                'reason': event['reason']}

    started = {}  # pod -> its newest event, when that is a recent 'started'
    newest = {}
    for event in events:
        newest[s['pods'].get(event['job_id']) or pipeline._pod_id(owner, event['job_id'])] = event
    for pod, event in newest.items():
        if event['outcome'] == 'started' and now - datetime.fromisoformat(event['occurred_at']) < WORKING_FOR:
            started[pod] = event

    arrivals = sorted(confirmed, key=lambda p: p['recorded_at'])
    stations = []
    for number, (role, duty, handler) in enumerate(STATIONS, 1):
        here = [t for t in floor if t['desk'] == number]
        mine = [e for e in events if DESK_OF_STAGE.get(e['stage']) == number]
        last = described(mine[-1]) if mine else None
        if number == 5 and not last and here:
            # Nothing is recorded at review yet: the finished form is what put the job here.
            arrived = [e for e in events if e['job_id'] == here[0]['job_id']]
            last = described(arrived[-1]) if arrived else None
        working = next((t for t in here if t['id'] in started), None)
        blocked = next((t for t in set_aside if t['kind'] == 'blocked' and t['desk'] == number), None)
        assignment = working or (here[0] if here else None)
        if number == 1 and search:
            at = search.get('updated_at') or search.get('created_at') or ''
            if at and (not last or pipeline._sortable(at) > pipeline._sortable(last['at'])):
                last = {'at': at, 'who': 'python', 'company': '', 'reason': '',
                        'what': 'Job search ' + str(search.get('status', '')).lower()}
        if number == 6 and arrivals:
            last = {'at': arrivals[-1]['submitted_at'], 'who': 'python', 'company': arrivals[-1]['company'],
                    'what': 'Confirmation recorded: ' + arrivals[-1]['proof'], 'reason': ''}
        if number == 1 and searching:
            status, text = 'working', 'Python is searching for jobs'
        elif working:
            status, text = 'working', f"Working on {working['company']}"
        elif number == 5 and any(t['step'] == 'Ready for you to review and submit' for t in here):
            status, text = 'you', 'Waiting for you to review and submit'
        elif here:
            status, text = 'queued', f'{len(here)} waiting; no work in progress is recorded'
        elif blocked:
            status, text = 'blocked', f"Blocked: {blocked['company']}"
        elif last:
            status, text = 'idle', 'Idle'
        else:
            status, text = 'unknown', 'No recorded activity'
        stations.append({'number': number, 'role': role, 'duty': duty, 'status': status, 'text': text,
                         'handler': handler or user,
                         'assignment': f"{assignment['company']}: {assignment['title']}" if assignment and number != 6 else '',
                         'last': last, 'blocker': f"{blocked['company']}: {blocked['step']}" if blocked else '',
                         'waiting': len(here),
                         'unchecked': backlog['new'] if number == 1 else 0})

    activity = [described(e) for e in events[-40:]]
    activity += [{'at': p['submitted_at'], 'who': 'python', 'company': p['company'], 'reason': '',
                  'what': 'Confirmed submitted: ' + p['proof']} for p in arrivals[-20:]]
    activity.sort(key=lambda a: pipeline._sortable(a['at']), reverse=True)
    set_aside.sort(key=lambda t: (pipeline._sortable(t['since']), t['id']), reverse=True)
    counts = {lane: sum(t['kind'] == lane for t in set_aside) for lane in pipeline.LANES}
    drawn = [t for lane in pipeline.LANES for t in [x for x in set_aside if x['kind'] == lane][:50]]
    applied.sort(key=lambda t: (pipeline._sortable(t['since']), t['id']), reverse=True)
    return {'stations': stations, 'confirmed': applied[:100], 'steps': TOTAL_STEPS, 'floor': floor[:300], 'activity': activity[:40], 'set_aside': drawn,
            'set_aside_counts': counts, 'backlog': backlog, 'flights': flights(engine, owner, confirmed, now),
            'metrics': {'ready': ready, 'confirmed_today': confirmed_today, 'confirmed_total': len(confirmed),
                        'discovered_total': len(s['discovered']),
                        'inventory': _inventory(engine, owner, s)}}
