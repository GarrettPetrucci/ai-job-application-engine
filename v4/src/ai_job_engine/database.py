"""SQLite persistence and transactional transitions. Excel never owns state."""
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from threading import Lock
from uuid import NAMESPACE_URL, uuid4, uuid5

from .models import ApplicantAnswer, DiscoveredJob, Education, JobInput, Profile, Qualification, Status, SubmissionStatus, TRANSITIONS, WritingVoice


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value: str | bytes):
    return hashlib.sha256(value.encode("utf-8") if isinstance(value, str) else value).hexdigest()


def normalized(value):
    return " ".join(value.casefold().split())


SCHEMA = """
CREATE TABLE IF NOT EXISTS applicants (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, profile_json TEXT NOT NULL,
 active_revision TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evidence_revisions (
 id TEXT PRIMARY KEY, applicant_id TEXT NOT NULL REFERENCES applicants(id),
 sha256 TEXT NOT NULL, relative_path TEXT NOT NULL, approved_by TEXT NOT NULL,
 approved_at TEXT NOT NULL, source_description TEXT NOT NULL, facts_json TEXT NOT NULL,
 UNIQUE(applicant_id, sha256)
);
CREATE TABLE IF NOT EXISTS jobs (
 id TEXT PRIMARY KEY, identity TEXT NOT NULL UNIQUE, company TEXT NOT NULL,
 title TEXT NOT NULL, description TEXT NOT NULL, url TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS applications (
 id TEXT PRIMARY KEY, applicant_id TEXT NOT NULL REFERENCES applicants(id),
 job_id TEXT NOT NULL REFERENCES jobs(id),
 status TEXT NOT NULL CHECK(status IN ('DRAFT','PREPARING','NEEDS_REVIEW','READY','FAILED')),
 latest_run_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 UNIQUE(applicant_id, job_id)
);
CREATE TABLE IF NOT EXISTS runs (
 id TEXT PRIMARY KEY, application_id TEXT NOT NULL REFERENCES applications(id),
 revision_id TEXT NOT NULL REFERENCES evidence_revisions(id), profile_json TEXT NOT NULL,
 configuration_json TEXT NOT NULL, status TEXT NOT NULL,
 analysis_json TEXT, selected_fact_ids_json TEXT, draft_json TEXT, validation_json TEXT,
 error TEXT, started_at TEXT NOT NULL, finished_at TEXT,
 reviewed_by TEXT, reviewed_at TEXT
);
CREATE TABLE IF NOT EXISTS documents (
 run_id TEXT NOT NULL REFERENCES runs(id), kind TEXT NOT NULL,
 relative_path TEXT NOT NULL, sha256 TEXT NOT NULL, PRIMARY KEY(run_id,kind)
);
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY, application_id TEXT NOT NULL REFERENCES applications(id),
 run_id TEXT, stage TEXT NOT NULL, message TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS export_state (
 applicant_id TEXT PRIMARY KEY REFERENCES applicants(id), exported_at TEXT NOT NULL,
 relative_path TEXT NOT NULL
);
"""

DISCOVERY_SCHEMA = """
CREATE TABLE job_observations (
 id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id), snapshot_hash TEXT NOT NULL,
 payload_json TEXT NOT NULL, observed_at TEXT NOT NULL, UNIQUE(job_id,snapshot_hash)
);
CREATE TABLE job_sources (
 source TEXT NOT NULL, source_id TEXT NOT NULL, board TEXT NOT NULL,
 job_id TEXT NOT NULL REFERENCES jobs(id), first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
 PRIMARY KEY(source,source_id)
);
CREATE TABLE discovery_batches (
 id TEXT PRIMARY KEY, applicant_id TEXT NOT NULL REFERENCES applicants(id),
 revision_id TEXT NOT NULL REFERENCES evidence_revisions(id), profile_json TEXT NOT NULL,
 preferences_json TEXT NOT NULL, mode TEXT NOT NULL CHECK(mode IN ('live','test')),
 status TEXT NOT NULL CHECK(status IN ('RUNNING','PAUSED','STOPPING','STOPPED','COMPLETED','FAILED')),
 owner TEXT, lease_until REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, error TEXT
);
CREATE UNIQUE INDEX one_active_search_per_applicant ON discovery_batches(applicant_id)
 WHERE status IN ('RUNNING','PAUSED','STOPPING');
CREATE TABLE discovery_fetches (
 batch_id TEXT NOT NULL REFERENCES discovery_batches(id), board TEXT NOT NULL,
 result_json TEXT, error TEXT, fetched_at TEXT NOT NULL, PRIMARY KEY(batch_id,board)
);
CREATE TABLE batch_jobs (
 batch_id TEXT NOT NULL REFERENCES discovery_batches(id), job_id TEXT NOT NULL REFERENCES jobs(id),
 observation_id TEXT NOT NULL REFERENCES job_observations(id), qualification_json TEXT,
 selected INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(batch_id,job_id)
);
CREATE TABLE processing_queue (
 applicant_id TEXT NOT NULL REFERENCES applicants(id), job_id TEXT NOT NULL REFERENCES jobs(id),
 batch_id TEXT NOT NULL REFERENCES discovery_batches(id), observation_id TEXT NOT NULL REFERENCES job_observations(id),
 status TEXT NOT NULL CHECK(status IN ('GATED','QUEUED','PREPARING','PREPARED','FAILED')),
 reason TEXT NOT NULL, application_id TEXT REFERENCES applications(id),
 submission_status TEXT NOT NULL DEFAULT 'NOT_ATTEMPTED' CHECK(submission_status='NOT_ATTEMPTED'),
 updated_at TEXT NOT NULL, PRIMARY KEY(applicant_id,job_id)
);
"""

IDENTITY_SCHEMA = """CREATE TABLE IF NOT EXISTS job_identity_aliases(
 alias TEXT PRIMARY KEY, job_id TEXT REFERENCES jobs(id), ambiguous INTEGER NOT NULL DEFAULT 0
)"""

SUBMISSION_SCHEMA = """
CREATE TABLE confirmed_submissions (
 application_id TEXT PRIMARY KEY REFERENCES applications(id),
 document_run_id TEXT REFERENCES runs(id), submitted_at TEXT NOT NULL,
 confirmation_type TEXT NOT NULL CHECK(confirmation_type IN ('User-confirmed manual application','Employer-confirmed supervised application')),
 confirmation_reference TEXT NOT NULL, confirmed_by TEXT NOT NULL, destination TEXT NOT NULL,
 status TEXT NOT NULL, latest_response TEXT NOT NULL DEFAULT '',
 next_action TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
);
CREATE TABLE submission_history (
 id INTEGER PRIMARY KEY, application_id TEXT NOT NULL REFERENCES confirmed_submissions(application_id),
 status TEXT NOT NULL, response TEXT NOT NULL, evidence TEXT NOT NULL,
 confirmed_by TEXT NOT NULL, next_action TEXT NOT NULL, created_at TEXT NOT NULL
);
"""

EMPLOYER_SCHEMA = """
CREATE TABLE IF NOT EXISTS employer_sessions (
 id TEXT PRIMARY KEY, applicant_id TEXT NOT NULL REFERENCES applicants(id),
 application_id TEXT NOT NULL REFERENCES applications(id), document_run_id TEXT NOT NULL REFERENCES runs(id),
 destination_url TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN
 ('OPENING','INSPECTING','FILLING','NEEDS_ATTENTION','READY_FOR_REVIEW','BLOCKED','INTERRUPTED','CLOSED')),
 step TEXT NOT NULL, details_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_employer_browser_session ON employer_sessions((1)) WHERE state<>'CLOSED';
CREATE TABLE IF NOT EXISTS employer_session_events (
 id INTEGER PRIMARY KEY, session_id TEXT NOT NULL REFERENCES employer_sessions(id),
 state TEXT NOT NULL, step TEXT NOT NULL, created_at TEXT NOT NULL
);
"""

ACTIVE_EMPLOYER = "state<>'CLOSED' AND COALESCE(json_extract(details_json,'$.retained_form'),0)=0"


ANSWER_SCHEMA = """
CREATE TABLE IF NOT EXISTS applicant_answers (
 id TEXT PRIMARY KEY, applicant_id TEXT NOT NULL REFERENCES applicants(id), meaning TEXT NOT NULL,
 scope_application_id TEXT NOT NULL DEFAULT '', revision INTEGER NOT NULL, answer_json TEXT NOT NULL,
 updated_at TEXT NOT NULL, UNIQUE(applicant_id,meaning,scope_application_id)
);
CREATE TABLE IF NOT EXISTS answer_versions (
 answer_id TEXT NOT NULL REFERENCES applicant_answers(id), revision INTEGER NOT NULL,
 applicant_id TEXT NOT NULL REFERENCES applicants(id), answer_json TEXT NOT NULL, saved_at TEXT NOT NULL,
 PRIMARY KEY(answer_id,revision)
);
CREATE TABLE IF NOT EXISTS answer_uses (
 id INTEGER PRIMARY KEY, applicant_id TEXT NOT NULL REFERENCES applicants(id),
 session_id TEXT NOT NULL REFERENCES employer_sessions(id), field_key TEXT NOT NULL, question TEXT NOT NULL,
 answer_id TEXT NOT NULL, answer_revision INTEGER NOT NULL, used_at TEXT NOT NULL,
 FOREIGN KEY(answer_id,answer_revision) REFERENCES answer_versions(answer_id,revision),
 UNIQUE(session_id,field_key,answer_id,answer_revision)
);
"""


SUPERVISED_SCHEMA = """
CREATE TABLE IF NOT EXISTS supervised_submission_attempts (
 id TEXT PRIMARY KEY, application_id TEXT NOT NULL UNIQUE REFERENCES applications(id),
 applicant_id TEXT NOT NULL REFERENCES applicants(id), session_id TEXT NOT NULL REFERENCES employer_sessions(id),
 document_run_id TEXT NOT NULL REFERENCES runs(id), destination TEXT NOT NULL,
 fingerprint TEXT NOT NULL, authorized_by TEXT NOT NULL, authorized_at TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('ATTEMPTING','UNKNOWN','CONFIRMED')),
 receipt_json TEXT NOT NULL DEFAULT '{}', export_pending INTEGER NOT NULL DEFAULT 0,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 UNIQUE(applicant_id,destination)
);
"""

# Append-only evidence for confirmations. Only additive: older tables keep their shape.
RECEIPT_SCHEMA = """
CREATE TABLE IF NOT EXISTS submission_receipts (
 id INTEGER PRIMARY KEY, receipt_key TEXT NOT NULL UNIQUE,
 application_id TEXT NOT NULL REFERENCES confirmed_submissions(application_id),
 kind TEXT NOT NULL CHECK(kind IN ('verified_email','confirmation_page','email_seen')),
 relation TEXT NOT NULL CHECK(relation IN ('first_submission','same_attempt','later_submission')),
 attempt_id TEXT REFERENCES supervised_submission_attempts(id),
 submitted_at TEXT NOT NULL, observed_at TEXT NOT NULL,
 evidence_json TEXT NOT NULL, confirmed_by TEXT NOT NULL, created_at TEXT NOT NULL,
 CHECK((relation='first_submission') = (attempt_id IS NULL))
)
"""

RECEIPT_LABELS = {'confirmation_page': 'Confirmation page seen', 'email_seen': 'Email seen'}


# Kept separate from the original attempt: a challenge never resets UNKNOWN or
# creates another application attempt. There is at most one authorized continuation.
VERIFICATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS submission_verifications (
 attempt_id TEXT PRIMARY KEY REFERENCES supervised_submission_attempts(id),
 state TEXT NOT NULL CHECK(state IN ('REQUIRED','ATTEMPTING','UNKNOWN','EXPIRED','REJECTED','CONFIRMED')),
 evidence_json TEXT NOT NULL, authorized_by TEXT NOT NULL DEFAULT '',
 authorized_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
);
"""


class Database:
    def __init__(self, path: Path, environment: str, *, read_only=False):
        self.path = Path(path)
        self.environment = environment
        self.read_only = read_only
        self._fetch_counts = OrderedDict()
        self._fetch_counts_lock = Lock()

    @contextmanager
    def connect(self, *, transaction=False):
        if transaction and self.read_only:
            raise ValueError('This database was opened read-only.')
        target = self.path.resolve().as_uri() + '?mode=ro' if self.read_only else self.path
        conn = sqlite3.connect(target, uri=self.read_only, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        try:
            if transaction:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if transaction:
                conn.commit()
        except BaseException:
            if transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self):
        with self.connect() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9):
                raise ValueError("Database schema is newer than this engine; do not downgrade it.")
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='environment'").fetchone():
                values = [r[0] for r in conn.execute("SELECT name FROM environment")]
                if values and values != [self.environment]:
                    raise ValueError("Database belongs to a different environment.")
            if version in (1, 2, 3, 4, 5, 6, 7, 8):
                # Preserve a consistent rollback copy before the first migration.
                backup = self.path.with_name(self.path.name + f".schema{version}-" + uuid4().hex[:8] + ".backup")
                destination = sqlite3.connect(backup)
                try:
                    conn.backup(destination)
                finally:
                    destination.close()
            conn.execute("PRAGMA journal_mode=WAL")
            if version < 2:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for statement in (SCHEMA + DISCOVERY_SCHEMA).split(";"):
                        if statement.strip():
                            conn.execute(statement)
                    conn.execute("CREATE TABLE IF NOT EXISTS environment (name TEXT PRIMARY KEY)")
                    conn.execute("INSERT OR IGNORE INTO environment VALUES (?)", (self.environment,))
                    conn.execute("PRAGMA user_version=2")
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise

            if version < 3:
                from .discovery import canonical_url, identity_aliases
                conn.execute('BEGIN IMMEDIATE')
                try:
                    conn.execute(IDENTITY_SCHEMA)
                    for row in conn.execute('SELECT id,url FROM jobs WHERE url<>\'\'').fetchall():
                        try:self._save_alias(conn,'url:'+canonical_url(row['url'],allow_http=True),row['id'])
                        except ValueError:pass
                    for row in conn.execute('SELECT job_id,payload_json FROM job_observations').fetchall():
                        for alias in identity_aliases(DiscoveredJob.model_validate_json(row['payload_json'])):
                            self._save_alias(conn,alias,row['job_id'])
                    conn.execute('PRAGMA user_version=3')
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
            if version < 4:
                conn.execute('BEGIN IMMEDIATE')
                try:
                    for statement in SUBMISSION_SCHEMA.split(';'):
                        if statement.strip():
                            conn.execute(statement)
                    conn.execute('PRAGMA user_version=4')
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
            if version < 5:
                conn.execute('BEGIN IMMEDIATE')
                try:
                    for statement in EMPLOYER_SCHEMA.split(';'):
                        if statement.strip():conn.execute(statement)
                    conn.execute('PRAGMA user_version=5')
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
            if version < 6:
                conn.execute('BEGIN IMMEDIATE')
                try:
                    for statement in ANSWER_SCHEMA.split(';'):
                        if statement.strip():conn.execute(statement)
                    conn.execute('PRAGMA user_version=6')
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
            if version < 7:
                # Expand the existing confirmation-type constraint without
                # changing historical rows or their submission-history keys.
                conn.execute('PRAGMA foreign_keys=OFF')
                conn.execute('BEGIN IMMEDIATE')
                try:
                    definition=SUBMISSION_SCHEMA.split('CREATE TABLE submission_history')[0].strip()
                    conn.execute(definition.replace('CREATE TABLE confirmed_submissions','CREATE TABLE confirmed_submissions_v7').rstrip(';'))
                    conn.execute('INSERT INTO confirmed_submissions_v7 SELECT * FROM confirmed_submissions')
                    conn.execute('DROP TABLE confirmed_submissions')
                    conn.execute('ALTER TABLE confirmed_submissions_v7 RENAME TO confirmed_submissions')
                    for statement in SUPERVISED_SCHEMA.split(';'):
                        if statement.strip():conn.execute(statement)
                    if conn.execute('PRAGMA foreign_key_check').fetchall():raise ValueError('Submission migration would break existing history.')
                    conn.execute('PRAGMA user_version=7')
                    conn.commit()
                except BaseException:
                    conn.rollback();raise
                finally:conn.execute('PRAGMA foreign_keys=ON')

            if version < 8:
                conn.execute('BEGIN IMMEDIATE')
                try:
                    conn.execute(VERIFICATION_SCHEMA)
                    conn.execute('PRAGMA user_version=8')
                    conn.commit()
                except BaseException:
                    conn.rollback();raise
            if version < 9:
                # Keep automatically verified receipts distinct from applicant attestations.
                conn.execute('PRAGMA foreign_keys=OFF')
                conn.execute('BEGIN IMMEDIATE')
                try:
                    definition = SUBMISSION_SCHEMA.split('CREATE TABLE submission_history')[0].strip().rstrip(';')
                    definition = definition.replace('CREATE TABLE confirmed_submissions', 'CREATE TABLE confirmed_submissions_v9')
                    definition = definition.replace("'Employer-confirmed supervised application'",
                        "'Employer-confirmed supervised application','Employer-confirmed manual application'")
                    conn.execute(definition)
                    conn.execute('INSERT INTO confirmed_submissions_v9 SELECT * FROM confirmed_submissions')
                    conn.execute('DROP TABLE confirmed_submissions')
                    conn.execute('ALTER TABLE confirmed_submissions_v9 RENAME TO confirmed_submissions')
                    if conn.execute('PRAGMA foreign_key_check').fetchall():
                        raise ValueError('Email confirmation migration would break existing history.')
                    conn.execute('PRAGMA user_version=9')
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
                finally:
                    conn.execute('PRAGMA foreign_keys=ON')
            # Additive queue visibility/diagnostics only. No application or
            # submission state is migrated, reset or made retryable.
            conn.execute('''CREATE TABLE IF NOT EXISTS application_queue_notes (
                applicant_id TEXT NOT NULL REFERENCES applicants(id), item_key TEXT NOT NULL,
                job_id TEXT NOT NULL DEFAULT '', archived INTEGER NOT NULL DEFAULT 0 CHECK(archived IN (0,1)),
                details_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL,
                PRIMARY KEY(applicant_id,item_key))''')
            self.initialize_saved_qualifications(conn)
            conn.execute(f'CREATE UNIQUE INDEX IF NOT EXISTS one_employer_preparation ON employer_sessions((1)) WHERE {ACTIVE_EMPLOYER}')
            conn.execute('DROP INDEX IF EXISTS one_employer_browser_session')
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='submission_receipts'").fetchone():
                if version == 9:
                    self._verified_backup(conn, 'receipts')
                conn.execute(RECEIPT_SCHEMA)
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='pipeline_events'").fetchone():
                from .pipeline import create_tables
                if version == 9:
                    self._verified_backup(conn, 'pipeline')
                conn.execute('BEGIN IMMEDIATE')
                try:
                    create_tables(conn)
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise

    def _verified_backup(self, conn, label):
        backup = self.path.with_name(self.path.name + f'.{label}-' + uuid4().hex[:8] + '.backup')
        destination = sqlite3.connect(backup)
        try:
            conn.backup(destination)
            if destination.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('The database backup could not be verified. Nothing was changed.')
        finally:
            destination.close()

    @staticmethod
    def initialize_saved_qualifications(conn):
        conn.execute('''CREATE TABLE IF NOT EXISTS saved_qualification_revisions (
            id TEXT PRIMARY KEY, applicant_id TEXT NOT NULL REFERENCES applicants(id),
            evidence_id TEXT NOT NULL REFERENCES evidence_revisions(id), policy TEXT NOT NULL,
            profile_hash TEXT NOT NULL, answers_hash TEXT NOT NULL, created_at TEXT NOT NULL)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS saved_qualifications (
            revision_id TEXT NOT NULL REFERENCES saved_qualification_revisions(id),
            observation_id TEXT NOT NULL REFERENCES job_observations(id), qualification_json TEXT NOT NULL,
            PRIMARY KEY(revision_id, observation_id))''')
        conn.execute('CREATE INDEX IF NOT EXISTS saved_qualification_owner ON saved_qualification_revisions(applicant_id, policy, created_at DESC)')
        conn.execute('CREATE INDEX IF NOT EXISTS discovery_batch_owner_date ON discovery_batches(applicant_id, created_at DESC)')
        conn.execute('CREATE INDEX IF NOT EXISTS batch_jobs_job ON batch_jobs(job_id, batch_id)')
        conn.execute('CREATE INDEX IF NOT EXISTS batch_jobs_observation ON batch_jobs(observation_id, batch_id)')
        conn.execute('CREATE INDEX IF NOT EXISTS job_observations_latest ON job_observations(job_id, observed_at DESC)')
        conn.execute('CREATE INDEX IF NOT EXISTS employer_sessions_application ON employer_sessions(application_id, applicant_id)')

    @staticmethod
    def saved_qualification_context(conn, owner):
        applicant = conn.execute('SELECT active_revision,profile_json FROM applicants WHERE id=?', (owner,)).fetchone()
        if applicant is None:
            raise ValueError('Unknown applicant.')
        answers = tuple(row[0] for row in conn.execute('''SELECT answer_json FROM applicant_answers WHERE applicant_id=?
            AND scope_application_id='' AND meaning IN ('citizenship_us','work_authorization_us','visa_sponsorship_us')
            ORDER BY id''', (owner,)))
        return applicant['active_revision'], applicant['profile_json'], answers

    def _saved_qualification_run(self, conn, owner):
        from .qualification_policy import VERSION
        if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='saved_qualification_revisions'").fetchone():
            return None
        evidence, profile, answers = self.saved_qualification_context(conn, owner)
        return conn.execute('''SELECT id,evidence_id,created_at FROM saved_qualification_revisions WHERE applicant_id=?
            AND policy=? AND evidence_id=? AND profile_hash=? AND answers_hash=? ORDER BY created_at DESC LIMIT 1''',
            (owner, VERSION, evidence, digest(profile), digest(json.dumps(answers)))).fetchone()

    def queue_notes(self, owner):
        self.profile(owner)
        with self.connect() as c:
            return [dict(r) for r in c.execute('SELECT * FROM application_queue_notes WHERE applicant_id=?',(owner,))]

    def save_queue_note(self, owner, key, *, job_id='', archived=None, details=None):
        self.profile(owner)
        with self.connect(transaction=True) as c:
            if job_id and not c.execute('''SELECT 1 FROM applications WHERE applicant_id=? AND job_id=?
                UNION SELECT 1 FROM batch_jobs b JOIN discovery_batches d ON d.id=b.batch_id
                WHERE d.applicant_id=? AND b.job_id=?''',(owner,job_id,owner,job_id)).fetchone():
                raise ValueError('Job does not belong to this applicant queue.')
            old=c.execute('SELECT * FROM application_queue_notes WHERE applicant_id=? AND item_key=?',(owner,key)).fetchone()
            body=json.loads(old['details_json']) if old else {}
            body.update(details or {})
            c.execute('INSERT OR REPLACE INTO application_queue_notes VALUES (?,?,?,?,?,?)',
                (owner,key,job_id or (old['job_id'] if old else ''),int(archived if archived is not None else old['archived'] if old else False),json.dumps(body),now()))

    def submission_attempt(self,app_id,applicant_id):
        self.application(app_id,applicant_id)
        with self.connect() as conn:
            row=conn.execute('SELECT * FROM supervised_submission_attempts WHERE application_id=? AND applicant_id=?',(app_id,applicant_id)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _report_for(conn, owner, job_id):
        row = conn.execute('SELECT details_json FROM application_queue_notes WHERE applicant_id=? AND item_key=?',
                           (owner,'job:'+job_id)).fetchone()
        return json.loads(row[0]).get('submission_report') if row else None

    @staticmethod
    def _prepared_email_review_for(conn, owner, app_id):
        return conn.execute('''SELECT 1 FROM application_queue_notes n JOIN applications a
            ON a.applicant_id=n.applicant_id AND n.item_key='job:'||a.job_id
            WHERE a.id=? AND a.applicant_id=?
            AND json_extract(n.details_json,'$.confirmation_review.prepared_scope.document_run_id')=a.latest_run_id''',
            (app_id, owner)).fetchone()

    def has_email_confirmation_hold(self, app_id, owner):
        with self.connect() as conn:
            return bool(self._prepared_email_review_for(conn,owner,app_id) or conn.execute('''SELECT 1 FROM confirmed_submissions s
                JOIN applications a ON a.id=s.application_id WHERE a.id=? AND a.applicant_id=?
                AND s.confirmation_reference LIKE 'email-sha256-%' ''',(app_id,owner)).fetchone())

    @staticmethod
    def _submission_conflict(conn, app_id):
        return conn.execute('''SELECT 1 FROM supervised_submission_attempts WHERE application_id=?
            UNION SELECT 1 FROM employer_sessions WHERE application_id=? AND
            (state<>'CLOSED' OR json_extract(details_json,'$.startup_recovery.submission_uncertain')=1)''',
            (app_id,app_id)).fetchone()

    def unsubmitted_recovery_candidate(self, conn, app_id, owner, *, session_id=None):
        """Only the closed handoff hold, with no recorded application request, can be cleared."""
        row = conn.execute('''SELECT e.* FROM applications a JOIN employer_sessions e ON e.application_id=a.id
            WHERE a.id=? AND a.applicant_id=? AND a.status='READY' AND e.state='CLOSED' AND e.document_run_id=a.latest_run_id
            AND e.id=(SELECT id FROM employer_sessions WHERE application_id=a.id ORDER BY created_at DESC,rowid DESC LIMIT 1)
            AND json_extract(e.details_json,'$.startup_recovery.submission_uncertain')=1
            AND NOT EXISTS(SELECT 1 FROM employer_sessions x WHERE x.application_id=a.id AND x.id<>e.id AND
                (x.state<>'CLOSED' OR json_extract(x.details_json,'$.startup_recovery.submission_uncertain')=1))
            AND NOT EXISTS(SELECT 1 FROM supervised_submission_attempts WHERE application_id=a.id)
            AND NOT EXISTS(SELECT 1 FROM confirmed_submissions WHERE application_id=a.id)
            AND NOT EXISTS(SELECT 1 FROM submission_history WHERE application_id=a.id)
            AND NOT EXISTS(SELECT 1 FROM application_queue_notes n WHERE n.applicant_id=a.applicant_id AND n.job_id=a.job_id
                AND (n.archived=1 OR json_extract(n.details_json,'$.submission_report') IS NOT NULL
                     OR json_extract(n.details_json,'$.confirmation_review') IS NOT NULL))''', (app_id,owner)).fetchone()
        if not row or session_id is not None and row['id']!=session_id:
            return None
        details = json.loads(row['details_json'])
        handoff = details.get('human_handoff',{})
        counts = handoff.get('traffic_counts',{})
        observed = handoff.get('application_stages_observed') or counts.get('application') or counts.get('unclassified_write')
        if observed or not (details.get('manual_control_intent') or handoff.get('passive_observation')):
            return None
        return dict(row)

    def confirm_unsubmitted_recovery(self, app_id, owner, session_id, *, confirmed, receipt_check):
        if confirmed is not True:
            raise ValueError('Confirm that you did not submit this exact application.')
        with self.connect(transaction=True) as conn:
            row = self.unsubmitted_recovery_candidate(conn,app_id,owner,session_id=session_id)
            if not row:
                raise ValueError('This session changed or has submission evidence. Keep it protected for reconciliation.')
            stamp = now()
            details = json.loads(row['details_json'])
            details['startup_recovery'].update(submission_uncertain=False,requeue=True,
                applicant_non_submission={'applicant_id':owner,'document_run_id':row['document_run_id'],
                    'confirmed_at':stamp,'prior_submission_uncertain':True,'receipt_check':receipt_check})
            step = 'Applicant confirmed no submission. Form preparation queued.'
            conn.execute('UPDATE employer_sessions SET details_json=?,step=?,updated_at=? WHERE id=?',
                         (json.dumps(details),step,stamp,session_id))
            conn.execute('INSERT INTO employer_session_events(session_id,state,step,created_at) VALUES (?,?,?,?)',
                         (session_id,'CLOSED',step,stamp))

    def prepared_email_scope(self, conn, app_id, owner, *, recovery_session_id=None):
        """Scope an unreported receipt to an approved, finished document run."""
        if recovery_session_id and not self.unsubmitted_recovery_candidate(conn,app_id,owner,session_id=recovery_session_id):
            return None
        row = conn.execute('''SELECT a.job_id,a.latest_run_id,j.url,j.company,j.title,r.started_at,r.finished_at,r.configuration_json,n.archived,n.details_json,
            json_extract(p.profile_json,'$.email') AS recipient
            FROM applications a JOIN jobs j ON j.id=a.job_id JOIN runs r ON r.id=a.latest_run_id AND r.application_id=a.id
            JOIN applicants p ON p.id=a.applicant_id
            LEFT JOIN application_queue_notes n ON n.applicant_id=a.applicant_id AND n.item_key='job:'||a.job_id
            WHERE a.id=? AND a.applicant_id=? AND a.status='READY' AND r.status='COMPLETE' AND r.finished_at IS NOT NULL
            AND json_extract(r.validation_json,'$.outcome') IN ('PASS','REVIEW')
            AND NOT EXISTS(SELECT 1 FROM json_each(r.validation_json,'$.issues') WHERE json_extract(value,'$.severity')='HARD_FAIL')
            AND (SELECT COUNT(*) FROM documents d WHERE d.run_id=r.id AND d.kind IN ('resume','cover_letter'))=2
            AND NOT EXISTS(SELECT 1 FROM confirmed_submissions s WHERE s.application_id=a.id)
            AND NOT EXISTS(SELECT 1 FROM supervised_submission_attempts t WHERE t.application_id=a.id)
            AND NOT EXISTS(SELECT 1 FROM employer_sessions e WHERE e.application_id=a.id AND (
                (json_extract(e.details_json,'$.startup_recovery.submission_uncertain')=1 AND e.id<>COALESCE(?,'')) OR (e.state<>'CLOSED' AND
                    (e.state<>'READY_FOR_REVIEW' OR e.document_run_id<>r.id OR json_extract(e.details_json,'$.read_only')=1))))''',
            (app_id, owner,recovery_session_id)).fetchone()
        if not row or row['archived']:
            return None
        from .application_queue import rejected_opportunity
        from .manual_opportunity import public_link
        note = json.loads(row['details_json'] or '{}')
        if note.get('submission_report') or rejected_opportunity(note):
            return None
        snapshot = json.loads(row['configuration_json']).get('job_snapshot', {})
        destination = public_link(snapshot.get('url')) or public_link(row['url'])
        if not destination:
            return None
        return {'application_id': app_id, 'document_run_id': row['latest_run_id'], 'destination': destination,
                'reported_at': None, 'submitted_at': None, 'earliest_at': row['started_at'],
                'company': snapshot.get('company') or row['company'], 'title': snapshot.get('title') or row['title'],
                'recipient_sha256': digest(row['recipient'].casefold())}

    def _confirmation_scope(self, conn, app, owner, report):
        if report.get('attempt_id'):
            return self.attempted_email_scope(conn,app['id'],owner)
        if report['reported_at'] is None:
            current = self.prepared_email_scope(conn, app['id'], owner)
            if current and current != report:
                # Older saved reviews were scoped from package completion.
                # Preserve that narrower window for those existing reviews.
                finished, = conn.execute('SELECT finished_at FROM runs WHERE id=?', (current['document_run_id'],)).fetchone()
                legacy = {**current, 'earliest_at': finished}
                if legacy == report:
                    return legacy
            return current
        if not self._submission_conflict(conn, app['id']):
            from .application_queue import rejected_opportunity
            row = conn.execute('SELECT archived,details_json FROM application_queue_notes WHERE applicant_id=? AND item_key=?',
                               (owner,'job:'+app['job_id'])).fetchone()
            if row and not row['archived'] and not rejected_opportunity(details := json.loads(row['details_json'])):
                return details.get('submission_report')
        return None

    def attempted_email_scope(self, conn, app_id, owner):
        """Pin an email to the original observed submission attempt and document version."""
        row = conn.execute('''SELECT t.id AS attempt_id,t.document_run_id,t.destination,t.created_at,
            j.company,j.title,r.configuration_json,n.archived,n.details_json,
            json_extract(p.profile_json,'$.email') AS recipient
            FROM supervised_submission_attempts t JOIN applications a ON a.id=t.application_id
            JOIN jobs j ON j.id=a.job_id JOIN applicants p ON p.id=a.applicant_id
            JOIN runs r ON r.id=t.document_run_id AND r.application_id=a.id AND r.status='COMPLETE'
            JOIN employer_sessions e ON e.id=t.session_id AND e.application_id=a.id AND e.document_run_id=r.id
            LEFT JOIN application_queue_notes n ON n.applicant_id=a.applicant_id AND n.item_key='job:'||a.job_id
            WHERE a.id=? AND a.applicant_id=? AND t.applicant_id=a.applicant_id AND e.applicant_id=a.applicant_id
            AND t.state IN ('ATTEMPTING','UNKNOWN') AND a.latest_run_id=r.id AND a.status='READY'
            AND t.destination=e.destination_url
            AND NOT EXISTS(SELECT 1 FROM confirmed_submissions s WHERE s.application_id=a.id)''', (app_id,owner)).fetchone()
        if not row or row['archived']:
            return None
        from .application_queue import rejected_opportunity
        from .manual_opportunity import public_link
        if rejected_opportunity(json.loads(row['details_json'] or '{}')) or not public_link(row['destination']):
            return None
        snapshot = json.loads(row['configuration_json']).get('job_snapshot',{})
        return {'application_id':app_id,'attempt_id':row['attempt_id'],'document_run_id':row['document_run_id'],
                'destination':row['destination'],'reported_at':None,'submitted_at':None,'earliest_at':row['created_at'],
                'company':snapshot.get('company') or row['company'],'title':snapshot.get('title') or row['title'],
                'recipient_sha256':digest(row['recipient'].casefold())}

    def report_manual_submission(self, app_id, owner, *, submitted_at=None, destination=None):
        """Reserve the exact package without creating an attempt or a receipt."""
        with self.connect(transaction=True) as conn:
            app = conn.execute('''SELECT a.*, j.url FROM applications a JOIN jobs j ON j.id=a.job_id
                WHERE a.id=? AND a.applicant_id=?''',(app_id,owner)).fetchone()
            if not app or not (app['status']=='READY' or app['status']=='DRAFT' and not app['latest_run_id']):
                raise ValueError('Select an existing prepared application.')
            if conn.execute('SELECT 1 FROM confirmed_submissions WHERE application_id=?',(app_id,)).fetchone() or self._submission_conflict(conn,app_id):
                raise ValueError('This application has an active session or protected submission evidence. Use its existing review path.')
            report = self._report_for(conn,owner,app['job_id'])
            if report:
                return report
            latest = conn.execute("SELECT status FROM runs WHERE id=? AND application_id=?",(app['latest_run_id'],app_id)).fetchone()
            if app['latest_run_id'] and (not latest or latest['status']!='COMPLETE'):
                raise ValueError('The saved application package is unavailable.')
            stamp = now()
            earliest = app['created_at']
            if submitted_at:
                instant = datetime.fromisoformat(submitted_at)
                # A record without documents can be added after the submission it describes.
                floor = datetime.fromisoformat(app['created_at']) if app['latest_run_id'] else instant
                if not instant.tzinfo or not floor <= instant <= datetime.fromisoformat(stamp):
                    raise ValueError('Enter a submission time with its timezone after the application was prepared.')
                submitted_at = instant.isoformat()
            if not app['latest_run_id']:
                earliest = (datetime.fromisoformat(submitted_at or stamp) - timedelta(days=30)).isoformat()
            report = {'application_id':app_id,'document_run_id':app['latest_run_id'],'destination':destination or app['url'],
                      'reported_at':stamp,'submitted_at':submitted_at,'earliest_at':earliest}
            key = 'job:'+app['job_id']
            existing = conn.execute('SELECT details_json,archived FROM application_queue_notes WHERE applicant_id=? AND item_key=?',
                                    (owner,key)).fetchone()
            details = json.loads(existing['details_json']) if existing else {}
            if (existing and existing['archived']) or details.get('not_pursuing'):
                raise ValueError('Review the current disposition of this application first.')
            details['submission_report'] = report
            details.update(manual_only=True,disposition='Keep for review')
            conn.execute('INSERT OR REPLACE INTO application_queue_notes VALUES (?,?,?,?,?,?)',
                         (owner,key,app['job_id'],0,json.dumps(details),stamp))
            return report

    def update_confirmation_email_review(self, app_id, owner, report, *, review=None, dismiss=None):
        with self.connect(transaction=True) as conn:
            row = conn.execute('''SELECT a.id,a.job_id,a.latest_run_id,n.details_json,n.archived FROM applications a
                LEFT JOIN application_queue_notes n ON n.applicant_id=a.applicant_id AND n.item_key='job:'||a.job_id
                LEFT JOIN confirmed_submissions s ON s.application_id=a.id
                WHERE a.id=? AND a.applicant_id=? AND s.application_id IS NULL''',(app_id,owner)).fetchone()
            if not row or self._confirmation_scope(conn,row,owner,report)!=report or row['latest_run_id']!=report['document_run_id']:
                return False
            details = json.loads(row['details_json'] or '{}')
            dismissed = details.get('dismissed_confirmation_email_ids',[])
            if dismiss:
                if (details.get('confirmation_review') or {}).get('message_id_sha256')!=dismiss:
                    return False
                details.pop('confirmation_review')
                details['dismissed_confirmation_email_ids'] = [*dismissed,dismiss]
            else:
                fingerprint = review['message_id_sha256']
                if fingerprint in dismissed or conn.execute('SELECT 1 FROM confirmed_submissions WHERE confirmation_reference=?',
                                                             ('email-sha256-'+fingerprint,)).fetchone():
                    return False
                if report['reported_at'] is None:
                    review = {**review, 'prepared_scope': report}
                if details.get('confirmation_review') == review:
                    return False
                details['confirmation_review'] = review
            conn.execute('INSERT OR REPLACE INTO application_queue_notes VALUES (?,?,?,?,?,?)',
                         (owner,'job:'+row['job_id'],row['job_id'],row['archived'] or 0,json.dumps(details),now()))
            return True

    def confirm_reported_submission(self, app_id, owner, report, reference, evidence, *, manual=False, email_review=None):
        """Record a receipt for a reported or email-matched prepared application."""
        with self.connect(transaction=True) as conn:
            app = conn.execute('SELECT * FROM applications WHERE id=? AND applicant_id=?',(app_id,owner)).fetchone()
            if not app or report['application_id']!=app_id:
                raise ValueError('The application or package changed.')
            if conn.execute('SELECT 1 FROM confirmed_submissions WHERE application_id=? OR confirmation_reference=?',(app_id,reference)).fetchone():
                return False
            inferred = report['reported_at'] is None
            if self._confirmation_scope(conn,app,owner,report)!=report or report['document_run_id']!=app['latest_run_id']:
                return False
            if inferred and (manual or not reference.startswith('email-sha256-') or not evidence.get('received_at')
                             or evidence.get('aligned_dkim_dmarc') is not True or evidence.get('application_received_language') is not True):
                raise ValueError('A prepared application requires authenticated employer email evidence.')
            destination = report['destination']
            if inferred:
                from .manual_opportunity import public_link
                received = datetime.fromisoformat(evidence['received_at'])
                if (not received.tzinfo or not datetime.fromisoformat(report['earliest_at']) <= received <= datetime.now(timezone.utc)+timedelta(minutes=1)
                        or evidence.get('application_id')!=app_id or evidence.get('document_run_id')!=app['latest_run_id']
                        or reference != 'email-sha256-'+str(evidence.get('message_id_sha256'))):
                    raise ValueError('The employer email is outside the saved application scope.')
                destination = public_link(evidence.get('verified_destination')) or destination
            note = conn.execute('SELECT details_json,archived FROM application_queue_notes WHERE applicant_id=? AND item_key=?',
                                (owner,'job:'+app['job_id'])).fetchone()
            details = json.loads(note['details_json']) if note else {}
            if reference.startswith('email-sha256-'):
                fingerprint = reference.removeprefix('email-sha256-')
                if fingerprint in details.get('dismissed_confirmation_email_ids',[]):
                    return False
                if email_review:
                    current = details.get('confirmation_review') or {}
                    if current!=email_review or current.get('message_id_sha256')!=fingerprint or not current.get('can_confirm'):
                        raise ValueError('The saved email match changed or cannot be confirmed.')
            stamp = now()
            status = SubmissionStatus.SUBMITTED.value
            kind = 'Employer-confirmed manual application' if inferred else 'User-confirmed manual application'
            reviewer = ('Applicant-witnessed employer page' if manual else
                        'Applicant-reviewed employer confirmation email' if email_review else 'Verified employer confirmation email')
            submitted = report['submitted_at'] or evidence.get('received_at') or report['reported_at']
            evidence = {**evidence,'submission_time_source':('applicant-supplied' if report['submitted_at'] else
                         'employer email received time' if evidence.get('received_at') else 'applicant report time')}
            conn.execute('INSERT INTO confirmed_submissions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                         (app_id,report['document_run_id'],submitted,kind,reference,reviewer,destination,status,'','','',stamp))
            conn.execute('INSERT INTO submission_history(application_id,status,response,evidence,confirmed_by,next_action,created_at) VALUES (?,?,?,?,?,?,?)',
                         (app_id,status,reviewer,json.dumps(evidence,sort_keys=True),reviewer,'',stamp))
            if attempt_id := report.get('attempt_id'):
                receipt = {**evidence,'attempt_id':attempt_id,'receipt_id':reference}
                conn.execute("UPDATE supervised_submission_attempts SET state='CONFIRMED',receipt_json=?,export_pending=1,updated_at=? WHERE id=?",
                             (json.dumps(receipt,sort_keys=True),stamp,attempt_id))
                conn.execute("UPDATE submission_verifications SET state='CONFIRMED',updated_at=? WHERE attempt_id=?",(stamp,attempt_id))
            if reference.startswith('email-sha256-'):
                attempt = report.get('attempt_id')
                conn.execute('''INSERT INTO submission_receipts(receipt_key,application_id,kind,relation,attempt_id,
                    submitted_at,observed_at,evidence_json,confirmed_by,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)''',
                    (reference, app_id, 'verified_email', 'same_attempt' if attempt else 'first_submission', attempt,
                     submitted, evidence.get('received_at') or stamp, json.dumps(evidence,sort_keys=True), reviewer, stamp))
                conn.execute('''UPDATE application_queue_notes SET details_json=json_remove(details_json,'$.confirmation_review'),updated_at=?
                    WHERE applicant_id=? AND item_key<>? AND json_extract(details_json,'$.confirmation_review.message_id_sha256')=?''',
                    (stamp,owner,'job:'+app['job_id'],fingerprint))
            details.pop('confirmation_review',None)
            details['confirmation_export_pending'] = 1
            conn.execute('INSERT OR REPLACE INTO application_queue_notes VALUES (?,?,?,?,?,?)',
                         (owner,'job:'+app['job_id'],app['job_id'],note['archived'] if note else 0,json.dumps(details),stamp))
            return True

    def claim_submission_attempt(self,app_id,applicant_id,session_id,run_id,destination,fingerprint,reviewer):
        """Durable at-most-one attempt; an uncertain attempt is never reset."""
        if not reviewer.strip():raise ValueError('Explicit applicant authorization is required.')
        identifier=str(uuid4());stamp=now()
        with self.connect(transaction=True) as conn:
            app=conn.execute('SELECT * FROM applications WHERE id=? AND applicant_id=?',(app_id,applicant_id)).fetchone()
            session=conn.execute("SELECT * FROM employer_sessions WHERE id=? AND applicant_id=? AND state<>'CLOSED'",(session_id,applicant_id)).fetchone()
            if not app or app['status']!='READY' or app['latest_run_id']!=run_id or not session or session['application_id']!=app_id or session['document_run_id']!=run_id:
                raise ValueError('Application/session/document review changed; no submission allowed.')
            if self._report_for(conn,applicant_id,app['job_id']):
                raise ValueError('The applicant already reported submission. Reconciliation only.')
            if self._prepared_email_review_for(conn,applicant_id,app_id):
                raise ValueError('An email match is awaiting review. Reconciliation only.')
            if conn.execute('SELECT 1 FROM confirmed_submissions WHERE application_id=?',(app_id,)).fetchone():raise ValueError('Application already submitted.')
            try:
                conn.execute('INSERT INTO supervised_submission_attempts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (identifier,app_id,applicant_id,session_id,run_id,destination,fingerprint,reviewer,stamp,'ATTEMPTING','{}',0,stamp,stamp))
            except sqlite3.IntegrityError as error:
                raise ValueError('A submission attempt already exists. Reconcile its result; never repeat submission.') from error
        return self.submission_attempt(app_id,applicant_id)

    def mark_submission_unknown(self,app_id,applicant_id):
        with self.connect(transaction=True) as conn:
            conn.execute("UPDATE supervised_submission_attempts SET state='UNKNOWN',updated_at=? WHERE application_id=? AND applicant_id=? AND state='ATTEMPTING'",(now(),app_id,applicant_id))
        return self.submission_attempt(app_id,applicant_id)

    def submission_verification(self,app_id,applicant_id):
        attempt=self.submission_attempt(app_id,applicant_id)
        if not attempt:return None
        with self.connect() as conn:
            row=conn.execute('SELECT * FROM submission_verifications WHERE attempt_id=?',(attempt['id'],)).fetchone()
        return dict(row) if row else None

    def record_submission_verification(self,app_id,applicant_id,evidence):
        attempt=self.submission_attempt(app_id,applicant_id)
        # Only the adapter's correlated non-acceptance acknowledgment qualifies.
        # Neither a DOM prompt nor operator-entered/imported evidence is a permit.
        expected={'attempt_id','provider','source','http_status','provider_code','recipient_matches','post_url','body_sha256'}
        if (not attempt or attempt['state']=='CONFIRMED' or set(evidence)!=expected
            or evidence['attempt_id']!=attempt['id'] or evidence['provider']!='greenhouse'
            or evidence['source']!='guarded-original-post-response'
            or evidence['http_status'] not in (400,403,422) or evidence['provider_code']!='captcha-failed'
            or evidence['recipient_matches'] is not True):
            raise ValueError('A correlated employer verification-required rejection is required; keep UNKNOWN.')
        with self.connect(transaction=True) as conn:
            conn.execute("INSERT OR IGNORE INTO submission_verifications VALUES (?,'REQUIRED',?,'','',?)",
                         (attempt['id'],json.dumps(evidence,sort_keys=True),now()))
        return self.submission_verification(app_id,applicant_id)

    def claim_verification_continuation(self,app_id,applicant_id,attempt_id,reviewer):
        if not reviewer.strip():raise ValueError('Fresh explicit verification-submission authorization is required.')
        with self.connect(transaction=True) as conn:
            attempt=conn.execute('SELECT * FROM supervised_submission_attempts WHERE application_id=? AND applicant_id=?',(app_id,applicant_id)).fetchone()
            if (not attempt or attempt['id']!=attempt_id or attempt['state']!='UNKNOWN'
                    or conn.execute('SELECT 1 FROM confirmed_submissions WHERE application_id=?',(app_id,)).fetchone()):
                raise ValueError('Only the existing unconfirmed attempt can continue.')
            stamp=now()
            changed=conn.execute("UPDATE submission_verifications SET state='ATTEMPTING',authorized_by=?,authorized_at=?,updated_at=? WHERE attempt_id=? AND state='REQUIRED'",
                                 (reviewer,stamp,stamp,attempt_id)).rowcount
            if changed!=1:raise ValueError('Verification continuation unavailable or already consumed; never retry.')
        return self.submission_verification(app_id,applicant_id)

    def finish_verification_continuation(self,app_id,applicant_id,state):
        if state not in {'UNKNOWN','EXPIRED','REJECTED'}:raise ValueError('Invalid verification outcome.')
        attempt=self.submission_attempt(app_id,applicant_id)
        with self.connect(transaction=True) as conn:
            conn.execute("UPDATE submission_verifications SET state=?,updated_at=? WHERE attempt_id=? AND state='ATTEMPTING'",(state,now(),attempt['id']))

    def confirm_supervised_submission(self,app_id,applicant_id,receipt):
        """Atomic receipt and tracker insertion; called only after browser proof."""
        if not receipt.get('response_and_dom_verified'):
            raise ValueError('A correlated employer response and confirmation page are required.')
        self._confirm_existing_attempt(app_id,applicant_id,receipt,reviewed=False)

    def confirm_applicant_reviewed_submission(self,app_id,applicant_id,receipt):
        """Persist validated manual evidence without labeling it browser-verified."""
        if (receipt.get('applicant_witnessed_acceptance') is not True or not receipt.get('reviewed_by')
            or not receipt.get('evidence_path') or not receipt.get('acknowledgments')):
            raise ValueError('Applicant review and matching employer response evidence are required.')
        self._confirm_existing_attempt(app_id,applicant_id,receipt,reviewed=True)

    def _confirm_existing_attempt(self,app_id,applicant_id,receipt,*,reviewed):
        with self.connect(transaction=True) as conn:
            attempt=conn.execute('SELECT * FROM supervised_submission_attempts WHERE application_id=? AND applicant_id=?',(app_id,applicant_id)).fetchone()
            if not attempt or receipt.get('attempt_id')!=attempt['id'] or not receipt.get('receipt_id'):
                raise ValueError('A correlated employer response and confirmation page are required.')
            if any(receipt.get(key)!=value for key,value in {'application_id':app_id,'applicant_id':applicant_id,
                'session_id':attempt['session_id'],'document_run_id':attempt['document_run_id'],'destination':attempt['destination'],
                'form_fingerprint':attempt['fingerprint']}.items()):
                raise ValueError('Submission receipt identity does not match the reserved application and package.')
            if attempt['state']=='CONFIRMED':return
            if reviewed and attempt['state']!='UNKNOWN':
                raise ValueError('This review can only reconcile an existing uncertain attempt.')
            stamp=now();reference=receipt['receipt_id'];evidence=json.dumps(receipt,sort_keys=True)
            confirmation_type='User-confirmed manual application' if reviewed else 'Employer-confirmed supervised application'
            reviewer=receipt['reviewed_by'] if reviewed else attempt['authorized_by']
            response='Applicant witnessed employer acceptance after submitting' if reviewed else 'Employer confirmation verified'
            submitted_at=attempt['created_at'] if reviewed else stamp
            conn.execute('INSERT INTO confirmed_submissions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                (app_id,attempt['document_run_id'],submitted_at,confirmation_type,reference,
                 reviewer,attempt['destination'],SubmissionStatus.SUBMITTED.value,'','','',stamp))
            conn.execute('INSERT INTO submission_history(application_id,status,response,evidence,confirmed_by,next_action,created_at) VALUES (?,?,?,?,?,?,?)',
                (app_id,SubmissionStatus.SUBMITTED.value,response,evidence,reviewer,'',stamp))
            conn.execute("UPDATE supervised_submission_attempts SET state='CONFIRMED',receipt_json=?,export_pending=1,updated_at=? WHERE id=?",(evidence,stamp,attempt['id']))
            conn.execute("UPDATE submission_verifications SET state='CONFIRMED',updated_at=? WHERE attempt_id=?",(stamp,attempt['id']))

    def submission_exported(self,app_id,applicant_id):
        with self.connect(transaction=True) as conn:
            conn.execute("UPDATE supervised_submission_attempts SET export_pending=0 WHERE application_id=? AND applicant_id=? AND state='CONFIRMED' AND export_pending=1",(app_id,applicant_id))

    def answers(self, applicant_id):
        self.profile(applicant_id)
        with self.connect() as conn:
            rows=conn.execute('SELECT answer_json FROM applicant_answers WHERE applicant_id=? ORDER BY meaning,scope_application_id',(applicant_id,)).fetchall()
        return [ApplicantAnswer.model_validate_json(row[0]) for row in rows]

    def answer(self, answer_id, applicant_id):
        with self.connect() as conn:
            row=conn.execute('SELECT answer_json FROM applicant_answers WHERE id=? AND applicant_id=?',(answer_id,applicant_id)).fetchone()
        if not row:raise ValueError('Answer does not belong to this applicant.')
        return ApplicantAnswer.model_validate_json(row[0])

    def save_answer(self, applicant_id, answer, *, expected_revision=None):
        answer=ApplicantAnswer.model_validate(answer.model_dump() if isinstance(answer,ApplicantAnswer) else answer)
        self.profile(applicant_id)
        if answer.applicant_id!=applicant_id:raise ValueError('Answer belongs to another applicant.')
        if answer.scope_application_id:self.application(answer.scope_application_id,applicant_id)
        with self.connect(transaction=True) as conn:
            old=conn.execute('SELECT applicant_id,revision FROM applicant_answers WHERE id=?',(answer.id,)).fetchone()
            if old and old['applicant_id']!=applicant_id:raise ValueError('Answer belongs to another applicant.')
            if old and expected_revision!=old['revision']:raise ValueError('Answer changed. Refresh before saving a correction.')
            if not old and expected_revision not in (None,0):raise ValueError('Answer version no longer exists.')
            revision=old['revision']+1 if old else 1
            saved=answer.model_copy(update={'revision':revision});payload=saved.model_dump_json();stamp=now()
            try:
                conn.execute('''INSERT INTO applicant_answers VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                    meaning=excluded.meaning,scope_application_id=excluded.scope_application_id,
                    revision=excluded.revision,answer_json=excluded.answer_json,updated_at=excluded.updated_at''',
                    (saved.id,applicant_id,saved.meaning,saved.scope_application_id,revision,payload,stamp))
            except sqlite3.IntegrityError as error:
                raise ValueError('An answer already exists for that meaning and scope. Edit the existing answer.') from error
            conn.execute('INSERT INTO answer_versions VALUES (?,?,?,?,?)',(saved.id,revision,applicant_id,payload,stamp))
        return saved

    def answer_history(self, answer_id, applicant_id):
        self.answer(answer_id,applicant_id)
        with self.connect() as conn:
            return [dict(row) for row in conn.execute('SELECT revision,answer_json,saved_at FROM answer_versions WHERE answer_id=? AND applicant_id=? ORDER BY revision',(answer_id,applicant_id))]

    def record_answer_use(self, applicant_id, session_id, field_key, question, answer_id, revision):
        session=self.employer_session(session_id,applicant_id)
        if session['state']!='FILLING' or json.loads(session['details_json']).get('read_only'):
            raise ValueError('Answer reuse is recorded only during an actual authorized field fill.')
        with self.connect(transaction=True) as conn:
            row=conn.execute('SELECT answer_json FROM answer_versions WHERE answer_id=? AND revision=? AND applicant_id=?',(answer_id,revision,applicant_id)).fetchone()
            if not row:raise ValueError('Answer revision does not belong to this applicant.')
            approved=ApplicantAnswer.model_validate_json(row[0])
            if approved.status!='APPROVED' or (approved.scope_application_id and approved.scope_application_id!=session['application_id']):
                raise ValueError('This answer revision was not approved for this application.')
            conn.execute('INSERT OR IGNORE INTO answer_uses(applicant_id,session_id,field_key,question,answer_id,answer_revision,used_at) VALUES (?,?,?,?,?,?,?)',
                (applicant_id,session_id,field_key,question,answer_id,revision,now()))

    def answer_uses(self, applicant_id, answer_id=None):
        self.profile(applicant_id)
        if answer_id:self.answer(answer_id,applicant_id)
        with self.connect() as conn:
            return [dict(row) for row in conn.execute('''SELECT u.*,j.company,j.title FROM answer_uses u
                JOIN employer_sessions s ON s.id=u.session_id JOIN applications a ON a.id=s.application_id
                JOIN jobs j ON j.id=a.job_id WHERE u.applicant_id=? AND (? IS NULL OR u.answer_id=?) ORDER BY u.id DESC''',
                (applicant_id,answer_id,answer_id))]

    def employer_session(self, session_id, applicant_id):
        with self.connect() as conn:
            row=conn.execute('SELECT * FROM employer_sessions WHERE id=? AND applicant_id=?',(session_id,applicant_id)).fetchone()
        if not row:raise ValueError('Employer session does not belong to this applicant.')
        return dict(row)

    def active_employer_session(self, applicant_id=None):
        with self.connect() as conn:
            scope = ' AND applicant_id=?' if applicant_id is not None else ''
            row = conn.execute(f'SELECT * FROM employer_sessions WHERE {ACTIVE_EMPLOYER}'+scope,
                               (applicant_id,) if scope else ()).fetchone()
        return dict(row) if row else None

    def retained_employer_sessions(self, applicant_id):
        with self.connect() as conn:
            return [dict(row) for row in conn.execute('''SELECT * FROM employer_sessions
                WHERE applicant_id=? AND state<>'CLOSED' AND json_extract(details_json,'$.retained_form')=1
                ORDER BY created_at,id''', (applicant_id,))]

    def latest_employer_session(self, app_id, applicant_id):
        with self.connect() as conn:
            row = conn.execute(
                'SELECT * FROM employer_sessions WHERE application_id=? AND applicant_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1',
                (app_id, applicant_id),
            ).fetchone()
        return dict(row) if row else None

    def start_employer_session(self, applicant_id, app_id, run_id, destination, details):
        identifier=str(uuid4());stamp=now()
        with self.connect(transaction=True) as conn:
            if self._prepared_email_review_for(conn,applicant_id,app_id):
                raise ValueError('An email match is awaiting review. Reconciliation only.')
            active=conn.execute(f'SELECT * FROM employer_sessions WHERE {ACTIVE_EMPLOYER}').fetchone()
            if active:
                if (active['applicant_id'], active['application_id'], active['document_run_id'], active['destination_url']) == (applicant_id, app_id, run_id, destination):
                    return dict(active), False
                raise ValueError('One employer browser session is already active. Close it before starting another.')
            if conn.execute("SELECT 1 FROM employer_sessions WHERE application_id=? AND state<>'CLOSED'", (app_id,)).fetchone():
                raise ValueError('This application already has a retained form.')
            app=conn.execute('SELECT * FROM applications WHERE id=? AND applicant_id=?',(app_id,applicant_id)).fetchone()
            run=conn.execute("SELECT * FROM runs WHERE id=? AND application_id=? AND status='COMPLETE'",(run_id,app_id)).fetchone()
            if not app or not run or app['latest_run_id']!=run_id:raise ValueError('Prepared application version changed; review its current package.')
            if self._report_for(conn,applicant_id,app['job_id']):
                raise ValueError('The applicant already reported submission. Reconciliation only.')
            if conn.execute('SELECT 1 FROM confirmed_submissions WHERE application_id=?',(app_id,)).fetchone():raise ValueError('This application is already recorded as submitted.')
            conn.execute('INSERT INTO employer_sessions VALUES (?,?,?,?,?,?,?,?,?,?)',
                (identifier,applicant_id,app_id,run_id,destination,'OPENING','Opening employer page',json.dumps(details),stamp,stamp))
            conn.execute('INSERT INTO employer_session_events(session_id,state,step,created_at) VALUES (?,?,?,?)',(identifier,'OPENING','Opening employer page',stamp))
        return self.employer_session(identifier,applicant_id),True

    def update_employer_session(self, session_id, applicant_id, state, step, details):
        with self.connect(transaction=True) as conn:
            stamp = now()
            updated = conn.execute("UPDATE employer_sessions SET state=?,step=?,details_json=?,updated_at=? WHERE id=? AND applicant_id=? AND state<>'CLOSED'",
                (state,step,json.dumps(details),stamp,session_id,applicant_id))
            if updated.rowcount != 1:
                raise ValueError('Employer session is closed or unavailable for this applicant.')
            conn.execute('INSERT INTO employer_session_events(session_id,state,step,created_at) VALUES (?,?,?,?)',(session_id,state,step,stamp))
        return self.employer_session(session_id,applicant_id)

    def release_missing_employer_session(self, session, recovery):
        """Close precisely the row checked by startup and keep its evidence."""
        details=json.loads(session['details_json']);recovery=dict(recovery)
        with self.connect(transaction=True) as conn:
            attempt=conn.execute('SELECT 1 FROM supervised_submission_attempts WHERE application_id=?',(session['application_id'],)).fetchone()
            confirmed=conn.execute('SELECT 1 FROM confirmed_submissions WHERE application_id=?',(session['application_id'],)).fetchone()
            if attempt or confirmed:recovery.update(requeue=False,submission_uncertain=False)
            details['startup_recovery']=recovery
            step='Managed browser no longer running. Saved preparation and submission evidence retained.'
            stamp=now()
            updated=conn.execute('''UPDATE employer_sessions SET state='CLOSED',step=?,details_json=?,updated_at=?
                WHERE id=? AND applicant_id=? AND state=? AND updated_at=? AND details_json=? AND state<>'CLOSED' ''',
                (step,json.dumps(details),stamp,session['id'],session['applicant_id'],session['state'],session['updated_at'],session['details_json']))
            if updated.rowcount:
                conn.execute('INSERT INTO employer_session_events(session_id,state,step,created_at) VALUES (?,?,?,?)',
                    (session['id'],'CLOSED',step,stamp))
            return bool(updated.rowcount)

    @staticmethod
    def _save_alias(conn, alias, job_id):
        conn.execute("""INSERT INTO job_identity_aliases VALUES (?,?,0) ON CONFLICT(alias) DO UPDATE SET
            ambiguous=CASE WHEN job_identity_aliases.job_id=excluded.job_id THEN job_identity_aliases.ambiguous ELSE 1 END,
            job_id=CASE WHEN job_identity_aliases.job_id=excluded.job_id THEN excluded.job_id ELSE NULL END""",(alias,job_id))

    def profile(self, applicant_id):
        with self.connect() as conn:
            row = conn.execute("SELECT profile_json FROM applicants WHERE id=?", (applicant_id,)).fetchone()
        if row is None:
            raise ValueError("Applicant does not exist in this environment.")
        profile = Profile.model_validate_json(row[0])
        profile._private_profile_path = str(self.path.parent / 'profiles' / profile.id / 'private' / 'profile.dpapi')
        return profile

    def profiles(self):
        with self.connect() as conn:
            return [Profile.model_validate_json(r[0]) for r in conn.execute(
                "SELECT profile_json FROM applicants ORDER BY name")]

    def check_profile_identity(self, profile):
        with self.connect() as conn:
            existing = conn.execute("SELECT name FROM applicants WHERE id=?", (profile.id,)).fetchone()
        if existing and existing[0].casefold() != profile.name.casefold():
            raise ValueError("Applicant ID already belongs to another name. Create a new UUID for a different applicant.")

    def import_revision(self, profile, revision_id, sha, relative_path, approved_by, source, facts, *, evidence_only=False):
        with self.connect(transaction=True) as conn:
            existing = conn.execute("SELECT name FROM applicants WHERE id=?", (profile.id,)).fetchone()
            if existing and existing[0].casefold() != profile.name.casefold():
                raise ValueError("Applicant ID already belongs to another name. Create a new UUID for a different applicant.")
            if evidence_only:
                if not existing:
                    raise ValueError('An evidence-only import requires an existing applicant.')
            else:
                conn.execute("""INSERT INTO applicants VALUES (?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,profile_json=excluded.profile_json""",
                             (profile.id, profile.name, profile.model_dump_json(), None, now()))
            conn.execute("INSERT OR IGNORE INTO evidence_revisions VALUES (?,?,?,?,?,?,?,?)", (
                revision_id, profile.id, sha, relative_path, approved_by, now(), source,
                json.dumps([f.model_dump() for f in facts])))
            conn.execute("UPDATE applicants SET active_revision=? WHERE id=?", (revision_id, profile.id))

    def active_evidence(self, applicant_id):
        with self.connect() as conn:
            row = conn.execute("""SELECT r.* FROM evidence_revisions r JOIN applicants a
                ON a.active_revision=r.id AND a.id=r.applicant_id WHERE a.id=?""", (applicant_id,)).fetchone()
        if row is None:
            raise ValueError("Applicant has no approved career evidence.")
        return dict(row)

    def evidence_revision(self, applicant_id, revision_id):
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM evidence_revisions WHERE id=? AND applicant_id=?", (revision_id, applicant_id)).fetchone()
        if row is None:
            raise ValueError("Evidence revision does not belong to the selected applicant.")
        return dict(row)

    def set_preferences(self, applicant_id, preferences):
        preferences.check_ready()
        self._set_profile_field(applicant_id, "search_preferences", preferences.model_dump())

    def set_education(self, applicant_id, education):
        self._set_profile_field(applicant_id, "education", [Education.model_validate(e).model_dump() for e in education])

    def set_github(self, applicant_id, github):
        self._set_profile_field(applicant_id, "github", github)

    def set_writing_voice(self, applicant_id, voice):
        self._set_profile_field(applicant_id, "writing_voice", WritingVoice.model_validate(voice).model_dump())

    def _set_profile_field(self, applicant_id, field, value):
        if field not in {"search_preferences", "education", "github", "writing_voice"}:
            raise ValueError("Unsupported profile update.")
        with self.connect(transaction=True) as conn:
            row = conn.execute("SELECT profile_json FROM applicants WHERE id=?", (applicant_id,)).fetchone()
            if not row:
                raise ValueError("Unknown applicant.")
            original = json.loads(row[0])
            original[field] = value
            Profile.model_validate(original)
            conn.execute("UPDATE applicants SET profile_json=? WHERE id=?", (json.dumps(original), applicant_id))

    def export_data(self, applicant_id):
        # One consistent snapshot for application statuses and document paths.
        with self.connect(transaction=True) as conn:
            rows = [dict(r) for r in conn.execute("""SELECT a.*, j.company,j.title,j.url,r.validation_json,r.error
                FROM applications a JOIN jobs j ON j.id=a.job_id LEFT JOIN runs r ON r.id=a.latest_run_id
                WHERE a.applicant_id=? ORDER BY a.created_at,a.id""", (applicant_id,))]
            documents = {(r["run_id"], r["kind"]): r["relative_path"] for r in conn.execute("""SELECT d.* FROM documents d
                JOIN runs r ON r.id=d.run_id JOIN applications a ON a.id=r.application_id WHERE a.applicant_id=?""", (applicant_id,))}
        return rows, documents

    def record_export(self, applicant_id, relative_path, *, applications=()):
        applications = tuple(applications)
        with self.connect(transaction=True) as conn:
            conn.execute("INSERT OR REPLACE INTO export_state VALUES (?,?,?)", (applicant_id, now(), relative_path))
            conn.executemany("""UPDATE supervised_submission_attempts SET export_pending=0
                WHERE applicant_id=? AND application_id=? AND state='CONFIRMED' AND export_pending=1""",
                ((applicant_id, app_id) for app_id in applications))
            conn.executemany("""UPDATE application_queue_notes
                SET details_json=json_remove(details_json,'$.confirmation_export_pending')
                WHERE applicant_id=? AND json_extract(details_json,'$.confirmation_export_pending')=1
                AND item_key='job:'||(SELECT job_id FROM applications a WHERE a.id=? AND a.applicant_id=application_queue_notes.applicant_id)""",
                ((applicant_id, app_id) for app_id in applications))

    def tracker_data(self, applicant_id):
        """One snapshot, one discovery row per position; preparation is not submission."""
        self.profile(applicant_id)
        with self.connect(transaction=True) as conn:
            jobs = [dict(r) for r in conn.execute("""WITH ranked AS (
                SELECT bj.*,b.created_at,b.updated_at,
                ROW_NUMBER() OVER(PARTITION BY bj.job_id ORDER BY b.created_at DESC,b.id DESC) rank
                FROM batch_jobs bj JOIN discovery_batches b ON b.id=bj.batch_id WHERE b.applicant_id=?)
                SELECT r.*,o.payload_json,a.id application_id,a.status preparation_status,s.status application_status,
                (SELECT MIN(b.created_at) FROM batch_jobs x JOIN discovery_batches b ON b.id=x.batch_id
                    WHERE b.applicant_id=? AND x.job_id=r.job_id) first_discovered,
                (SELECT GROUP_CONCAT(DISTINCT source) FROM job_sources WHERE job_id=r.job_id) sources
                ,(SELECT MAX(last_seen) FROM job_sources WHERE job_id=r.job_id) last_seen
                FROM ranked r JOIN job_observations o ON o.id=r.observation_id
                LEFT JOIN applications a ON a.job_id=r.job_id AND a.applicant_id=?
                LEFT JOIN confirmed_submissions s ON s.application_id=a.id WHERE r.rank=1
                ORDER BY r.created_at DESC,r.job_id""", (applicant_id,applicant_id,applicant_id))]
            submitted = [dict(r) for r in conn.execute("""SELECT s.*,a.job_id,j.company,j.title,j.url,
                (SELECT o.payload_json FROM batch_jobs bj JOIN discovery_batches b ON b.id=bj.batch_id
                    JOIN job_observations o ON o.id=bj.observation_id WHERE bj.job_id=j.id AND b.applicant_id=a.applicant_id
                    ORDER BY b.created_at,b.id LIMIT 1) payload_json
                FROM confirmed_submissions s JOIN applications a ON a.id=s.application_id
                JOIN jobs j ON j.id=a.job_id WHERE a.applicant_id=? ORDER BY s.submitted_at DESC,a.id""", (applicant_id,))]
            documents = {(r['run_id'],r['kind']): r['relative_path'] for r in conn.execute("""SELECT d.* FROM documents d
                JOIN runs r ON r.id=d.run_id JOIN applications a ON a.id=r.application_id WHERE a.applicant_id=?""", (applicant_id,))}
        return jobs, submitted, documents

    def record_manual_submission(self, app_id, applicant_id, *, submitted_at, confirmed_by, evidence,
                                 destination, reference="", notes="", confirmed=False):
        if not confirmed or not all(v.strip() for v in (confirmed_by,evidence,destination)):
            raise ValueError("Explicit manual-submission confirmation, reviewer, destination and supporting evidence are required.")
        instant=datetime.fromisoformat(submitted_at.replace('Z','+00:00'))
        if instant.tzinfo is None or instant > datetime.now(timezone.utc):
            raise ValueError("Submission time must include its timezone and cannot be in the future.")
        app=self.application(app_id,applicant_id)
        with self.connect(transaction=True) as conn:
            if conn.execute('SELECT 1 FROM confirmed_submissions WHERE application_id=?',(app_id,)).fetchone():
                raise ValueError("Submission already recorded; update its outcome rather than create a duplicate.")
            if self._report_for(conn,applicant_id,app['job_id']):
                raise ValueError('Use Record Employer Confirmation for this reported application.')
            if (conn.execute('SELECT 1 FROM supervised_submission_attempts WHERE application_id=?',(app_id,)).fetchone()
                or conn.execute('''SELECT 1 FROM employer_sessions WHERE application_id=? AND
                   json_extract(details_json,'$.startup_recovery.submission_uncertain')=1 LIMIT 1''',(app_id,)).fetchone()):
                raise ValueError('A protected attempt must be reconciled with employer evidence. Use Record Employer Confirmation.')
            published=conn.execute("SELECT id FROM runs WHERE id=? AND status='COMPLETE'",(app['latest_run_id'],)).fetchone()
            stamp=now();status=SubmissionStatus.SUBMITTED.value
            conn.execute('INSERT INTO confirmed_submissions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                (app_id,published[0] if published else None,instant.isoformat(),'User-confirmed manual application',reference or evidence,
                 confirmed_by,destination,status,'','',notes,stamp))
            conn.execute('INSERT INTO submission_history(application_id,status,response,evidence,confirmed_by,next_action,created_at) VALUES (?,?,?,?,?,?,?)',
                (app_id,status,'',evidence,confirmed_by,'',stamp))

    def record_receipt(self, app_id, owner, *, kind, submitted_at, observed_at, destination, evidence,
                       screenshot_sha256='', submitted_again=None, preview=False):
        """Record a confirmation the user saw, for any employer. Attempts are never made retryable."""
        if kind not in RECEIPT_LABELS:
            raise ValueError('Choose the confirmation page or an email you read as evidence.')
        submitted, observed = (datetime.fromisoformat(v).astimezone(timezone.utc) for v in (submitted_at, observed_at))
        key = digest('\n'.join(('receipt', app_id, kind, destination, submitted.isoformat())))
        with self.connect(transaction=not preview) as conn:
            app = conn.execute('''SELECT a.*,j.company,j.title FROM applications a JOIN jobs j ON j.id=a.job_id
                WHERE a.id=? AND a.applicant_id=?''', (app_id, owner)).fetchone()
            if not app:
                raise ValueError('Application does not belong to this applicant.')
            attempt = conn.execute('SELECT * FROM supervised_submission_attempts WHERE application_id=?', (app_id,)).fetchone()
            saved = conn.execute('SELECT * FROM confirmed_submissions WHERE application_id=?', (app_id,)).fetchone()
            if conn.execute('SELECT 1 FROM submission_receipts WHERE receipt_key=?', (key,)).fetchone():
                return {'result': 'unchanged', 'application_id': app_id, 'company': app['company'], 'title': app['title']}
            open_attempt = bool(attempt and attempt['state'] != 'CONFIRMED')
            relation = 'same_attempt' if attempt else 'first_submission'
            if open_attempt:
                started = datetime.fromisoformat(attempt['created_at'])
                if saved:
                    known = conn.execute("""SELECT 1 FROM submission_receipts WHERE application_id=?
                        AND relation='later_submission'""", (app_id,)).fetchone()
                    if known or submitted_again and submitted > started:
                        relation = 'later_submission'
                elif submitted_again is None:
                    raise ValueError('An earlier attempt is still uncertain. State whether you submitted again after it.')
                elif submitted_again:
                    if submitted <= started:
                        raise ValueError('A later submission must be after the earlier attempt.')
                    relation = 'later_submission'
                elif not started - timedelta(minutes=5) <= submitted <= started + timedelta(hours=24):
                    raise ValueError('That time is not the earlier attempt. If you submitted again, say so.')
            summary = {'result': 'added_evidence' if saved else 'confirmed', 'application_id': app_id,
                       'company': app['company'], 'title': app['title'], 'relation': relation,
                       'earlier_attempt': attempt['state'] if attempt else None,
                       'evidence': RECEIPT_LABELS[kind], 'submitted_at': submitted.isoformat(), 'destination': destination}
            if preview:
                return {**summary, 'result': 'preview: ' + summary['result']}
            stamp, label = now(), RECEIPT_LABELS[kind]
            details = {'source': kind, 'text': evidence, 'destination': destination,
                       'submitted_at': submitted.isoformat(), 'observed_at': observed.isoformat()}
            if screenshot_sha256:
                details['screenshot_sha256'] = screenshot_sha256
            encoded = json.dumps(details, sort_keys=True)
            status = saved['status'] if saved else SubmissionStatus.SUBMITTED.value
            if not saved:
                complete = conn.execute("SELECT id FROM runs WHERE id=? AND status='COMPLETE'", (app['latest_run_id'],)).fetchone()
                if relation == 'same_attempt':
                    run_id = attempt['document_run_id']
                elif relation == 'later_submission':
                    run_id = None  # Which documents went out the second time is not known.
                else:
                    run_id = complete['id'] if complete else None
                conn.execute('INSERT INTO confirmed_submissions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                    (app_id, run_id, submitted.isoformat(), 'User-confirmed manual application', 'receipt-' + key,
                     label, destination, status, '', '', '', stamp))
            conn.execute('INSERT INTO submission_history(application_id,status,response,evidence,confirmed_by,next_action,created_at) VALUES (?,?,?,?,?,?,?)',
                (app_id, status, label, encoded, label, saved['next_action'] if saved else '', stamp))
            conn.execute('''INSERT INTO submission_receipts(receipt_key,application_id,kind,relation,attempt_id,
                submitted_at,observed_at,evidence_json,confirmed_by,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)''',
                (key, app_id, kind, relation, attempt['id'] if attempt else None, submitted.isoformat(),
                 observed.isoformat(), encoded, label, stamp))
            if open_attempt and not saved and relation == 'same_attempt':
                receipt = json.dumps({**details, 'attempt_id': attempt['id'], 'receipt_id': 'receipt-' + key}, sort_keys=True)
                conn.execute("UPDATE supervised_submission_attempts SET state='CONFIRMED',receipt_json=?,export_pending=1,updated_at=? WHERE id=?",
                             (receipt, stamp, attempt['id']))
                conn.execute("UPDATE submission_verifications SET state='CONFIRMED',updated_at=? WHERE attempt_id=?", (stamp, attempt['id']))
            if not saved:
                note = conn.execute('SELECT details_json,archived FROM application_queue_notes WHERE applicant_id=? AND item_key=?',
                                    (owner, 'job:' + app['job_id'])).fetchone()
                noted = json.loads(note['details_json']) if note else {}
                noted.pop('confirmation_review', None)
                noted['confirmation_export_pending'] = 1
                conn.execute('INSERT OR REPLACE INTO application_queue_notes VALUES (?,?,?,?,?,?)',
                    (owner, 'job:' + app['job_id'], app['job_id'], note['archived'] if note else 0, json.dumps(noted), stamp))
            return summary

    def record_application_response(self, app_id, applicant_id, *, status, response, evidence, confirmed_by,
                                    next_action="", confirmed=False, confirmed_offer=False):
        status=SubmissionStatus(status)
        if not confirmed or not all(v.strip() for v in (response,evidence,confirmed_by)):
            raise ValueError("A user-reviewed response, evidence and reviewer are required; messages cannot update outcomes automatically.")
        if status == SubmissionStatus.OFFER and not confirmed_offer:
            raise ValueError("An offer requires explicit offer confirmation; an interview invitation is not an offer.")
        self.application(app_id,applicant_id)
        with self.connect(transaction=True) as conn:
            stamp=now()
            if conn.execute('UPDATE confirmed_submissions SET status=?,latest_response=?,next_action=?,updated_at=? WHERE application_id=?',
                (status.value,response,next_action,stamp,app_id)).rowcount != 1:
                raise ValueError("Only a confirmed submission can receive an employer outcome.")
            conn.execute('INSERT INTO submission_history(application_id,status,response,evidence,confirmed_by,next_action,created_at) VALUES (?,?,?,?,?,?,?)',
                (app_id,status.value,response,evidence,confirmed_by,next_action,stamp))

    def create_application(self, applicant_id, job: JobInput):
        # A URL, when supplied, identifies the requisition independently of JD edits.
        key = ("url:" + job.url.strip().rstrip("/") if job.url else
               "text:" + normalized(job.company) + "\n" + normalized(job.title) + "\n" + normalized(job.description))
        identity = digest(key)
        job_id = str(uuid5(NAMESPACE_URL, "ai-job-engine:job:" + identity))
        app_id = str(uuid5(NAMESPACE_URL, "ai-job-engine:application:" + applicant_id + ":" + job_id))
        with self.connect(transaction=True) as conn:
            if not conn.execute("SELECT 1 FROM applicants WHERE id=?", (applicant_id,)).fetchone():
                raise ValueError("Unknown applicant.")
            existing = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if existing and any(normalized(existing[k]) != normalized(getattr(job, k))
                                for k in ("company", "title", "description")):
                raise ValueError("This job URL already has a different saved snapshot. Review the existing application.")
            conn.execute("INSERT OR IGNORE INTO jobs VALUES (?,?,?,?,?,?,?)", (
                job_id, identity, job.company, job.title, job.description, job.url, now()))
            inserted = conn.execute("INSERT OR IGNORE INTO applications VALUES (?,?,?,?,?,?,?)", (
                app_id, applicant_id, job_id, Status.DRAFT.value, None, now(), now())).rowcount
        return app_id, bool(inserted)

    def application(self, app_id, applicant_id):
        with self.connect() as conn:
            row = conn.execute("""SELECT a.*, j.company, j.title, j.description, j.url FROM applications a
                JOIN jobs j ON j.id=a.job_id WHERE a.id=? AND a.applicant_id=?""", (app_id, applicant_id)).fetchone()
        if row is None:
            raise ValueError("Application does not belong to this applicant.")
        return dict(row)

    def application_job(self, app_id, applicant_id):
        """Observed job context for answer grounding; never another applicant's row."""
        with self.connect() as conn:
            row=conn.execute('''SELECT o.payload_json FROM job_observations o
                JOIN applications a ON a.job_id=o.job_id WHERE a.id=? AND a.applicant_id=?
                ORDER BY o.observed_at DESC LIMIT 1''',(app_id,applicant_id)).fetchone()
        return DiscoveredJob.model_validate_json(row[0]) if row else None

    def history(self, applicant_id):
        with self.connect() as conn:
            return [dict(r) for r in conn.execute("""SELECT a.*, j.company, j.title, j.url,
                r.validation_json, r.error, r.started_at, r.finished_at
                FROM applications a JOIN jobs j ON j.id=a.job_id
                LEFT JOIN runs r ON r.id=a.latest_run_id
                WHERE a.applicant_id=? ORDER BY a.created_at DESC""", (applicant_id,))]

    @staticmethod
    def transition(conn, app_id, status):
        row = conn.execute("SELECT status FROM applications WHERE id=?", (app_id,)).fetchone()
        if row is None or status not in TRANSITIONS[Status(row[0])]:
            raise ValueError("Invalid application state transition.")
        conn.execute("UPDATE applications SET status=?,updated_at=? WHERE id=?", (status.value, now(), app_id))

    def start_run(self, app_id, applicant_id, revision_id, configuration, *, retry=False, profile_snapshot=None,
                  expected_failed_run=None, expected_ready_run=None):
        run_id = str(uuid4())
        with self.connect(transaction=True) as conn:
            app = conn.execute("SELECT * FROM applications WHERE id=? AND applicant_id=?", (app_id, applicant_id)).fetchone()
            if not app:
                raise ValueError("Application ownership mismatch.")
            if self._report_for(conn,applicant_id,app['job_id']):
                raise ValueError('The applicant already reported submission. Reconciliation only.')
            if self._prepared_email_review_for(conn,applicant_id,app_id):
                raise ValueError('An email match is awaiting review. Reconciliation only.')
            if expected_ready_run and (app['status']!='READY' or app['latest_run_id']!=expected_ready_run
                    or self._submission_conflict(conn,app_id)
                    or conn.execute('SELECT 1 FROM confirmed_submissions WHERE application_id=?',(app_id,)).fetchone()):
                raise ValueError('The validated package or submission state changed. Refresh before improving tailoring.')
            if expected_failed_run:
                if app['status'] != Status.FAILED.value or app['latest_run_id'] != expected_failed_run:
                    raise ValueError('This failure is no longer the latest run. Refresh the application.')
                from .application_queue import rejected_opportunity
                note = conn.execute('SELECT archived,details_json FROM application_queue_notes WHERE applicant_id=? AND item_key=?',
                                    (applicant_id, 'job:'+app['job_id'])).fetchone()
                if (self._submission_conflict(conn, app_id) or conn.execute('SELECT 1 FROM confirmed_submissions WHERE application_id=?', (app_id,)).fetchone()
                        or note and (note['archived'] or rejected_opportunity(json.loads(note['details_json'])))):
                    raise ValueError('The application is protected. Document retry is unavailable.')
                context = configuration['preparation_context']
                claimed = conn.execute("""UPDATE processing_queue SET status='PREPARING',reason=?,application_id=?,updated_at=?
                    WHERE applicant_id=? AND job_id=? AND batch_id=? AND observation_id=? AND status='FAILED'""",
                    ('Retrying validated-document preparation', app_id, now(), applicant_id, app['job_id'],
                     context['discovery_batch_id'], configuration['source_observation_id']))
                if claimed.rowcount != 1:
                    raise ValueError('The failed queue entry changed. Refresh before retrying.')
            if app["status"] != Status.DRAFT.value and not retry:
                raise ValueError("Application already exists. Use explicit retry after reviewing its history.")
            if not conn.execute("SELECT 1 FROM evidence_revisions WHERE id=? AND applicant_id=?", (revision_id, applicant_id)).fetchone():
                raise ValueError("Evidence ownership mismatch.")
            self.transition(conn, app_id, Status.PREPARING)
            accepted = conn.execute("SELECT profile_json,active_revision FROM applicants WHERE id=?", (applicant_id,)).fetchone()
            if accepted["active_revision"] != revision_id or (profile_snapshot and Profile.model_validate_json(accepted["profile_json"]) != Profile.model_validate_json(profile_snapshot)):
                raise ValueError("Profile or approved evidence changed before preparation. Start again.")
            profile = accepted["profile_json"]
            conn.execute("INSERT INTO runs (id,application_id,revision_id,profile_json,configuration_json,status,started_at) VALUES (?,?,?,?,?,?,?)",
                         (run_id, app_id, revision_id, profile, json.dumps(configuration), "RUNNING", now()))
            conn.execute("UPDATE applications SET latest_run_id=? WHERE id=?", (run_id, app_id))
        return run_id

    def event(self, app_id, run_id, stage, message):
        with self.connect(transaction=True) as conn:
            conn.execute("INSERT INTO events(application_id,run_id,stage,message,created_at) VALUES (?,?,?,?,?)",
                         (app_id, run_id, stage, message, now()))

    def save_stage(self, run_id, field, value):
        if field not in {"analysis_json", "selected_fact_ids_json", "draft_json", "validation_json", "configuration_json"}:
            raise ValueError("Unknown stage field.")
        with self.connect(transaction=True) as conn:
            if conn.execute(f"UPDATE runs SET {field}=? WHERE id=? AND status='RUNNING'",
                            (json.dumps(value), run_id)).rowcount != 1:
                raise ValueError("Run is no longer active.")

    def complete(self, app_id, run_id, documents):
        with self.connect(transaction=True) as conn:
            row = conn.execute("SELECT * FROM runs WHERE id=? AND application_id=? AND status='RUNNING'", (run_id, app_id)).fetchone()
            if row is None or not row["validation_json"] or json.loads(row["validation_json"])["outcome"] == "HARD_FAIL":
                raise ValueError("Cannot complete an unvalidated run.")
            self.transition(conn, app_id, Status.NEEDS_REVIEW)
            for kind, relative_path, sha in documents:
                conn.execute("INSERT INTO documents VALUES (?,?,?,?)", (run_id, kind, relative_path, sha))
            conn.execute("UPDATE runs SET status='COMPLETE',finished_at=? WHERE id=?", (now(), run_id))

    def fail(self, app_id, run_id, error, *, document_retry=False):
        with self.connect(transaction=True) as conn:
            row = conn.execute("SELECT status FROM runs WHERE id=? AND application_id=?", (run_id, app_id)).fetchone()
            if row and row[0] == "RUNNING":
                self.transition(conn, app_id, Status.FAILED)
                conn.execute("UPDATE runs SET status='FAILED',error=?,finished_at=? WHERE id=?", (error, now(), run_id))
                if document_retry:
                    conn.execute("""UPDATE processing_queue SET status='FAILED',reason=?,updated_at=?
                        WHERE application_id=? AND status='PREPARING'""",
                        ('Document retry failed. Review the latest validation findings.', now(), app_id))

    def run(self, run_id, applicant_id):
        with self.connect() as conn:
            row = conn.execute("""SELECT r.* FROM runs r JOIN applications a ON a.id=r.application_id
                WHERE r.id=? AND a.applicant_id=?""", (run_id, applicant_id)).fetchone()
        if row is None:
            raise ValueError("Run ownership mismatch.")
        return dict(row)

    def documents(self, run_id, applicant_id):
        self.run(run_id, applicant_id)
        with self.connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM documents WHERE run_id=?", (run_id,))]

    def preserve_prior_ready_run(self, app_id, owner, previous_run):
        """Keep a validated package current if an explicit tailoring upgrade failed."""
        with self.connect(transaction=True) as conn:
            conn.execute('''UPDATE applications SET latest_run_id=?,status='READY',updated_at=?
                WHERE id=? AND applicant_id=? AND status IN ('FAILED','NEEDS_REVIEW')
                AND EXISTS (SELECT 1 FROM runs old WHERE old.id=? AND old.application_id=applications.id
                    AND old.status='COMPLETE' AND old.reviewed_by IS NOT NULL)
                AND EXISTS (SELECT 1 FROM runs replacement WHERE replacement.id=applications.latest_run_id
                    AND json_extract(replacement.configuration_json,'$.preparation_context.upgrade_from')=?)''',
                (previous_run,now(),app_id,owner,previous_run,previous_run))

    def approve(self, app_id, applicant_id, reviewer, expected_run_id):
        if not reviewer.strip():
            raise ValueError("Reviewer name is required.")
        with self.connect(transaction=True) as conn:
            app = conn.execute("SELECT * FROM applications WHERE id=? AND applicant_id=?", (app_id, applicant_id)).fetchone()
            if not app or app["latest_run_id"] != expected_run_id:
                raise ValueError("Application changed during review. Review its latest run.")
            self.transition(conn, app_id, Status.READY)
            conn.execute("UPDATE runs SET reviewed_by=?,reviewed_at=? WHERE id=?", (reviewer, now(), app["latest_run_id"]))

    def recover(self, app_id, applicant_id):
        app = self.application(app_id, applicant_id)
        if app["status"] != Status.PREPARING.value:
            raise ValueError("Only an interrupted PREPARING application can be recovered.")
        self.fail(app_id, app["latest_run_id"], "Interrupted preparation manually recovered. Retry creates a new run.")

    def create_discovery_batch(self, applicant_id, revision_id, profile, preferences, mode):
        identifier = str(uuid4())
        with self.connect(transaction=True) as conn:
            if not conn.execute("SELECT 1 FROM evidence_revisions WHERE id=? AND applicant_id=?", (revision_id, applicant_id)).fetchone():
                raise ValueError("Search evidence ownership mismatch.")
            try:
                conn.execute("INSERT INTO discovery_batches VALUES (?,?,?,?,?,?,?,NULL,0,?,?,NULL)",
                             (identifier, applicant_id, revision_id, profile.model_dump_json(), preferences.model_dump_json(),
                              mode, "RUNNING", now(), now()))
            except sqlite3.IntegrityError:
                raise ValueError("This applicant already has an active search. Resume or stop it before starting another.") from None
        return identifier

    def discovery_batch(self, batch_id, applicant_id):
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM discovery_batches WHERE id=? AND applicant_id=?", (batch_id, applicant_id)).fetchone()
        if row is None:
            raise ValueError("Discovery batch does not belong to this applicant.")
        return dict(row)

    def latest_discovery_batch(self, applicant_id, *, since='', before=''):
        with self.connect() as conn:
            row = conn.execute('''SELECT * FROM discovery_batches WHERE applicant_id=? AND created_at>=?
                AND (?='' OR created_at<?) ORDER BY created_at DESC,rowid DESC LIMIT 1''',
                (applicant_id, since, before, before)).fetchone()
        return dict(row) if row else None

    def claim_discovery(self, batch_id, applicant_id, owner):
        with self.connect(transaction=True) as conn:
            row = conn.execute("SELECT * FROM discovery_batches WHERE id=? AND applicant_id=?", (batch_id, applicant_id)).fetchone()
            if not row or row["status"] not in {"RUNNING", "PAUSED", "FAILED"}:
                raise ValueError("This search cannot be resumed.")
            if row["owner"] and row["lease_until"] > time.time():
                raise ValueError("Another worker still owns this search. Wait for lease expiry after an interrupted process.")
            other = conn.execute("""SELECT 1 FROM discovery_batches WHERE applicant_id=? AND id<>?
                AND status IN ('RUNNING','PAUSED','STOPPING')""", (applicant_id, batch_id)).fetchone()
            if other:
                raise ValueError("Another search is active for this applicant. Stop it before resuming this batch.")
            conn.execute("UPDATE discovery_batches SET owner=?,lease_until=?,status='RUNNING',error=NULL,updated_at=? WHERE id=?",
                         (owner, time.time() + 90, now(), batch_id))

    def discovery_checkpoint(self, batch_id, owner):
        # Most checkpoints only read controls. Avoid taking SQLite's write lock
        # for every job and every paused-loop tick; renew well before expiry.
        with self.connect() as conn:
            row = conn.execute("SELECT status,owner,lease_until FROM discovery_batches WHERE id=?", (batch_id,)).fetchone()
            if not row or row["owner"] != owner:
                raise ValueError("Discovery worker lost ownership.")
        if row['lease_until']<=time.time()+60:
            with self.connect(transaction=True) as conn:
                updated=conn.execute("UPDATE discovery_batches SET lease_until=?,updated_at=? WHERE id=? AND owner=?",
                    (time.time()+90,now(),batch_id,owner))
                if updated.rowcount!=1:raise ValueError('Discovery worker lost ownership.')
        return row["status"]

    def control_discovery(self, batch_id, applicant_id, action):
        transitions = {"pause": ({"RUNNING"}, "PAUSED"), "resume": ({"PAUSED"}, "RUNNING"),
                       "stop": ({"RUNNING", "PAUSED", "STOPPING"}, "STOPPING")}
        permitted, destination = transitions[action]
        with self.connect(transaction=True) as conn:
            row = conn.execute("SELECT * FROM discovery_batches WHERE id=? AND applicant_id=?", (batch_id, applicant_id)).fetchone()
            if not row or row["status"] not in permitted:
                raise ValueError("Search control is not valid in its current state.")
            if action == "stop" and (not row["owner"] or row["lease_until"] < time.time()):
                destination = "STOPPED"
            conn.execute("UPDATE discovery_batches SET status=?,updated_at=? WHERE id=?", (destination, now(), batch_id))

    def finish_discovery(self, batch_id, owner, status, error=None):
        if status not in {"COMPLETED", "FAILED", "STOPPED", "PAUSED"}:
            raise ValueError("Invalid final discovery state.")
        with self.connect(transaction=True) as conn:
            # A stop accepted after the last checkpoint still wins over completion.
            if conn.execute("""UPDATE discovery_batches SET
                            status=CASE WHEN status='STOPPING' THEN 'STOPPED' ELSE ? END,
                            error=?,owner=NULL,lease_until=0,updated_at=? WHERE id=? AND owner=?""",
                            (status, error, now(), batch_id, owner)).rowcount != 1:
                raise ValueError("Discovery ownership changed before completion.")

    def discovery_fetch(self, batch_id, board):
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM discovery_fetches WHERE batch_id=? AND board=?", (batch_id, board)).fetchone()
        return dict(row) if row else None

    def save_discovery_fetch(self, batch_id, board, result=None, error=None):
        with self.connect(transaction=True) as conn:
            conn.execute("INSERT OR REPLACE INTO discovery_fetches VALUES (?,?,?,?,?)", (batch_id, board, result, error, now()))

    def alert_processed(self, owner, identifier):
        with self.connect() as conn:
            exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='processed_job_alerts'").fetchone()
            return bool(exists and conn.execute('SELECT 1 FROM processed_job_alerts WHERE applicant_id=? AND fingerprint=?',
                                               (owner,digest(owner+':'+identifier))).fetchone())

    def remember_alert(self, owner, identifier):
        with self.connect(transaction=True) as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS processed_job_alerts (
                applicant_id TEXT NOT NULL, fingerprint TEXT NOT NULL, processed_at TEXT NOT NULL,
                PRIMARY KEY(applicant_id,fingerprint))''')
            conn.execute("DELETE FROM processed_job_alerts WHERE applicant_id=? AND processed_at<strftime('%Y-%m-%d','now','-30 days')",(owner,))
            conn.execute("INSERT OR IGNORE INTO processed_job_alerts VALUES (?,?,?)",(owner,digest(owner+':'+identifier),now()))

    def unresolved_linkedin_leads(self, applicant_id, *, since='', limit=16, carry_verified_from=''):
        if limit <= 0:
            return []
        with self.connect() as conn:
            rows = conn.execute("""SELECT payload_json FROM (
                SELECT o.payload_json, d.id AS batch_id, ROW_NUMBER() OVER (
                    PARTITION BY json_extract(o.payload_json, '$.provenance.linkedin_job_id')
                    ORDER BY d.created_at DESC, d.id DESC) AS newness
                FROM discovery_batches d JOIN batch_jobs b ON b.batch_id=d.id
                JOIN job_observations o ON b.observation_id=o.id
                WHERE d.applicant_id=? AND d.created_at>=?
                AND json_extract(o.payload_json, '$.provenance.linkedin_job_id') <> ''
            ) WHERE newness=1 AND (
                (json_extract(payload_json, '$.source')='job_alert' AND json_extract(payload_json, '$.description_quality') IN ('snippet','unavailable'))
                OR (batch_id=? AND json_extract(payload_json, '$.description_quality')='full'
                    AND json_extract(payload_json, '$.provenance.official_verification')='Exact posting found')
            )
            ORDER BY json_extract(payload_json, '$.description_quality')='full',
                     COALESCE(json_extract(payload_json, '$.provenance.official_verification_retry_at'), '')
            LIMIT ?""", (applicant_id, since, carry_verified_from, limit)).fetchall()
        return [DiscoveredJob.model_validate_json(row[0]) for row in rows]

    def ingest_discovered(self, batch_id, applicant_id, job: DiscoveredJob, *, prefer=None):
        from .discovery import canonical_url, identity_aliases, identity_key
        self.discovery_batch(batch_id, applicant_id)
        key = digest(identity_key(job.source, job.board, job.job_url, job.requisition_id))
        candidate_id = str(uuid5(NAMESPACE_URL, "ai-job-engine:job:" + key))
        payload = job.model_dump(mode="json")
        # A new actual collection is a new immutable observation. Reusing an
        # unchanged cached collection retains its original timestamp/hash.
        semantic = payload
        snapshot_hash = digest(json.dumps(semantic, sort_keys=True))
        with self.connect(transaction=True) as conn:
            existing = conn.execute("SELECT job_id FROM job_sources WHERE source=? AND source_id=?", (job.source, job.source_id)).fetchone()
            aliases=identity_aliases(job)
            matches={existing[0]} if existing else set()
            for alias in aliases:
                known=conn.execute('SELECT job_id FROM job_identity_aliases WHERE alias=? AND ambiguous=0',(alias,)).fetchone()
                if known:matches.add(known['job_id'])
            if len(matches) == 2 and job.provenance.get('official_verification') == 'Exact posting found' and job.employer_url:
                discovery_alias = 'url:' + canonical_url(job.provenance['discovery_url'])
                original = conn.execute('SELECT job_id FROM job_identity_aliases WHERE alias=? AND ambiguous=0',
                                        (discovery_alias,)).fetchone()
                official = conn.execute('SELECT job_id FROM job_identity_aliases WHERE alias=? AND ambiguous=0',
                                        ('url:' + canonical_url(job.employer_url),)).fetchone()
                original_unused = original and not conn.execute(
                        """SELECT 1 FROM applications WHERE job_id=? UNION ALL
                           SELECT 1 FROM processing_queue WHERE job_id=? UNION ALL
                           SELECT 1 FROM application_queue_notes WHERE item_key='job:'||? LIMIT 1""", (original[0],) * 3).fetchone()
                official_applied = official and conn.execute('''SELECT 1 FROM applications a JOIN confirmed_submissions s
                    ON s.application_id=a.id WHERE a.applicant_id=? AND a.job_id=?''',(applicant_id,official[0])).fetchone()
                if original and official and {original[0], official[0]} == matches and (original_unused or official_applied):
                    # Keep the earlier alert-only identity and its observations as history.
                    # The new employer observation carries the original listing in provenance.
                    matches.remove(original[0])
                    aliases.discard(discovery_alias)
            if len(matches)>1:
                raise ValueError('Conflicting verified position identities; review instead of merging historical jobs.')
            job_id=next(iter(matches)) if matches else candidate_id
            # Existing jobs retain their original JD; source updates are versioned
            # observations rather than edits to historical application evidence.
            conn.execute("INSERT OR IGNORE INTO jobs VALUES (?,?,?,?,?,?,?)", (job_id, key, job.company, job.title, job.description, job.job_url, now()))
            for alias in aliases:self._save_alias(conn,alias,job_id)
            conn.execute("""INSERT INTO job_sources VALUES (?,?,?,?,?,?) ON CONFLICT(source,source_id)
                DO UPDATE SET last_seen=excluded.last_seen""", (job.source, job.source_id, job.board, job_id, now(), now()))
            observation_id = str(uuid5(NAMESPACE_URL, "ai-job-engine:observation:" + job_id + ":" + snapshot_hash))
            conn.execute("INSERT OR IGNORE INTO job_observations VALUES (?,?,?,?,?)", (observation_id, job_id, snapshot_hash, job.model_dump_json(), now()))
            conn.execute("INSERT OR IGNORE INTO batch_jobs(batch_id,job_id,observation_id) VALUES (?,?,?)", (batch_id, job_id, observation_id))
            current=conn.execute('''SELECT b.qualification_json,o.payload_json FROM batch_jobs b
                JOIN job_observations o ON o.id=b.observation_id WHERE b.batch_id=? AND b.job_id=?''',(batch_id,job_id)).fetchone()
            if prefer and current['qualification_json'] is None and prefer(job)>prefer(DiscoveredJob.model_validate_json(current['payload_json'])):
                conn.execute('UPDATE batch_jobs SET observation_id=? WHERE batch_id=? AND job_id=?',(observation_id,batch_id,job_id))
        return job_id, observation_id

    def qualification_result(self, batch_id, job_id):
        with self.connect() as conn:
            row = conn.execute("SELECT qualification_json FROM batch_jobs WHERE batch_id=? AND job_id=?", (batch_id, job_id)).fetchone()
        return Qualification.model_validate_json(row[0]) if row and row[0] else None

    def screened_postings(self, applicant_id, batch_id, *, jobs=None):
        """Previously screened unchanged postings, scoped to facts and policy.

        Volatile fetch timestamps never make an unchanged job new. Changed
        descriptions, preferences, evidence or qualification rules do.
        """
        from .models import Profile,SearchPreferences
        from .qualification_policy import VERSION
        from .discovery import identity_aliases
        keys=set().union(*(identity_aliases(job) for job in jobs)) if jobs is not None else None
        if keys==set():return {}
        scope='' if keys is None else (' AND EXISTS (SELECT 1 FROM job_identity_aliases i'
            ' WHERE i.job_id=b.job_id AND i.ambiguous=0 AND i.alias IN ('+','.join('?' for _ in keys)+'))')
        current=self.discovery_batch(batch_id,applicant_id)
        current_profile=Profile.model_validate_json(current['profile_json']).model_dump(mode='json')
        current_preferences=SearchPreferences.model_validate_json(current['preferences_json']).model_dump(mode='json')
        # Scheduling controls do not change qualification semantics.
        for key in ('max_qualified','max_discovery_jobs','preparation_workers','sources'):current_preferences.pop(key,None)
        with self.connect() as conn:
            answer_update=conn.execute('SELECT MAX(updated_at) FROM applicant_answers WHERE applicant_id=?',(applicant_id,)).fetchone()[0]
            rows=conn.execute('''SELECT b.job_id,b.qualification_json,o.payload_json,d.profile_json,d.preferences_json,d.revision_id,d.created_at
                FROM batch_jobs b JOIN discovery_batches d ON d.id=b.batch_id
                JOIN job_observations o ON o.id=b.observation_id
                WHERE d.applicant_id=? AND d.id<>? AND b.qualification_json IS NOT NULL AND d.revision_id=?'''
                +scope+' ORDER BY d.created_at DESC',(applicant_id,batch_id,current['revision_id'],*(keys or ()))).fetchall()
        aliases={};checked=set()
        for row in rows:
            if row['job_id'] in checked:continue
            if answer_update and answer_update>row['created_at']:continue
            if row['revision_id']!=current['revision_id'] or json.loads(row['qualification_json']).get('version')!=VERSION:continue
            profile=Profile.model_validate_json(row['profile_json']).model_dump(mode='json')
            preferences=SearchPreferences.model_validate_json(row['preferences_json']).model_dump(mode='json')
            for key in ('max_qualified','max_discovery_jobs','preparation_workers','sources'):preferences.pop(key,None)
            # Preferences live inside Profile as well as the explicit snapshot.
            profile.pop('search_preferences',None);reference=dict(current_profile);reference.pop('search_preferences',None)
            if profile!=reference or preferences!=current_preferences:continue
            checked.add(row['job_id']);job=DiscoveredJob.model_validate_json(row['payload_json'])
            signature=self.screening_signature(job)
            for alias in identity_aliases(job):aliases[alias]=signature
        return aliases

    @staticmethod
    def screening_signature(job):
        payload=job.model_dump(mode='json')
        for key in ('fetched_at','source_updated_at','source_created_at','warnings','source_attribution','metadata_notes'):
            payload.pop(key,None)
        return digest(json.dumps(payload,sort_keys=True))

    def save_qualification(self, batch_id, job_id, qualification):
        with self.connect(transaction=True) as conn:
            conn.execute("UPDATE batch_jobs SET qualification_json=? WHERE batch_id=? AND job_id=? AND qualification_json IS NULL",
                         (qualification.model_dump_json(), batch_id, job_id))

    def discovery_rows(self, batch_id, applicant_id):
        self.discovery_batch(batch_id, applicant_id)
        return self._discovery_rows(applicant_id, "b.batch_id=?", (batch_id,))

    def discovery_row(self, batch_id, applicant_id, job_id):
        rows = self._discovery_rows(applicant_id, 'b.batch_id=? AND b.job_id=?', (batch_id, job_id))
        return rows[0] if rows else None

    def processing_rows(self, applicant_id):
        """Pending/prepared queue records remain visible across later searches."""
        self.profile(applicant_id)
        return self._discovery_rows(applicant_id, "q.batch_id=b.batch_id AND b.selected=1", ())

    def pending_screened_rows(self,applicant_id,*,since='',documents_first=False):
        """Preserve eligible backlog beyond an older selection chunk's size."""
        unresolved = 'a.latest_run_id IS NULL'
        if documents_first:
            unresolved += ''' OR (a.status='FAILED' AND EXISTS (SELECT 1 FROM application_queue_notes n
                WHERE n.applicant_id=a.applicant_id AND n.job_id=a.job_id AND n.archived=0
                AND json_extract(n.details_json,'$.document_retry_run')=a.latest_run_id))'''
        rows=self._discovery_rows(applicant_id, f'''({unresolved}) AND b.rowid IN (
            SELECT saved_row FROM (SELECT prior.rowid saved_row, row_number() OVER (
                PARTITION BY prior.job_id ORDER BY d.created_at DESC,d.rowid DESC) rank
                FROM batch_jobs prior JOIN discovery_batches d ON d.id=prior.batch_id
                WHERE d.applicant_id=? AND d.created_at>=? AND prior.qualification_json IS NOT NULL) WHERE rank=1)
            ''' + ('' if documents_first else
                   " AND json_extract(qualification_json,'$.outcome') IN ('Confident','Target','Reach','Super Reach')"), (applicant_id,since))
        if documents_first:
            return rows
        from .qualification import automatically_eligible
        return [row for row in rows if row['qualification_json'] and automatically_eligible(Qualification.model_validate_json(row['qualification_json']))]

    def _discovery_rows(self, applicant_id, condition, parameters):
        with self.connect() as conn:
            run = self._saved_qualification_run(conn, applicant_id)
            join = ' LEFT JOIN saved_qualifications s ON s.revision_id=? AND s.observation_id=b.observation_id AND b.qualification_json IS NOT NULL' if run else ''
            qualification = 'COALESCE(s.qualification_json,b.qualification_json)' if run else 'b.qualification_json'
            effective_revision = 'CASE WHEN s.observation_id IS NOT NULL THEN ? ELSE batch.revision_id END' if run else 'batch.revision_id'
            assessed_at = 'CASE WHEN s.observation_id IS NOT NULL THEN ? END' if run else 'NULL'
            bindings = (run['evidence_id'], run['created_at'], run['id']) if run else ()
            condition = condition.replace('json_extract(qualification_json,', f'json_extract({qualification},')
            return [dict(r) for r in conn.execute(f"""SELECT b.batch_id,b.job_id,b.observation_id,b.selected,
                batch.created_at AS discovery_batch_created_at,
                {qualification} qualification_json,{effective_revision} qualification_revision_id,{assessed_at} qualification_checked_at,
                o.payload_json,q.status queue_status,q.reason queue_reason,
                a.status preparation_status,a.latest_run_id AS preparation_run_id,q.submission_status,
                q.batch_id queue_batch_id,q.observation_id queue_observation_id
                FROM batch_jobs b JOIN job_observations o ON o.id=b.observation_id
                JOIN discovery_batches batch ON batch.id=b.batch_id {join}
                LEFT JOIN processing_queue q ON q.applicant_id=? AND q.job_id=b.job_id
                LEFT JOIN applications a ON a.applicant_id=? AND a.job_id=b.job_id
                WHERE batch.applicant_id=? AND """ + condition + " ORDER BY o.observed_at,b.job_id", (*bindings, applicant_id, applicant_id, applicant_id, *parameters))]

    def discovery_summary(self, batch_id, applicant_id):
        rows = self.discovery_rows(batch_id, applicant_id)
        plan=json.loads(self.discovery_batch(batch_id,applicant_id)['preferences_json'])
        from .models import SourceSpec
        specs=[SourceSpec.model_validate(spec) for spec in plan.get('sources',[])]
        def provider_row(provider, board, *, query='', location='', category='', seniority=''):
            return dict(provider=provider, board=board, query=query, location=location, category=category,
                        seniority=seniority, states=set(), returned=0, unique=set(), complete=set(),
                        retained=0, old_retained=set(), intake={}, requests=0, cache_hits=0,
                        truncated=False, retry_at='', errors=set(), endpoint_labels=set(), error_count=0,
                        intake_recorded=False, visits=0, responses=0)

        provider_results={spec.cache_key: provider_row(spec.source, spec.company, query=spec.query,
            location=spec.location or ('NYC' if spec.source=='nyc' else spec.country if spec.source in {'jobicy','himalayas'} else ''),
            category=spec.category, seniority=spec.seniority) for spec in specs}
        qualifications_by_source = {}
        for row in rows:
            job = json.loads(row['payload_json'])
            qualifications_by_source[(job['source'],job['source_id'])] = json.loads(row['qualification_json'] or '{}')
        retained_ids=set(qualifications_by_source)
        relevant_ids={key for key, qualification in qualifications_by_source.items() if qualification.get('career_status')=='Eligible'}
        outcomes = {}
        for row in rows:
            if row["qualification_json"]:
                label = json.loads(row["qualification_json"])["outcome"]
                outcomes[label] = outcomes.get(label, 0) + 1
        with self.connect() as conn:
            fetches = [dict(r) for r in conn.execute("SELECT board,error,fetched_at FROM discovery_fetches WHERE batch_id=?", (batch_id,))]
        from .discovery import canonical_url, identity_key
        snapshots = []
        for fetch in fetches:
            key = (batch_id, fetch["board"], fetch["fetched_at"])
            with self._fetch_counts_lock:
                cached=self._fetch_counts.get(key)
                if cached is not None:self._fetch_counts.move_to_end(key)
            if cached is None:
                with self.connect() as conn:
                    stored = conn.execute("SELECT result_json FROM discovery_fetches WHERE batch_id=? AND board=?", (batch_id, fetch["board"])).fetchone()
                value = stored[0] if stored else None
                snapshot = json.loads(value) if value else {'jobs':[],'raw_count':0,'malformed':0}
                jobs = snapshot["jobs"]
                cached = {"raw": snapshot["raw_count"], "normalized": len(jobs), "malformed": snapshot["malformed"],
                    "unlisted": snapshot.get("skipped_unlisted", 0), "truncated": snapshot.get("truncated", False),
                    "cache_hits": snapshot.get("cache_hits", 0), "network_requests": snapshot.get("network_requests", 0),
                    "ids": {(j["source"], j["source_id"]) for j in jobs},
                          'full_ids': {(j['source'],j['source_id']) for j in jobs if j.get('description_quality','full')=='full'},
                          'status':snapshot.get('status') or ('cooldown' if 'Public source is cooling down.' in snapshot.get('warnings',[]) else ''),
                          'http':snapshot.get('http_status'),'retry_at':snapshot.get('retry_at') or '',
                          'endpoint_label':snapshot.get('endpoint_label') or '',
                          'intake':snapshot.get('intake') or {},
                    "urls": {canonical_url(j["job_url"], allow_http=j["source"] == "greenhouse") for j in jobs},
                    "logical": {identity_key(j["source"], j["board"], j["job_url"], j.get("requisition_id", "")) for j in jobs}}
                with self._fetch_counts_lock:
                    self._fetch_counts[key]=cached
                    self._fetch_counts.move_to_end(key)
                    while len(self._fetch_counts)>128:self._fetch_counts.popitem(last=False)
            board = fetch['board'].split('#')[0]
            if board not in provider_results:
                provider_name, separator, board_name = board.partition(':')
                provider_results[board] = provider_row(provider_name if separator else '', board_name if separator else board)
            provider = provider_results[board]
            provider['visits'] += 1
            non_search = {'cooldown','disabled','rate limited','authentication required','not configured',
                          'mailbox unavailable','unsupported bounded search'}
            if not fetch['error'] and cached['status'] not in non_search:
                provider['responses'] += 1
            if fetch['error']:
                provider['error_count'] += 1
                provider['errors'].add(fetch['error'])
            status=cached['status'] or ('failed' if fetch['error'] else 'cache' if cached['cache_hits'] and not cached['network_requests']
                                        else 'returned results' if cached['normalized'] or cached['raw'] else 'empty response')
            if cached['http']:
                status+=f" (HTTP {cached['http']})"
            provider['states'].add(status)
            if cached['endpoint_label']:
                provider['endpoint_labels'].add(cached['endpoint_label'])
            provider['returned']+=cached['raw']
            provider['unique'].update(cached['ids'])
            provider['complete'].update(cached['full_ids'])
            provider['requests']+=cached['network_requests']
            provider['cache_hits']+=cached['cache_hits']
            provider['truncated']|=cached['truncated']
            provider['retry_at']=max(provider['retry_at'],cached['retry_at'])
            if 'retained' in cached['intake']:
                provider['intake_recorded'] = True
                provider['retained']+=cached['intake']['retained']
                for reason,count in cached['intake'].items():
                    if reason!='retained':provider['intake'][reason]=provider['intake'].get(reason,0)+count
            else:
                provider['old_retained'].update(cached['ids']&retained_ids)
            if not fetch['error']:
                snapshots.append(cached)
        unique = set().union(*(s["ids"] for s in snapshots))
        urls = set().union(*(s["urls"] for s in snapshots))
        logical = set().union(*(s["logical"] for s in snapshots))
        qualifications=[Qualification.model_validate_json(r['qualification_json']) for r in rows if r['qualification_json']]
        diagnostics=[]
        for provider in provider_results.values():
            provider['states']=sorted(provider['states']) or ['not visited']
            provider['errors']=sorted(provider['errors'])
            provider['endpoint_labels']=sorted(provider['endpoint_labels'])
            provider['relevant']=len(provider['unique'] & relevant_ids)
            provider['unique']=len(provider['unique'])
            provider['complete']=len(provider['complete'])
            provider['retained']+=len(provider.pop('old_retained'))
            diagnostics.append(provider)
        return {"discovered": len(rows), "processed": sum(bool(r["qualification_json"]) for r in rows),
                'provider_diagnostics':diagnostics,
                'market_found':len(rows),'career_relevant':sum(q.career_status=='Eligible' for q in qualifications),
                'eligibility_passed':sum(q.eligibility_status=='Eligible' for q in qualifications),
                'needs_review':sum(q.outcome=='Needs Review' for q in qualifications),
                "qualified": sum(bool(r["selected"]) for r in rows), "outcomes": outcomes,
                "source_errors": sum(bool(r["error"]) for r in fetches),
                "boards_searched": len({r['board'].split('#')[0] for r in fetches}),
                "boards_succeeded": sum(bool(provider['responses']) for provider in diagnostics),
                "raw_postings": sum(snapshot["raw"] for snapshot in snapshots),
                "normalized_postings": sum(s["normalized"] for s in snapshots), "unique_source_postings": len(unique),
                "unique_job_urls": len(urls), "unique_source_positions": len(logical), "unique_jobs_collected": len(rows),
                "skipped_unlisted": sum(s["unlisted"] for s in snapshots),
                "bounded_searches": sum(s["truncated"] for s in snapshots),
                "cache_hits": sum(s["cache_hits"] for s in snapshots),
                "network_requests": sum(s["network_requests"] for s in snapshots),
                "malformed": sum(snapshot["malformed"] for snapshot in snapshots)}

    def selection_deferrals(self, applicant_id, *, excluding_batch=None):
        """Count completed eligible observations still awaiting preparation.

        Merely selecting a job does not pursue it. With a single browser slot,
        an already-selected Reach must also age while new Strong jobs arrive.
        """
        from .qualification import automatically_eligible
        counts={}
        with self.connect() as conn:
            rows=conn.execute('''SELECT b.job_id,b.qualification_json,q.status preparation_status,a.latest_run_id FROM batch_jobs b
                JOIN discovery_batches d ON d.id=b.batch_id
                LEFT JOIN processing_queue q ON q.applicant_id=d.applicant_id AND q.job_id=b.job_id
                LEFT JOIN applications a ON a.applicant_id=d.applicant_id AND a.job_id=b.job_id
                WHERE d.applicant_id=? AND d.status IN ('COMPLETED','FAILED')
                AND (? IS NULL OR d.id<>?) AND b.qualification_json IS NOT NULL
                ORDER BY d.created_at,d.rowid''',(applicant_id,excluding_batch,excluding_batch))
            for row in rows:
                q=Qualification.model_validate_json(row['qualification_json'])
                if not automatically_eligible(q):continue
                pursued=row['latest_run_id'] or row['preparation_status'] in {'PREPARING','PREPARED'}
                counts[row['job_id']]=0 if pursued else counts.get(row['job_id'],0)+1
        return counts

    def publish_selection(self, batch_id, applicant_id, selected_ids, preparation_enabled=False, *, documents_first=False):
        self.discovery_batch(batch_id, applicant_id)
        with self.connect(transaction=True) as conn:
            from .qualification import automatically_eligible
            candidates = [(r['job_id'], Qualification.model_validate_json(r['qualification_json']))
                          for r in conn.execute('SELECT * FROM batch_jobs WHERE batch_id=? AND qualification_json IS NOT NULL', (batch_id,))]
            if not set(selected_ids) <= {key for key,value in candidates if documents_first or automatically_eligible(value)}:
                raise ValueError("Automatic selection requires current career, geography, freshness and verified-evidence gates.")
            if len(selected_ids) != len(set(selected_ids)):
                raise ValueError("Automatic selection must contain unique jobs.")
            conn.execute("UPDATE batch_jobs SET selected=0 WHERE batch_id=?", (batch_id,))
            for job_id in selected_ids:
                row = conn.execute("SELECT * FROM batch_jobs WHERE batch_id=? AND job_id=?", (batch_id, job_id)).fetchone()
                conn.execute("UPDATE batch_jobs SET selected=1 WHERE batch_id=? AND job_id=?", (batch_id, job_id))
                status = "QUEUED" if preparation_enabled else "GATED"
                reason = "Waiting for Claude to check the official posting"
                conn.execute("""INSERT INTO processing_queue(applicant_id,job_id,batch_id,observation_id,status,reason,updated_at)
                    VALUES (?,?,?,?,?,?,?) ON CONFLICT(applicant_id,job_id) DO UPDATE SET
                    batch_id=excluded.batch_id,observation_id=excluded.observation_id,
                    status=CASE WHEN processing_queue.status IN ('GATED','QUEUED') THEN excluded.status ELSE processing_queue.status END,
                    reason=CASE WHEN processing_queue.status IN ('GATED','QUEUED') THEN excluded.reason ELSE processing_queue.reason END,
                    updated_at=excluded.updated_at""", (applicant_id, job_id, batch_id, row["observation_id"], status, reason, now()))

    def queue_screened_job(self,batch_id,applicant_id,job_id,preparation_enabled=False, *, documents_first=False):
        """Release one verified result without rebuilding the whole queue."""
        from .qualification import automatically_eligible
        with self.connect(transaction=True) as conn:
            row=conn.execute('''SELECT b.* FROM batch_jobs b JOIN discovery_batches d ON d.id=b.batch_id
                WHERE b.batch_id=? AND b.job_id=? AND d.applicant_id=?''',(batch_id,job_id,applicant_id)).fetchone()
            run = self._saved_qualification_run(conn, applicant_id) if row else None
            refreshed = conn.execute('SELECT qualification_json FROM saved_qualifications WHERE revision_id=? AND observation_id=?',
                                     (run['id'], row['observation_id'])).fetchone() if run else None
            qualification = refreshed[0] if refreshed else row['qualification_json'] if row else None
            if not qualification or (not documents_first and not automatically_eligible(Qualification.model_validate_json(qualification))):
                raise ValueError('Only current qualified results may enter preparation.')
            conn.execute('UPDATE batch_jobs SET selected=1 WHERE batch_id=? AND job_id=?',(batch_id,job_id))
            status='QUEUED' if preparation_enabled else 'GATED'
            reason='Awaiting preparation' if preparation_enabled else 'Preparation is disabled in Settings.'
            conn.execute('''INSERT INTO processing_queue(applicant_id,job_id,batch_id,observation_id,status,reason,updated_at)
                VALUES (?,?,?,?,?,?,?) ON CONFLICT(applicant_id,job_id) DO UPDATE SET
                batch_id=excluded.batch_id,observation_id=excluded.observation_id,
                status=CASE WHEN processing_queue.status IN ('GATED','QUEUED') THEN excluded.status ELSE processing_queue.status END,
                reason=CASE WHEN processing_queue.status IN ('GATED','QUEUED') THEN excluded.reason ELSE processing_queue.reason END,
                updated_at=excluded.updated_at''',(applicant_id,job_id,batch_id,row['observation_id'],status,reason,now()))

    def retire_previous_selections(self, applicant_id, replacement_batch):
        """Retain historical qualifications and queue/application rows; revoke active flags."""
        self.discovery_batch(replacement_batch, applicant_id)
        with self.connect(transaction=True) as conn:
            # A new batch's immutable profile snapshot records the reconciliation
            # policy; the original rows, observations and assessments remain intact.
            conn.execute("""UPDATE batch_jobs SET selected=0 WHERE batch_id IN
                (SELECT id FROM discovery_batches WHERE applicant_id=? AND id<>?)""", (applicant_id, replacement_batch))
            conn.execute("""UPDATE processing_queue SET reason=?, updated_at=?
                WHERE applicant_id=? AND batch_id<>? AND status IN ('GATED','QUEUED')""",
                ("Removed from active automatic selection by qualification reconciliation " + replacement_batch, now(), applicant_id, replacement_batch))

    def create_application_for_job(self, applicant_id, job_id):
        identifier = str(uuid5(NAMESPACE_URL, "ai-job-engine:application:" + applicant_id + ":" + job_id))
        with self.connect(transaction=True) as conn:
            if not conn.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone():
                raise ValueError("Unknown discovered job.")
            inserted = conn.execute("INSERT OR IGNORE INTO applications VALUES (?,?,?,?,?,?,?)", (
                identifier, applicant_id, job_id, Status.DRAFT.value, None, now(), now())).rowcount
        return identifier, bool(inserted)

    def update_queue_preparation(self, applicant_id, job_id, status, reason, application_id=None):
        with self.connect(transaction=True) as conn:
            conn.execute("UPDATE processing_queue SET status=?,reason=?,application_id=COALESCE(?,application_id),updated_at=? WHERE applicant_id=? AND job_id=?",
                         (status, reason, application_id, now(), applicant_id, job_id))

    def reconcile_failed_queue_preparation(self, applicant_id, job_id, batch_id, observation_id, application_id, run_id):
        """Link a stale queue row to its already-finished failure without starting a run."""
        with self.connect(transaction=True) as conn:
            terminal = conn.execute('''SELECT r.finished_at FROM applications a JOIN runs r ON r.application_id=a.id
                AND r.id=a.latest_run_id WHERE a.id=? AND a.applicant_id=? AND a.job_id=? AND a.status='FAILED'
                AND r.id=? AND r.status='FAILED' AND r.finished_at IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM runs active WHERE active.application_id=a.id AND active.status='RUNNING')
                AND NOT EXISTS (SELECT 1 FROM employer_sessions e WHERE e.application_id=a.id AND e.state<>'CLOSED')''',
                (application_id, applicant_id, job_id, run_id)).fetchone()
            if (not terminal or self._submission_conflict(conn, application_id)
                    or self._report_for(conn, applicant_id, job_id)
                    or conn.execute('SELECT 1 FROM confirmed_submissions WHERE application_id=?', (application_id,)).fetchone()):
                raise ValueError('The application does not have an eligible finished failure to reconcile.')
            changed = conn.execute('''UPDATE processing_queue SET status='FAILED', application_id=?, reason=?, updated_at=?
                WHERE applicant_id=? AND job_id=? AND batch_id=? AND observation_id=? AND status='PREPARING'
                AND (application_id IS NULL OR application_id=?)''',
                (application_id, 'Reconciled from the existing finished failed run', now(), applicant_id,
                 job_id, batch_id, observation_id, application_id))
            if changed.rowcount != 1:
                raise ValueError('The stale queue entry changed. Refresh before reconciling.')
