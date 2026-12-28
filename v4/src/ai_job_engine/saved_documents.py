"""Copies of each application's documents, in the existing company/role folders.

The résumé and cover letter are the files whose SHA-256 was recorded at the documents step, so a later edit
is never passed off as what was sent. Originals are only read and nothing already saved is overwritten.
No database record is written.
"""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path

from .application_folders import atomic, component, publication, safe

MANIFEST = '.submitted.json'
INDEX = 'submitted_documents.json'


def _rows(engine, owner, job_id=None):
    where, values = ('AND a.job_id=?', (owner, job_id)) if job_id else ('', (owner,))
    with engine.db.connect() as conn:
        return conn.execute(f"""SELECT a.job_id,a.id application_id,j.company,j.title,j.url,s.submitted_at,s.destination,
            s.confirmed_by,s.confirmation_type FROM confirmed_submissions s JOIN applications a ON a.id=s.application_id
            JOIN jobs j ON j.id=a.job_id WHERE a.applicant_id=? {where} ORDER BY s.submitted_at DESC""", values).fetchall()


def _evidence(engine, owner, job_id, stage):
    with engine.db.connect() as conn:
        row = conn.execute("""SELECT evidence_json FROM pipeline_events WHERE applicant_id=? AND job_id=? AND stage=?
            AND outcome='passed' ORDER BY id DESC LIMIT 1""", (owner, job_id, stage)).fetchone()
    return json.loads(row[0]) if row else {}


def _index(engine):
    path = engine.workspace.path(INDEX)
    return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}


def _job(engine, owner, job_id):
    """A job this applicant has worked on: an application, a recorded step or a place in the review queue."""
    from . import review_answers
    queued = job_id in review_answers._read(engine).get(owner, {}).get('jobs', {})
    with engine.db.connect() as conn:
        return conn.execute("""SELECT j.id job_id,j.company,j.title,j.url FROM jobs j WHERE j.id=? AND (?
            OR EXISTS(SELECT 1 FROM applications a WHERE a.job_id=j.id AND a.applicant_id=?)
            OR EXISTS(SELECT 1 FROM pipeline_events e WHERE e.job_id=j.id AND e.applicant_id=?))""",
            (job_id, queued, owner, owner)).fetchone()


def _answers(engine, owner, job_id):
    """The answers saved for this job in the review queue, as text."""
    from . import review_answers
    entry = review_answers._read(engine).get(owner, {}).get('jobs', {}).get(job_id, {})
    lines = [f"{q['text']}\n  {entry['answers'][q['id']]}" for q in entry.get('questions', [])
             if q['id'] in entry.get('answers', {})]
    return '\n'.join(lines) + '\n' if lines else ''


def save(engine, owner, job_id):
    """Copy one application's documents, posting link, saved answers and, once confirmed, its receipt.

    Unconfirmed work goes to 'Prepared', confirmed to 'Submitted'. Safe to run again.
    """
    rows = _rows(engine, owner, job_id)
    row = rows[0] if rows else _job(engine, owner, job_id)
    if not row:
        raise ValueError('Record the job with add-application first.')
    kind = 'Submitted' if rows else 'Prepared'
    posting = (_evidence(engine, owner, job_id, 'verify').get('official_url') or row['url']
               or (row['destination'] if rows else ''))
    sources, missing = [], []
    for item in _evidence(engine, owner, job_id, 'documents').get('files', []):
        path = Path(item['path'])
        data = path.read_bytes() if path.is_file() else b''
        if data and sha256(data).hexdigest() == item['sha256'].lower():
            sources.append((path.name, data))
        else:
            missing.append(path.name + ' has changed or moved since it was submitted; no copy was made.')
    if not sources and not missing and rows:
        missing.append('No résumé file was recorded for this application.')
    notes = [('Posting.txt', f"{row['company']}\n{row['title']}\n{posting}\n")]
    if answers := _answers(engine, owner, job_id):
        notes.append(('Answers.txt', answers))
    if rows:
        with engine.db.connect() as conn:
            proofs = [json.loads(r[0]) for r in conn.execute(
                'SELECT evidence_json FROM submission_receipts WHERE application_id=? ORDER BY id', (row['application_id'],))]
        receipt = [f"Employer: {row['company']}", f"Position: {row['title']}", f'Posting: {posting}',
                   f"Submitted: {row['submitted_at']}", f"Submitted at: {row['destination']}",
                   f"Recorded as: {row['confirmation_type']} ({row['confirmed_by']})"]
        receipt += ['Receipt: ' + (p if isinstance(p, str) else json.dumps(p, ensure_ascii=False)) for p in proofs]
        notes.append(('Receipt.txt', '\n'.join(receipt + missing) + '\n'))
    root = engine.workspace.application_folders
    with publication(root):
        company = safe(root / component(row['company'], 40), root)
        company.mkdir(exist_ok=True)
        role = safe(company / component(row['title'], 40), root)
        role.mkdir(exist_ok=True)
        folder = safe(role / kind, root)
        marker = folder / MANIFEST
        if marker.is_file() and json.loads(marker.read_text(encoding='utf-8'))['job_id'] != job_id:
            folder = safe(role / (kind + '-' + job_id[:8]), root)
            marker = folder / MANIFEST
        folder.mkdir(exist_ok=True)
        files = []
        for name, data in [*sources, *((name, text.encode('utf-8')) for name, text in notes)]:
            target = safe(folder / name, root)
            if target.exists() and target.read_bytes() != data:
                # An earlier record stays as it is; the newer one sits beside it.
                target = safe(folder / f'{target.stem}-{sha256(data).hexdigest()[:8]}{target.suffix}', root)
            atomic(target, data, root)
            files.append(target.name)
        atomic(marker, json.dumps({'job_id': job_id, 'files': files, 'posting': posting, 'missing': missing}).encode(), root)
        index = _index(engine)
        index[job_id] = str(folder.relative_to(root))
        temporary = engine.workspace.path(INDEX)
        temporary.write_text(json.dumps(index, indent=1), encoding='utf-8')
    return {'job_id': job_id, 'folder': str(folder), 'files': files, 'missing': missing}


def backfill(engine, owner):
    """Every confirmed application that has a recorded résumé file."""
    result = []
    for row in _rows(engine, owner):
        if not _evidence(engine, owner, row['job_id'], 'documents').get('files'):
            continue
        try:
            result.append(save(engine, owner, row['job_id']))
        except (ValueError, OSError) as error:
            result.append({'job_id': row['job_id'], 'error': str(error)})
    return result


def files_for(engine, owner, job_id):
    """The saved file names of one job, whether or not it is submitted yet."""
    folder = _index(engine).get(job_id)
    marker = engine.workspace.application_folders / folder / MANIFEST if folder else None
    return json.loads(marker.read_text(encoding='utf-8'))['files'] if marker and marker.is_file() else []


def listing(engine, owner):
    index, root, result = _index(engine), engine.workspace.application_folders, []
    for row in _rows(engine, owner):
        folder = index.get(row['job_id'])
        marker = root / folder / MANIFEST if folder else None
        if marker and marker.is_file():
            saved = json.loads(marker.read_text(encoding='utf-8'))
            result.append({'job_id': row['job_id'], 'company': row['company'], 'title': row['title'],
                           'submitted_at': row['submitted_at'], 'posting': saved['posting'],
                           'files': saved['files'], 'missing': saved['missing']})
    return {'applications': result[:60], 'total': len(result)}


def document(engine, owner, job_id, name):
    """One saved file, only if it is listed for a submission this applicant owns."""
    folder = _index(engine).get(job_id)
    if not folder or not _job(engine, owner, job_id):
        raise ValueError('No saved documents for that job.')
    root = engine.workspace.application_folders
    saved = json.loads((root / folder / MANIFEST).read_text(encoding='utf-8'))
    if name not in saved['files']:
        raise ValueError('That file is not part of this submission.')
    path = safe(root / folder / name, root)
    return path.name, path.read_bytes()
