"""The Ready for Review answer queue: what blocks each parked application, and the user's answers.

It writes one file, review_answers.json, and no database record. The pipeline records are only read, so a
job that is submitted, waiting for a receipt, uncertain or closed is locked and cannot be resumed again.
A saved answer is not a resumed application, and neither is a submission: only a receipt makes a job Applied.
A worker claims a job before touching its form, so two never work on one. Answers survive any failure.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
import json
import os
import sqlite3
from uuid import uuid4
from time import monotonic, sleep

from . import pipeline, saved_documents
from .application_folders import publication
from .posting_review import employer_link

ANSWERS_FILE = 'review_answers.json'
# text: typed answer. choice: one of the options. employer: certification or consent, only on the employer's form.
# submit: the form is filled and only the user's Submit click is left.
KINDS = ('text', 'choice', 'employer', 'submit')
WATCH_FILE = 'review_watch.json'
CLAIM_FOR = timedelta(minutes=30)
OPEN_FORM_LIMIT = 5
WORKER_LIMIT = 2
MAX_LAPSES = 3   # claims a worker may abandon before the job is failed instead of retried
LOCKED = {'applied': 'Already submitted', 'waiting': 'Submitted, waiting for a receipt',
          'uncertain': 'Submission uncertain: do not apply again', 'closed': 'Posting closed',
          'skipped': 'Set aside: not applying', 'dropped': 'Not pursuing'}


@contextmanager
def _only_watcher(engine):
    """Held for one watcher's whole life; the system frees it however that process ends."""
    with engine.workspace.path('review-watcher.lock').open('a+b') as handle:
        handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            handle.seek(0)
            if os.name == 'nt':
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def _lock(engine):
    """Held across processes: the dashboard and each worker's command line write the same file."""
    with publication(engine.workspace.path('review-lock')):
        yield


def _read(engine):
    path = engine.workspace.path(ANSWERS_FILE)
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        # Never overwrite answers we cannot read.
        raise ValueError('The saved review answers cannot be read. Nothing was changed.') from None


def _write(engine, data):
    path = engine.workspace.path(ANSWERS_FILE)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(temporary, path)


def _mine(data, owner):
    return data.setdefault(owner, {'jobs': {}, 'standard': {}})


def _positions(engine, owner):
    """job_id -> pipeline kind, so a copy of a submitted posting is locked too."""
    s = pipeline._state(engine, owner, pipeline._now())
    result = {}
    for members in pipeline._groups(owner, s).values():
        position = pipeline._position(s, members)
        kind = 'dropped' if position[0] == 'skipped' and position[3] == pipeline.NOT_PURSUING else position[0]
        result.update(dict.fromkeys(members, kind))
    return result, s['jobs']


def _key(text):
    return ' '.join(str(text).lower().split())


def _text(value, limit=4000):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError('An answer or question is not text, or is too long.')
    return value.strip()


def add(engine, owner, item):
    """Save what one parked job is waiting on. Saving it again keeps answers to unchanged questions."""
    positions, jobs = _positions(engine, owner)
    job_id = item.get('job_id') or pipeline.find_job(engine, item.get('form_url', ''))
    if job_id not in jobs:
        raise ValueError('Record the job with add-application first.')
    form_url = employer_link(item.get('form_url', ''))
    if not form_url:
        raise ValueError("Give the employer's own form address.")
    questions = []
    for number, question in enumerate(item.get('questions') or [], 1):
        kind = question.get('kind')
        options = [_text(o, 300) for o in question.get('options') or []]
        if kind not in KINDS or not _text(question.get('text', '')) or (kind == 'choice' and not options):
            raise ValueError('Each question needs its wording and a kind: ' + ', '.join(KINDS) + '.')
        questions.append({'id': str(question.get('id') or f'q{number}'), 'text': _text(question['text']), 'kind': kind,
                          'options': options, 'suggestion': _text(question.get('suggestion', '')),
                          'needs_user': _text(question.get('needs_user', ''), 500)})
        limit = question.get('char_limit')
        if isinstance(limit, int) and limit > 0:   # the employer's limit on a written answer
            questions[-1]['char_limit'] = limit
    # 'queued': a verified posting with nothing to ask yet, waiting for a worker.
    if not questions and not item.get('queued'):
        raise ValueError('A parked job needs at least one question.')
    with _lock(engine):
        if _positions(engine, owner)[0].get(job_id) == 'dropped':
            raise ValueError('This job is marked Not Pursuing. Stop work on it; only you can restore it.')
        data = _read(engine)
        saved = _mine(data, owner)['jobs']
        old = saved.get(job_id, {})
        if item.get('queued') and not questions and old:
            return {'result': 'already queued', 'job_id': job_id}
        filled = any(q['kind'] == 'submit' for q in questions)
        wording = {q['id']: q['text'] for q in old.get('questions', [])}
        saved[job_id] = {
            'company': jobs[job_id]['company'], 'title': jobs[job_id]['title'], 'form_url': form_url,
            'form_note': _text(item.get('form_note', ''), 500), 'questions': questions,
            'answers': {q['id']: old['answers'][q['id']] for q in questions
                        if q['id'] in old.get('answers', {}) and wording.get(q['id']) == q['text']},
            'form': 'open' if filled else item.get('form', old.get('form', 'none')),
            'tab': _text(item.get('tab', old.get('tab', '')), 300),
            'tab_id': _text(item.get('tab_id', old.get('tab_id', '')), 80),
            'filled': filled, 'claim': None if filled else old.get('claim'),
            'drafted_at': pipeline._now().isoformat(),
            'reported_submitted_at': old.get('reported_submitted_at', ''),
            'checked_at': old.get('checked_at', ''), 'progress_at': pipeline._now().isoformat(),
            'draft_sent': old.get('draft_sent'),
            'stop_requested': old.get('stop_requested', ''), 'close_tab': old.get('close_tab', ''),
        }
        _write(engine, data)
    _file(engine, owner, job_id)
    return {'result': 'saved', 'job_id': job_id}


def _file(engine, owner, job_id):
    """Keep the job's folder current. A folder problem must not lose a saved answer."""
    try:
        saved_documents.save(engine, owner, job_id)
    except (ValueError, OSError, KeyError):
        pass


def _form(entry):
    return entry.get('form') or ('open' if any(q['kind'] == 'submit' for q in entry['questions']) else 'none')


def _claimed(entry):
    claim = entry.get('claim')
    if claim and pipeline._now() - datetime.fromisoformat(claim['at']) < CLAIM_FOR:
        return claim['worker']
    return ''


def _unanswered(entry):
    return sum(q['kind'] in ('text', 'choice') and not entry['answers'].get(q['id']) for q in entry['questions'])


def _section(entry, kind):
    """done, questions, working, manual (only your step is left) or ready (waiting for a worker)."""
    if LOCKED.get(kind) or entry['reported_submitted_at']:
        return 'done'
    if _unanswered(entry):
        return 'questions'
    if _claimed(entry):
        return 'working'
    return 'manual' if entry.get('held') or entry.get('filled', _form(entry) == 'open') else 'ready'


def _view(job_id, entry, standard, kind, wait=''):
    questions = []
    for q in entry['questions']:
        approved = standard.get(_key(q['text']), '')
        usable = approved if q['kind'] == 'text' or approved in q['options'] else ''
        questions.append({**q, 'answer': entry['answers'].get(q['id'], ''), 'approved': usable})
    section, missing = _section(entry, kind), _unanswered(entry)
    status = {'done': LOCKED.get(kind) or 'You reported submitting this',
              'questions': f'Needs {missing} answer' + ('s' if missing > 1 else ''),
              'working': f'In progress: {_claimed(entry)} is filling the form',
              'manual': ('Failed: see the note' if entry.get('failed') else 'Blocked: see the note')
                        if entry.get('held') else 'Complete: your step on the employer form',
              'ready': wait if wait and _form(entry) != 'open' else 'Ready to resume: queued for a worker'}[section]
    return {'job_id': job_id, 'company': entry['company'], 'title': entry['title'], 'form_url': entry['form_url'],
            'form_note': entry['form_note'], 'questions': questions, 'status': status, 'section': section,
            'locked': section == 'done', 'form': _form(entry),
            # Sent, or reported as sent, with no receipt yet: shown apart from the confirmed count.
            'no_receipt': kind in ('waiting', 'uncertain') or bool(entry['reported_submitted_at'] and kind not in LOCKED),
            'state': 'failed' if entry.get('failed') and section != 'done' else
                     {'working': 'active', 'ready': 'waiting', 'done': 'done'}.get(section, 'blocked'),
            'archived': bool(entry.get('archived')),
            'not_pursuing': kind == 'dropped' and not entry['reported_submitted_at'],
            'stopping': bool(entry.get('stop_requested') and _claimed(entry)), 'tab': entry.get('tab', ''),
            'progress_at': entry.get('progress_at', ''), 'checked_at': entry.get('checked_at', ''),
            'reviewed_at': entry.get('reviewed_at', ''), 'held': bool(entry.get('held'))}


def _stopping(entry):
    """You stopped pursuing a job a worker is still on: it holds its slot until that worker lets go."""
    return bool(entry.get('stop_requested') and _claimed(entry))


def _open_forms(entries, positions, besides=''):
    return sum(j != besides and (_stopping(e) or _section(e, positions.get(j)) != 'done'
                                 and (_form(e) == 'open' or bool(_claimed(e))))
               for j, e in entries.items())


def _working(entries, positions):
    return [j for j, e in entries.items() if _stopping(e) or _section(e, positions.get(j)) == 'working']


def _interrupted(entry):
    """A worker started this form and did not finish it: a lapsed claim, or a kept but incomplete form."""
    return bool(entry.get('claim') or entry.get('interrupted')) or (_form(entry) == 'open' and not entry.get('filled'))


def _claimable(entries, positions, groups=()):
    """Ready job IDs a worker may take now: within the worker and open-form limits, never two on one posting.

    Interrupted forms come first, then jobs the user has answered, then newly queued postings.
    """
    if len(_working(entries, positions)) >= WORKER_LIMIT:
        return []
    busy = set()
    for members in groups:
        held = [j for j in members if j in entries
                and (_claimed(entries[j]) or _form(entries[j]) == 'open')]
        if any(j in entries and entries[j]['reported_submitted_at'] for j in members):
            busy.update(members)
        elif held:
            busy.update(j for j in members if j != held[0])
    free = [j for j, e in entries.items() if j not in busy and _section(e, positions.get(j)) == 'ready'
            and (_form(e) == 'open' or _open_forms(entries, positions, j) < OPEN_FORM_LIMIT)]
    return sorted(free, key=lambda j: (not _interrupted(entries[j]), not entries[j]['answers']))


def _groups(engine, owner):
    """Saved copies of one posting."""
    s = pipeline._state(engine, owner, pipeline._now())
    return [list(members) for members in pipeline._groups(owner, s).values()]


def _lapsed(mark):
    return not mark or pipeline._now() - datetime.fromisoformat(mark['at']) >= CLAIM_FOR


def _to_draft(entry, kind):
    """Question IDs the Career Specialist has not been asked about, or was asked and never answered."""
    if _section(entry, kind) != 'questions':
        return []
    open_ids = [q['id'] for q in entry['questions'] if q['kind'] in ('text', 'choice')
                and not (q.get('suggestion') or q.get('needs_user') or entry['answers'].get(q['id']))]
    sent = entry.get('draft_sent')
    if not sent:
        return open_ids
    # A save after the dispatch means the specialist's result arrived: only new questions go again.
    answered = entry.get('drafted_at', '') > sent['at']
    return [i for i in open_ids if i not in sent['ids'] or (not answered and _lapsed(sent))]


def _to_review(entry, kind):
    """A filled form the Quality Reviewer has not passed."""
    return (_section(entry, kind) == 'manual' and not entry.get('held') and _form(entry) == 'open'
            and not entry.get('reviewed_at') and _lapsed(entry.get('review_sent')))


def _watch(engine):
    try:
        seen = json.loads(engine.workspace.path(WATCH_FILE).read_text(encoding='utf-8'))
        return seen if isinstance(seen, dict) else {}
    except (OSError, ValueError):
        return {}


def _keep_watch(engine, watch):
    path = engine.workspace.path(WATCH_FILE)
    temporary = path.with_name(f'{WATCH_FILE}.{os.getpid()}.tmp')
    temporary.write_text(json.dumps(watch), encoding='utf-8')
    for _ in range(10):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:  # the dashboard is reading it this instant
            sleep(.05)
    temporary.unlink(missing_ok=True)


def _fresh(watch, seconds=45):
    try:
        return pipeline._now() - datetime.fromisoformat(watch['at']) < timedelta(seconds=seconds)
    except (KeyError, TypeError, ValueError):
        return False


def _watching(engine):
    watch = _watch(engine)
    return _fresh(watch) and not watch.get('exited')


def _moment(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp() if value else 0


def _recorded(engine, owner):
    """job_id -> when its newest pipeline step was recorded."""
    with engine.db.connect() as conn:
        return {r[0]: r[1] for r in conn.execute(
            'SELECT job_id,occurred_at FROM pipeline_events WHERE applicant_id=? ORDER BY id', (owner,))}


AWAITING_PROOF = 'You reported submitting; waiting for the confirmation'


def placements(engine, owner):
    """job_id -> (airport desk, step) for unfinished queue jobs: Final Review only once the form is checked complete."""
    result = {}
    for job_id, e in _mine(_read(engine), owner)['jobs'].items():
        if e['reported_submitted_at']:
            result[job_id] = (5, AWAITING_PROOF)
        elif _unanswered(e):
            result[job_id] = (4, 'Waiting for your answers')
        elif e.get('held'):
            result[job_id] = (4, 'Blocked: needs you on the employer site')
        elif e.get('filled', _form(e) == 'open'):
            result[job_id] = (5, 'Ready for you to review and submit')
        else:
            result[job_id] = (4, 'Filling the form' if _claimed(e) else 'Queued to fill')
    return result


def queue(engine, owner):
    mine = _mine(_read(engine), owner)
    if not mine['jobs']:
        return {'jobs': [], 'claude_watching': _watching(engine), 'open_forms': 0, 'open_form_limit': OPEN_FORM_LIMIT}
    positions, _ = _positions(engine, owner)
    used, watching = _open_forms(mine['jobs'], positions), _watching(engine)
    wait = (f'Waiting for a free form slot: {used} of {OPEN_FORM_LIMIT} are in use' if used >= OPEN_FORM_LIMIT
            else '' if watching else 'Waiting for Claude')
    recorded = _recorded(engine, owner)
    jobs = [{**_view(j, e, mine['standard'], positions.get(j), wait),
             'progress_at': max(e.get('progress_at', ''), recorded.get(j, ''), key=_moment),
             'files': saved_documents.files_for(engine, owner, j)} for j, e in mine['jobs'].items()]
    order = ('questions', 'working', 'ready', 'manual', 'done')
    jobs.sort(key=lambda t: (order.index(t['section']), t['form'] != 'open', t['company'].lower(), t['title']))
    return {'jobs': jobs, 'claude_watching': watching or any(j['section'] == 'working' for j in jobs),
            'open_forms': used, 'open_form_limit': OPEN_FORM_LIMIT,
            'watcher': health(engine, owner, mine['jobs'], positions)}


def _open_entry(engine, owner, data, job_id):
    mine = _mine(data, owner)
    entry = mine['jobs'].get(job_id)
    if not entry:
        raise ValueError('That job is not in the review queue.')
    kind = _positions(engine, owner)[0].get(job_id)
    if kind in LOCKED or entry['reported_submitted_at']:
        raise ValueError((LOCKED.get(kind) or 'You reported submitting this') + '. It will not be applied to again.')
    return mine, entry


def save(engine, owner, job_id, answers, reusable=()):
    """Store the user's answers. `reusable` names the questions whose answer they approve for other jobs.

    Once every question has an answer the job is queued for a worker by itself.
    """
    if not isinstance(answers, dict) or not isinstance(reusable, (list, tuple)):
        raise ValueError('Answers could not be read.')
    with _lock(engine):
        data = _read(engine)
        mine, entry = _open_entry(engine, owner, data, job_id)
        questions = {q['id']: q for q in entry['questions']}
        changed = False
        for key, value in answers.items():
            question = questions.get(key)
            if not question or question['kind'] not in ('text', 'choice'):
                raise ValueError('Certifications, consents and Submit are done on the employer form, not here.')
            value = _text(value)
            if value and question['kind'] == 'choice' and value not in question['options']:
                raise ValueError('Choose one of the listed options.')
            changed |= value != entry['answers'].get(key, '')
            if value:
                entry['answers'][key] = value
            else:
                entry['answers'].pop(key, None)
        for key in reusable:
            if key in entry['answers']:
                mine['standard'][_key(questions[key]['text'])] = entry['answers'][key]
        if changed:
            for stale in ('held', 'lapses', 'failed'):
                entry.pop(stale, None)
            entry['filled'] = False  # a worker still has to put the new answer on the form
            entry.update(reviewed_at='', review_sent=None)
            entry['progress_at'] = pipeline._now().isoformat()
        _write(engine, data)
    _file(engine, owner, job_id)
    return {'message': 'Answers saved.'}


def claim(engine, owner, worker, job_id=''):
    """Give one ready job to one worker, or say why none can be taken."""
    worker = _text(worker, 60)
    if not worker:
        raise ValueError('Name the worker.')
    with _lock(engine):
        data = _read(engine)
        entries = _mine(data, owner)['jobs']
        positions = _positions(engine, owner)[0] if entries else {}
        free = _claimable(entries, positions, _groups(engine, owner) if entries else ())
        if job_id:
            free = [j for j in free if j == job_id]
        if not free:
            ready = sum(_section(e, positions.get(j)) == 'ready' for j, e in entries.items())
            return {'job': None, 'ready': ready,
                    'reason': 'Open-form limit reached; waiting for the user to submit.' if ready else 'Nothing is ready.'}
        chosen = free[0]
        recovered = _interrupted(entries[chosen])
        entries[chosen]['claim'] = {'worker': worker, 'at': pipeline._now().isoformat(),
                                    'answers': dict(entries[chosen]['answers'])}
        entries[chosen]['progress_at'] = entries[chosen]['claim']['at']
        entries[chosen].pop('interrupted', None)
        _write(engine, data)
        return {'job': _view(chosen, entries[chosen], _mine(data, owner)['standard'], positions.get(chosen)),
                'recovered': recovered}


def renew(engine, owner, job_id, worker):
    """Keep a claim alive while its worker is still running."""
    with _lock(engine):
        data = _read(engine)
        _, entry = _open_entry(engine, owner, data, job_id)
        if (entry.get('claim') or {}).get('worker') != worker:
            raise ValueError('Another worker holds this job.')
        entry['claim']['at'] = pipeline._now().isoformat()
        _write(engine, data)
    return {'result': 'renewed', 'job_id': job_id}


def release(engine, owner, job_id, worker, form, *, tab='', tab_id='', note=''):
    """A worker is done with a claimed job. 'open': checked complete, only the user's step is left.
    'partial': a form is kept but not complete. 'none': no form is kept.
    'blocked': no form is kept and it cannot be filled; `note` says why, and it is not retried."""
    if form not in ('open', 'partial', 'none', 'blocked'):
        raise ValueError("The form is 'open', 'partial', 'none' or 'blocked'.")
    with _lock(engine):
        data = _read(engine)
        stopped = _mine(data, owner)['jobs'].get(job_id)
        if stopped and stopped.get('stop_requested'):
            if _claimed(stopped) not in ('', worker):
                raise ValueError('Another worker holds this job.')
            stopped.update(claim=None, stop_requested='', close_tab=_text(tab_id or stopped.get('tab_id', ''), 80),
                           tab='', tab_id='', progress_at=pipeline._now().isoformat())
            _write(engine, data)
            return {'result': 'not pursuing', 'job_id': job_id,
                    'message': 'You were told to stop: close this form without submitting it.'}
        _, entry = _open_entry(engine, owner, data, job_id)
        if _claimed(entry) not in ('', worker):
            raise ValueError('Another worker holds this job.')
        claim = entry.get('claim') or {}
        if form == 'open' and claim.get('answers', entry['answers']) != entry['answers']:
            form, note = 'partial', 'An answer changed while the form was being filled; it will be filled again.'
        kept = form in ('open', 'partial')
        entry.update(claim=None, form='open' if kept else 'none', filled=form == 'open', held=form == 'blocked',
                     tab=_text(tab or entry.get('tab', ''), 300) if kept else '',
                     tab_id=_text(tab_id or entry.get('tab_id', ''), 80) if kept else '',
                     progress_at=pipeline._now().isoformat(), reviewed_at='', review_sent=None)
        entry['checked_at'] = entry['progress_at'] if kept else ''
        for stale in ('lapses', 'failed', 'interrupted'):  # this worker reported back
            entry.pop(stale, None)
        if note:
            entry['form_note'] = _text(note, 500)
        _write(engine, data)
    return {'result': 'released', 'job_id': job_id}


def checked(engine, owner, job_id, passed, note=''):
    """The Quality Reviewer's verdict on a filled form. A failed one goes back to a worker."""
    with _lock(engine):
        data = _read(engine)
        _, entry = _open_entry(engine, owner, data, job_id)
        if _form(entry) != 'open' or not entry.get('filled'):
            raise ValueError('There is no completely filled form to review.')
        entry['reviewed_at'] = pipeline._now().isoformat() if passed else ''
        entry['review_sent'] = None
        if not passed:
            entry['filled'] = False
        if note:
            entry['form_note'] = _text(note, 500)
        entry['progress_at'] = pipeline._now().isoformat()
        _write(engine, data)
    return {'result': 'passed' if passed else 'returned', 'job_id': job_id}


def supervise(engine, owner):
    """Recover claims whose worker stopped reporting. Deterministic; starts no agent and submits nothing."""
    recovered, failed = [], []
    with _lock(engine):
        data = _read(engine)
        entries = _mine(data, owner)['jobs']
        stale = [j for j, e in entries.items() if e.get('claim') and not _claimed(e)]
        if not stale:
            return {'recovered': recovered, 'failed': failed}
        positions = _positions(engine, owner)[0]
        for job_id in stale:
            entry = entries[job_id]
            entry['claim'] = None
            if LOCKED.get(positions.get(job_id)) or entry['reported_submitted_at'] or entry.get('stop_requested'):
                continue  # finished or dropped: nothing to retry
            entry['lapses'] = entry.get('lapses', 0) + 1
            entry['progress_at'] = pipeline._now().isoformat()
            if entry['lapses'] >= MAX_LAPSES:
                entry.update(held=True, failed=True, filled=False, form_note=(
                    f"Failed: a worker stopped without finishing {entry['lapses']} times. Not retried."))
                failed.append(job_id)
            else:
                entry['interrupted'] = True
                recovered.append(job_id)
        _write(engine, data)
    return {'recovered': recovered, 'failed': failed}


def health(engine, owner, entries, positions):
    """One plain statement of what the queue is doing, from saved state alone."""
    watch = _watch(engine)
    sections = [_section(e, positions.get(j)) for j, e in entries.items()]
    working = sections.count('working')
    pending = (sections.count('ready') + sum(bool(_to_draft(e, positions.get(j))) for j, e in entries.items())
               + sum(_to_review(e, positions.get(j)) for j, e in entries.items()))
    failed = sum(bool(e.get('failed')) and s != 'done' for e, s in zip(entries.values(), sections))
    jobs = lambda n: f"{n} job" + ('' if n == 1 else 's')
    if working:
        state, text = 'active', f'Active: Claude is working on {jobs(working)}.'
    elif _watching(engine):
        state, text = 'watching', 'Watching: Claude will pick up new work by itself.'
    elif watch.get('error'):
        state, text = 'failed', f"Failed: the queue watcher stopped ({watch['error']}). Ask Claude to resume the queue."
    elif pending and _fresh({'at': watch.get('handed_over_at')}, 600):
        state, text = 'handed_over', 'Handed to Claude: work was passed on and is being picked up.'
    elif pending:
        state, text = 'waiting', (f'Waiting for Claude: {jobs(pending)} ready and nothing is watching. '
                                  'Open the AI Job Engine | Lead session and say “resume the queue”.')
    else:
        state, text = 'idle', ('Not watching: nothing is ready. New answers will wait until you ask Claude to '
                               'resume the queue.')
    if failed:
        text += f' {jobs(failed)} failed and will not be retried.'
    return {'state': state, 'text': text}


def dispatch(engine, owner):
    """Everything to hand to a specialist now, claimed or marked so it is not handed out twice.

    It starts no agent: the Claude session that runs this command does that.
    """
    supervise(engine, owner)
    fill = []
    while True:
        entries = _mine(_read(engine), owner)['jobs']
        names = {_claimed(e) for e in entries.values()}
        slot = next((f'worker-{i}' for i in range(1, WORKER_LIMIT + 1)
                     if not any(n.startswith(f'worker-{i}-') for n in names)), '')
        # A new name for every claim, so a stale worker cannot release its successor's.
        worker = f'{slot}-{uuid4().hex[:6]}' if slot else ''
        taken = claim(engine, owner, worker) if worker else {'job': None}
        if not taken['job']:
            break
        fill.append({'worker': worker, 'recovered': taken['recovered'], **taken['job']})
    draft, review = [], []
    with _lock(engine):
        data = _read(engine)
        entries = _mine(data, owner)['jobs']
        positions = _positions(engine, owner)[0] if entries else {}
        now = pipeline._now().isoformat()
        for job_id, e in entries.items():
            what = {'job_id': job_id, 'company': e['company'], 'title': e['title'], 'form_url': e['form_url'],
                    'tab_id': e.get('tab_id', '')}
            ids = _to_draft(e, positions.get(job_id))
            if ids:
                sent = (e.get('draft_sent') or {}).get('ids', [])
                e['draft_sent'] = {'at': now, 'ids': sorted(set(sent) | set(ids))}
                draft.append({**what, 'questions': [q for q in e['questions'] if q['id'] in ids]})
            if _to_review(e, positions.get(job_id)):
                e['review_sent'] = {'at': now}
                review.append(what)
        if draft or review:
            _write(engine, data)
    return {'fill': fill, 'draft': draft, 'review': review}


def stop_pursuing(engine, owner, job_id):
    """Your decision to drop the whole job. Keeps the posting, answers, documents and history; restore() undoes it."""
    with _lock(engine):
        data = _read(engine)
        entry = _mine(data, owner)['jobs'].get(job_id)
        if not entry:
            raise ValueError('That job is not in the review queue.')
        kind = _positions(engine, owner)[0].get(job_id)
        copies = next((m for m in _groups(engine, owner) if job_id in m), [job_id])
        entries = _mine(data, owner)['jobs']
        reported = any(entries[m]['reported_submitted_at'] for m in copies if m in entries)
        if kind in ('applied', 'waiting', 'uncertain') or reported:
            raise ValueError((LOCKED.get(kind) or 'You reported submitting this')
                             + '. A submitted application cannot be marked Not Pursuing.')
        if kind == 'dropped':
            return {'message': f"{entry['company']} is already marked Not Pursuing."}
        pipeline.record(engine, owner, job_id, 'fit', 'skipped', actor='user',
                        reason=pipeline.NOT_PURSUING)
        now, worker = pipeline._now().isoformat(), ''
        for copy in (entries.get(member) for member in copies):
            if not copy:
                continue
            busy = _claimed(copy)
            worker = worker or busy
            if busy:  # the worker keeps its claim, and the form slot, until it confirms it has let go
                copy.update(stop_requested=now, stop_sent=False)
            else:
                copy.update(claim=None, close_tab=copy.get('tab_id', ''), tab='', tab_id='')
            copy.update(form='none', filled=False, reviewed_at='', checked_at='', review_sent=None,
                        draft_sent=None, progress_at=now)
            copy.pop('show_requested', None)
        _write(engine, data)
    _file(engine, owner, job_id)
    tail = (' A worker is on its form: it is told to stop, and keeps the form slot until it does. If it has already'
            ' clicked Submit, the job will show as submitted instead.') if worker else ''
    return {'message': f"{entry['company']} is marked Not Pursuing.{tail}", 'worker': worker}


def restore(engine, owner, job_id):
    """Undo stop_pursuing. The form is filled again from the saved answers."""
    with _lock(engine):
        data = _read(engine)
        entry = _mine(data, owner)['jobs'].get(job_id)
        if not entry:
            raise ValueError('That job is not in the review queue.')
        if _positions(engine, owner)[0].get(job_id) != 'dropped':
            raise ValueError('Only a job you marked Not Pursuing can be restored.')
        if _stopping(entry):
            raise ValueError('A worker is still letting go of this form. Restore it in a moment.')
        for members in _groups(engine, owner):
            if job_id in members:
                for member in members:
                    pipeline.restore_skipped(engine, owner, member)
        entry.update(stop_requested='', claim=None, form='none', filled=False,
                     progress_at=pipeline._now().isoformat())
        _write(engine, data)
    return {'message': f"{entry['company']} is back in the queue."}


def archive(engine, owner, job_id):
    """Stop showing a sent job that has no confirmation. Its record and its lock against re-applying stay,
    and a confirmation email can still count it as applied."""
    with _lock(engine):
        data = _read(engine)
        entry = _mine(data, owner)['jobs'].get(job_id)
        positions, _ = _positions(engine, owner)
        if not entry or not _view(job_id, entry, {}, positions.get(job_id))['no_receipt']:
            raise ValueError('Only a submitted job with no email yet can be archived.')
        entry['archived'] = True
        _write(engine, data)
    return {'message': f"{entry['company']} is archived. It will not be applied to again."}


def awaiting_receipt(engine, owner):
    """Queued jobs with no recorded submission, one per posting: an employer email may still confirm them."""
    entries = _mine(_read(engine), owner)['jobs']
    if not entries:
        return []
    state = pipeline._state(engine, owner, pipeline._now())
    result, seen = [], set()
    for members in pipeline._groups(owner, state).values():
        mine = [j for j in members if j in entries]
        if not mine or pipeline._position(state, members)[0] == 'applied':
            continue
        job_id = mine[0]
        if job_id in seen:
            continue
        seen.update(members)
        job = state['jobs'][job_id]
        result.append({'job_id': job_id, 'company': job['company'], 'title': job['title'],
                       'form_url': entries[job_id]['form_url'], 'saved_at': job['created_at'],
                       'copies': set(members)})
    return result


def mark(engine, owner, job_id, what):
    """'submitted': the user says they sent it, so lock it until a receipt is recorded.
    'show': the user wants the filled form. Only Claude can bring its browser tab forward, so ask it to.
    'skip_application' / 'restore': stop pursuing the whole job, or undo that."""
    if what == 'skip_application':
        return stop_pursuing(engine, owner, job_id)
    if what == 'restore':
        return restore(engine, owner, job_id)
    if what == 'archive':
        return archive(engine, owner, job_id)
    if what not in ('submitted', 'show'):
        raise ValueError('Unknown review action.')
    with _lock(engine):
        data = _read(engine)
        _, entry = _open_entry(engine, owner, data, job_id)
        if what == 'show':
            if _form(entry) != 'open':
                raise ValueError('No filled form is kept for this job.')
            entry['show_requested'] = pipeline._now().isoformat()
            _write(engine, data)
            by_hand = f"In Claude's Browser pane, click the tab “{entry.get('tab') or entry['company']}”."
            return {'message': 'Claude is bringing the filled form forward. If it does not appear: ' + by_hand
                    if _watching(engine) else 'Claude is busy or not running, so your request is queued. ' + by_hand}
        entry['reported_submitted_at'] = entry['progress_at'] = pipeline._now().isoformat()
        entry['claim'] = None
        _write(engine, data)
    return {'message': 'Locked so it is not applied to twice. Claude still needs the confirmation to record it.'}


def _events(engine, owner):
    """Take the pending Open Application clicks and reported submissions, each once."""
    with _lock(engine):
        data = _read(engine)
        entries = _mine(data, owner)['jobs']
        show, confirm, close, stop = [], [], [], []
        positions = _positions(engine, owner)[0] if entries else {}
        for job_id, e in entries.items():
            what = {'job_id': job_id, 'company': e['company'], 'title': e['title'], 'tab': e.get('tab', ''),
                    'tab_id': e.get('tab_id', '')}
            if e.get('stop_requested') and not _claimed(e):  # the worker never answered and its claim lapsed
                e.update(claim=None, stop_requested='', close_tab=e.get('tab_id', ''), tab='', tab_id='')
                what['tab_id'] = ''
            elif e.get('stop_requested') and not e.get('stop_sent'):
                e['stop_sent'] = True
                stop.append({**what, 'worker': _claimed(e)})
            if positions.get(job_id) == 'applied' and e.get('tab_id'):  # confirmed: the kept form is finished with
                e.update(claim=None, close_tab=e['tab_id'], tab='', tab_id='')
            if tab := e.pop('close_tab', ''):
                close.append({**what, 'tab_id': tab})
            if e.pop('show_requested', None):
                show.append(what)
            if e['reported_submitted_at'] and not e.get('confirm_sent') and positions.get(job_id) != 'applied':
                e['confirm_sent'] = True
                confirm.append(what)
        if show or confirm or close or stop:
            _write(engine, data)
    return show, confirm, close, stop


def wait(engine, owner, seconds, *, every=2, patience=30):
    """Block until there is something new for Claude to do, keeping a heartbeat while it waits.

    Work already handed over wakes Claude again only if it changes or nobody takes it for half an hour,
    so restarting the watcher never turns into a loop.
    """
    with _only_watcher(engine) as alone:
        if not alone:
            return {'already_watching': True}
        return _watch_queue(engine, owner, seconds, every, patience)


def _watch_queue(engine, owner, seconds, every, patience):
    end = monotonic() + seconds
    me, failures = os.getpid(), 0
    while True:
        try:
            watch = _watch(engine)
            watch.update(at=pipeline._now().isoformat(), pid=me, exited=False, error='')
            _keep_watch(engine, watch)
            supervise(engine, owner)
            entries = _mine(_read(engine), owner)['jobs']
            positions = _positions(engine, owner)[0] if entries else {}
            found = {'claimable': _claimable(entries, positions, _groups(engine, owner)) if entries else [],
                     'draft': [j for j, e in entries.items() if _to_draft(e, positions.get(j))],
                     'review': [j for j, e in entries.items() if _to_review(e, positions.get(j))]}
            told = watch.get('told', {})
            # Any queue change (a claim or release too) makes ready work news again; nothing else does.
            moved = max((e.get('progress_at', '') for e in entries.values()), default='')
            marks = {f'{kind}:{j}': moved if kind == 'claimable' else entries[j].get('progress_at', '')
                     for kind, ids in found.items() for j in ids}
            new = any(told.get(key, {}).get('mark') != mark or _lapsed(told.get(key))
                      for key, mark in marks.items())
            show, confirm, close, stop = _events(engine, owner)
            found.update(show=show, confirm=confirm, close=close, stop=stop)
            if new or show or confirm or close or stop or monotonic() >= end:
                now = pipeline._now().isoformat()
                watch.update(exited=True, told={k: {'mark': m, 'at': told[k]['at'] if told.get(k, {}).get('mark') == m
                                                    and not _lapsed(told[k]) else now} for k, m in marks.items()})
                if marks or show or confirm or close or stop:
                    watch['handed_over_at'] = now
                _keep_watch(engine, watch)
                return found
            failures = 0
        except (sqlite3.OperationalError, OSError, ValueError) as error:
            failures += 1  # a locked database clears by itself; a broken file does not
            if failures >= patience:
                _keep_watch(engine, {**_watch(engine), 'exited': True, 'error': str(error)[:200]})
                raise
        sleep(every)
