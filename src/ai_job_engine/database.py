"""V3 SQLite contracts and transactions with a fresh fixture-only schema."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from uuid import NAMESPACE_URL, uuid4, uuid5

from .models import DiscoveredJob, Profile, Qualification, Status, TRANSITIONS


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value: str | bytes):
    return hashlib.sha256(value.encode("utf-8") if isinstance(value, str) else value).hexdigest()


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


class Database:
    def __init__(self, path: Path, *, read_only=False):
        self.path = Path(path)
        self.read_only = read_only

    def initialize(self):
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
        with self.connect(transaction=True) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == 1:
                marker = conn.execute("SELECT name FROM environment").fetchone()
                if marker is None or marker["name"] != "fixture":
                    raise ValueError("This database is outside the fixture environment.")
                return
            if version or conn.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                raise ValueError("The fixture database must be empty or initialized by the portfolio demo.")
            for statement in (SCHEMA + DISCOVERY_SCHEMA + IDENTITY_SCHEMA).split(";"):
                if statement.strip():
                    conn.execute(statement)
            conn.execute("CREATE TABLE environment (name TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO environment VALUES ('fixture')")
            conn.execute("PRAGMA user_version=1")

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
        return profile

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

    def save_discovery_fetch(self, batch_id, board, result=None, error=None):
        with self.connect(transaction=True) as conn:
            conn.execute("INSERT OR REPLACE INTO discovery_fetches VALUES (?,?,?,?,?)", (batch_id, board, result, error, now()))

    def save_qualification(self, batch_id, job_id, qualification):
        with self.connect(transaction=True) as conn:
            conn.execute("UPDATE batch_jobs SET qualification_json=? WHERE batch_id=? AND job_id=? AND qualification_json IS NULL",
                         (qualification.model_dump_json(), batch_id, job_id))

    def qualification_result(self, batch_id, job_id):
        with self.connect() as conn:
            row = conn.execute("SELECT qualification_json FROM batch_jobs WHERE batch_id=? AND job_id=?", (batch_id, job_id)).fetchone()
        return Qualification.model_validate_json(row[0]) if row and row[0] else None

    def application(self, app_id, applicant_id):
        with self.connect() as conn:
            row = conn.execute("""SELECT a.*, j.company, j.title, j.description, j.url FROM applications a
                JOIN jobs j ON j.id=a.job_id WHERE a.id=? AND a.applicant_id=?""", (app_id, applicant_id)).fetchone()
        if row is None:
            raise ValueError("Application does not belong to this applicant.")
        return dict(row)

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

    def fail(self, app_id, run_id, error):
        with self.connect(transaction=True) as conn:
            row = conn.execute("SELECT status FROM runs WHERE id=? AND application_id=?", (run_id, app_id)).fetchone()
            if row and row[0] == "RUNNING":
                self.transition(conn, app_id, Status.FAILED)
                conn.execute("UPDATE runs SET status='FAILED',error=?,finished_at=? WHERE id=?", (error, now(), run_id))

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

    def approve(self, app_id, applicant_id, reviewer, expected_run_id):
        if not reviewer.strip():
            raise ValueError("Reviewer name is required.")
        with self.connect(transaction=True) as conn:
            app = conn.execute("SELECT * FROM applications WHERE id=? AND applicant_id=?", (app_id, applicant_id)).fetchone()
            if not app or app["latest_run_id"] != expected_run_id:
                raise ValueError("Application changed during review. Review its latest run.")
            self.transition(conn, app_id, Status.READY)
            conn.execute("UPDATE runs SET reviewed_by=?,reviewed_at=? WHERE id=?", (reviewer, now(), app["latest_run_id"]))

    def ingest_discovered(self, batch_id, applicant_id, job: DiscoveredJob, *, prefer=None):
        from .discovery import identity_aliases, identity_key
        self.discovery_batch(batch_id, applicant_id)
        key = digest(identity_key(job.source, job.board, job.job_url, job.requisition_id))
        candidate_id = str(uuid5(NAMESPACE_URL, "ai-job-engine:job:" + key))
        payload = job.model_dump(mode="json")
        if job.source not in {"ashby", "greenhouse", "lever"}:
            raise ValueError("This snapshot supports fixture posting shapes only.")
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

    def bind_application(self, applicant_id, batch_id, job_id):
        """Persist a local draft for the exact applicant and selected fixture observation."""
        app_id = str(uuid5(NAMESPACE_URL, "ai-job-engine:application:" + applicant_id + ":" + job_id))
        with self.connect(transaction=True) as conn:
            row = conn.execute("""SELECT 1 FROM batch_jobs b
                JOIN discovery_batches d ON d.id=b.batch_id
                WHERE b.batch_id=? AND b.job_id=? AND d.applicant_id=?""",
                (batch_id, job_id, applicant_id)).fetchone()
            if not row:
                raise ValueError("Applicant does not own this batch observation.")
            conn.execute("INSERT OR IGNORE INTO applications VALUES (?,?,?,?,?,?,?)",
                         (app_id, applicant_id, job_id, Status.DRAFT.value, None, now(), now()))
        return app_id

    def start_run(self, app_id, applicant_id, revision_id, configuration, *, profile_snapshot=None):
        run_id = str(uuid4())
        with self.connect(transaction=True) as conn:
            app = conn.execute("SELECT * FROM applications WHERE id=? AND applicant_id=?", (app_id, applicant_id)).fetchone()
            if not app:
                raise ValueError("Application ownership mismatch.")
            if app["status"] != Status.DRAFT.value:
                raise ValueError("This draft already has a preparation run.")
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
