"""Sanitized V3 lifecycle and migration tests plus fixture checkpoint coverage."""
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import json
import os
import sqlite3

from aje_v3.config import Workspace
from aje_v3.dashboard_lifecycle import CLOSE_GRACE, DashboardPresence
from aje_v3.database import Database, DISCOVERY_SCHEMA, SCHEMA
from aje_v3.models import Profile
from aje_v3.runtime import Demo, OWNER
from aje_v3.workflow import Engine
from aje_v3.workflow_owner import WorkspaceBusy, workflow_owner


class MigrationTests(TestCase):
    def setUp(self):
        self.workspace = Workspace(Path(self.enterContext(TemporaryDirectory())))
        self.workspace.initialize()
        self.profile = Profile(id=OWNER, name="Example Applicant")
        with closing(sqlite3.connect(self.workspace.database)) as conn, conn:
            conn.executescript(SCHEMA)
            conn.execute("CREATE TABLE environment(name TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO environment VALUES ('dev')")
            conn.execute("INSERT INTO applicants VALUES (?,?,?,?,?)",
                         (self.profile.id, self.profile.name, self.profile.model_dump_json(), None, "2026-01-01"))
            conn.execute("PRAGMA user_version=1")

    def test_schema1_migrates_without_losing_profiles_and_creates_rollback_copy(self):
        migrated = Engine(self.workspace)
        self.assertEqual(migrated.db.profile(self.profile.id).name, self.profile.name)
        with migrated.db.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 9)
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        backups = list(self.workspace.root.glob("*.schema1-*.backup"))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT name FROM applicants").fetchone()[0], self.profile.name)
        migrated.db.initialize()
        self.assertEqual(len(list(self.workspace.root.glob("*.schema1-*.backup"))), 1)

    def test_failed_migration_rolls_back_schema_changes(self):
        with patch("aje_v3.database.DISCOVERY_SCHEMA", DISCOVERY_SCHEMA + "THIS IS INVALID SQL;"):
            with self.assertRaises(sqlite3.OperationalError):
                Database(self.workspace.database, "dev").initialize()
        with closing(sqlite3.connect(self.workspace.database)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='job_sources'").fetchone())
            self.assertEqual(conn.execute("SELECT name FROM applicants").fetchone()[0], self.profile.name)


class DashboardLifecycleTests(TestCase):
    def test_last_stream_disconnect_refresh_and_multiple_tabs(self):
        time_at = 0
        tracker = DashboardPresence(clock=lambda: time_at)
        grant = tracker.grant()
        self.assertTrue(tracker.redeem(grant))
        self.assertFalse(tracker.redeem(grant))
        with tracker.tab():
            with tracker.tab():
                time_at += 8
                self.assertFalse(tracker.expired())
            time_at += 8
            self.assertFalse(tracker.expired())
        time_at += 8
        self.assertFalse(tracker.expired())
        with tracker.tab():
            time_at += 8
            self.assertFalse(tracker.expired())
        for _ in range(CLOSE_GRACE):
            self.assertFalse(tracker.expired())
            time_at += 1
        self.assertTrue(tracker.expired())

    def test_one_use_launch_and_origin_guards(self):
        with Demo() as demo:
            server = demo.dashboard

            def request(path, data=None, origin=None, token=None):
                with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as conn:
                    headers = {"Content-Type": "application/json"}
                    if origin:
                        headers["Origin"] = origin
                    if token:
                        headers["Authorization"] = "Bearer " + token
                    conn.request("GET" if data is None else "POST", path,
                                 None if data is None else json.dumps(data), headers)
                    reply = conn.getresponse()
                    return reply.status, json.loads(reply.read())

            grant = parse_qs(urlsplit(server.launch_url).fragment)["launch"][0]
            self.assertEqual(request("/api/state")[0], 401)
            self.assertEqual(request("/api/launch", {"grant": grant}, "https://elsewhere.invalid")[0], 403)
            self.assertEqual(request("/api/launch", {"grant": grant}, server.origin), (200, {"session": server.token}))
            self.assertEqual(request("/api/launch", {"grant": grant}, server.origin)[0], 403)
            self.assertEqual(request("/api/settings/gmail/connect", {}, server.origin, server.token)[0], 403)
            self.assertEqual(request("/api/add-job", {}, server.origin, server.token)[0], 403)
            self.assertEqual(request("/api/stop-server", {}, server.origin, server.token)[0], 200)
            self.assertTrue(demo.workflow.stopping)

    def test_reclaims_retained_lock_file_after_owner_exits(self):
        workspace = Workspace(Path(self.enterContext(TemporaryDirectory())))
        with workflow_owner(workspace):
            with self.assertRaises(WorkspaceBusy), workflow_owner(workspace):
                self.fail("A second worker acquired ownership")
        self.assertTrue(workspace.path("interactive-owner.lock").is_file())
        with workflow_owner(workspace):
            pass


class CheckpointTests(TestCase):
    def test_interrupted_discovery_releases_lease_and_resumes_original_batch(self):
        with Demo() as demo:
            engine, owner = demo.engine, demo.owner
            batch = engine.start_discovery(owner, source=demo.sources)
            interrupted = False

            def progress(event):
                nonlocal interrupted
                if getattr(event, "step", "") == "qualification":
                    interrupted = True

            engine.run_discovery(batch, owner, source=demo.sources, progress=progress, suspend=lambda: interrupted)
            parked = engine.db.discovery_batch(batch, owner)
            self.assertEqual(parked["status"], "PAUSED")
            self.assertIsNone(parked["owner"])
            prior = {row["job_id"] for row in engine.db.discovery_rows(batch, owner)}
            self.assertTrue(prior)
            engine.run_discovery(batch, owner, source=demo.sources)
            self.assertEqual(engine.db.discovery_batch(batch, owner)["status"], "COMPLETED")
            result = {row["job_id"] for row in engine.db.discovery_rows(batch, owner)}
            self.assertTrue(prior.issubset(result))
            self.assertEqual(len(result), 7)
            self.assertTrue(engine.db.alert_processed(owner, "fixture-alert-1"))


@skipUnless(os.name == "nt", "process-census recovery is Windows-specific")
class InterruptedQueueTests(TestCase):
    def test_interrupted_document_worker_is_recovered_on_same_job_and_run_scope(self):
        with Demo() as demo:
            engine, owner, db = demo.engine, demo.owner, demo.engine.db
            batch = engine.start_discovery(owner, source=demo.sources)
            engine.run_discovery(batch, owner, source=demo.sources)
            row = next(i for i in db.discovery_rows(batch, owner)
                       if json.loads(i["payload_json"])["company"] == "Alder Metric Works")
            job = row["job_id"]
            db.queue_screened_job(batch, owner, job, True, documents_first=True)
            app, _ = db.create_application_for_job(owner, job)
            revision = db.active_evidence(owner)["id"]
            interrupted = db.start_run(app, owner, revision, {
                "source_observation_id": row["observation_id"],
                "preparation_context": {"documents_first": True, "discovery_batch_id": batch},
                "document_worker": {"pid": 12345, "creation": 99},
            })
            db.update_queue_preparation(owner, job, "PREPARING", "Fixture interrupted", app)
            # Reuse the recovery path with an authored process census.
            with patch("aje_v3.existing_window.windows_processes", return_value={54321: (0, "python.exe")}):
                engine.recover_interrupted_documents(owner)
            self.assertEqual(db.run(interrupted, owner)["status"], "FAILED")
            self.assertEqual(db.discovery_row(batch, owner, job)["queue_status"], "FAILED")
            result = engine.retry_failed_preparation(owner, app, interrupted)
            self.assertEqual(result["id"], app)
            self.assertEqual(result["job_id"], job)
            self.assertEqual(result["status"], "READY")
            self.assertNotEqual(result["latest_run_id"], interrupted)
            self.assertEqual(db.run(interrupted, owner)["status"], "FAILED")
