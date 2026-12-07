"""Reevaluate saved postings and publish an append-only assessment revision."""
from collections import Counter
from datetime import datetime, timezone
import json
from uuid import uuid4

from .database import digest
from .evidence import load_facts
from .models import ApplicantAnswer, DiscoveredJob, Profile
from .posting_review import PostingReviews, reviewed_manual_job
from .qualification import automatically_eligible, evaluate, evidence_skills
from .qualification_policy import FIT_LABELS, VERSION


def refresh_saved_qualifications(workspace, db, owner):
    def require_idle(conn):
        if conn.execute("SELECT 1 FROM discovery_batches WHERE applicant_id=? AND status IN ('RUNNING','PAUSED','STOPPING')", (owner,)).fetchone():
            raise ValueError('Finish or stop the active search before refreshing saved qualifications.')

    with db.connect() as conn:
        require_idle(conn)
        context = db.saved_qualification_context(conn, owner)
        rows = conn.execute('''SELECT DISTINCT b.observation_id,b.job_id,o.payload_json FROM batch_jobs b
            JOIN discovery_batches d ON d.id=b.batch_id JOIN job_observations o ON o.id=b.observation_id
            WHERE d.applicant_id=? AND b.qualification_json IS NOT NULL''', (owner,)).fetchall()
    if not rows:
        raise ValueError('There are no saved assessments to refresh.')
    evidence_id, profile_json, answer_json = context
    _, facts = load_facts(workspace, db, owner, evidence_id)
    profile = Profile.model_validate_json(profile_json)
    prefs = profile.search_preferences
    answers = [ApplicantAnswer.model_validate_json(text) for text in answer_json]
    now = datetime.now(timezone.utc)
    reviews = PostingReviews(db, workspace, owner, now=now)
    support = evidence_skills(facts)
    revision = str(uuid4())
    output, fits = [], Counter()
    for row in rows:
        job = DiscoveredJob.model_validate_json(row['payload_json'])
        effective = reviewed_manual_job(job, reviews.review(row, job), now=now)
        q = evaluate(effective, profile, facts, prefs, clock=lambda: now, eligibility_answers=answers, skill_support=support)
        if automatically_eligible(q):
            fits[FIT_LABELS[q.outcome]] += 1
        output.append((revision, row['observation_id'], q.model_dump_json()))

    with db.connect(transaction=True) as conn:
        require_idle(conn)
        if db.saved_qualification_context(conn, owner) != context:
            raise ValueError('Applicant evidence or settings changed during reassessment. Refresh again.')
        db.initialize_saved_qualifications(conn)
        conn.execute('INSERT INTO saved_qualification_revisions VALUES (?,?,?,?,?,?,?)',
                     (revision, owner, evidence_id, VERSION, digest(profile_json), digest(json.dumps(answer_json)), now.isoformat()))
        conn.executemany('INSERT INTO saved_qualifications VALUES (?,?,?)', output)
    return {'revision': revision, 'evidence': evidence_id, 'observations': len(output), 'fits': dict(fits),
            'assessed_at': now.isoformat()}
