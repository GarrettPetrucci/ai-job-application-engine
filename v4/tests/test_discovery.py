"""Deterministic ATS, migration, qualification and durable-control tests. No live requests."""
from datetime import datetime, timedelta, timezone
from contextlib import closing
import io
import json
from pathlib import Path
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from uuid import NAMESPACE_URL, uuid5

from ai_job_engine.config import Workspace, example_search
from ai_job_engine.database import Database, SCHEMA
from ai_job_engine.discovery import (AshbySource, DiscoveryError, FetchResult, GreenhouseSource, LeverSource,
                                    PublicJobSources, canonical_url, normalize_posting, normalize_greenhouse, normalize_lever)
from ai_job_engine.evidence import import_bank, load_facts, parse_bank
from ai_job_engine.models import DiscoveredJob, Education, Qualification, SearchPreferences, SourceSpec
from ai_job_engine.qualification import evaluate, evidence_skills, requirement_lines, select_batch
from ai_job_engine.workflow import Engine
from test_engine import BANK, profile
import test_engine as fixtures


NOW = datetime(2026, 11, 8, 17, tzinfo=timezone.utc)
DESCRIPTION = "Responsibilities\nBuild reliable SQL data pipelines and automate data ingestion.\nQualifications\nExperience with SQL and Excel.\nKnowledge of data quality checks.\nBenefits\nPermanent full-time employment."


def posting(index=1, **updates):
    identifier = str(uuid5(NAMESPACE_URL, "synthetic-posting:" + str(index)))
    result = {"id": identifier, "title": "Data Engineer", "location": "New York, NY",
              "employmentType": "FullTime", "workplaceType": "Hybrid", "isRemote": True,
              "isListed": True, "publishedAt": (NOW - timedelta(days=3)).isoformat(),
              "descriptionPlain": DESCRIPTION, "address": {"postalAddress": {"addressCountry": "USA"}},
              "jobUrl": "https://jobs.ashbyhq.com/example/" + identifier,
              "applyUrl": "https://jobs.ashbyhq.com/example/" + identifier + "/apply"}
    result.update(updates)
    return result


def job(index=1, **updates):
    item = normalize_posting(posting(index, **updates), SourceSpec(board="example", company="Example Company"), NOW)
    # These qualification fixtures have independently verified original dates;
    # Ashby's last-published timestamp alone is tested separately as insufficient.
    return item.model_copy(update={"original_posted_at": item.published_at, "original_posting_evidence": "Fixture verified original date" if item.published_at else ""})


def preferences(**updates):
    values = {"career_focus": "engineering_transition", "target_titles": ["data engineer", "analytics engineer", "ai engineer"],
              "location_priorities": [["NYC"], ["Washington DC", "Chicago", "Denver"], ["Austin"]],
              "include_us_remote": True, "sources": [{"board": "example", "company": "Example Company"}]}
    values.update(updates)
    return SearchPreferences(**values)


class FakeSource:
    is_live = False

    def __init__(self, jobs=None, failures=()):
        self.jobs = jobs if jobs is not None else [job()]
        self.failures, self.calls = set(failures), []

    def fetch(self, specification):
        self.calls.append(specification.board)
        if specification.board in self.failures:
            raise DiscoveryError("Synthetic source unavailable")
        return FetchResult(jobs=self.jobs, raw_count=len(self.jobs), endpoint="https://api.ashbyhq.com/posting-api/job-board/" + specification.board)


class SourceTests(unittest.TestCase):
    def test_public_get_normalizes_real_api_shape_without_private_data(self):
        calls = []
        def transport(request, timeout):
            calls.append(request)
            return io.BytesIO(json.dumps({"apiVersion": "1", "jobs": [posting()]}).encode())
        result = AshbySource(transport=transport, clock=lambda: NOW, is_live=False).fetch(SourceSpec(board="example", company="Example Company"))
        self.assertEqual(calls[0].get_method(), "GET")
        self.assertIsNone(calls[0].data)
        self.assertFalse(calls[0].has_header("Authorization"))
        self.assertEqual(result.jobs[0].workplace, "Hybrid")
        self.assertEqual(result.jobs[0].employment_type, "FullTime")
        self.assertEqual(result.jobs[0].published_at, NOW - timedelta(days=3))

    def test_missing_date_is_unknown_not_fetch_date(self):
        result = job(publishedAt=None)
        self.assertIsNone(result.published_at)
        self.assertIn("not supplied", result.warnings[0])

    def test_bad_dates_and_isremote_do_not_invent_metadata(self):
        result = job(publishedAt="not a date", workplaceType=None, isRemote=True)
        self.assertIsNone(result.published_at)
        self.assertEqual(result.workplace, "Unknown")

    def test_html_is_converted_to_text_without_scripts(self):
        result = job(descriptionPlain=None, descriptionHtml="<h2>Qualifications</h2><ul><li>Experience with SQL and Excel.</li></ul><script>bad-code</script>")
        self.assertIn("Qualifications\nExperience with SQL", result.description)
        self.assertNotIn("bad-code", result.description)

    def test_unlisted_and_malformed_records_are_reported_not_fabricated(self):
        def transport(*args, **kwargs):
            return io.BytesIO(json.dumps({"jobs": [posting(), posting(2, isListed=False), {"title": "broken"}]}).encode())
        result = AshbySource(transport=transport, clock=lambda: NOW, is_live=False).fetch(SourceSpec(board="example", company="Example"))
        self.assertEqual(len(result.jobs), 1)
        self.assertEqual(result.skipped_unlisted, 1)
        self.assertEqual(result.malformed, 1)

    def test_bounded_failures_have_no_synthetic_fallback(self):
        calls = []
        def offline(*args, **kwargs):
            calls.append(1)
            raise URLError("offline")
        with self.assertRaises(DiscoveryError):
            AshbySource(transport=offline, sleep=lambda _: None, is_live=False).fetch(SourceSpec(board="example", company="Example"))
        self.assertEqual(len(calls), 2)

    def test_invalid_board_and_nonhttps_urls_are_rejected(self):
        with self.assertRaises(ValueError):
            SourceSpec(board="../../private", company="Example")
        with self.assertRaises(ValueError):
            job(applyUrl="javascript:alert(1)")
        self.assertEqual(canonical_url("https://jobs.ashbyhq.com/example/id/apply?utm_source=x#fragment"),
                         "https://jobs.ashbyhq.com/example/id")


class QualificationTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp

    def assess(self, item=None, **kwargs):
        _, facts = load_facts(self.engine.workspace, self.engine.db, self.profile.id)
        return evaluate(item or job(), self.profile, facts, preferences(), clock=lambda: NOW, **kwargs)

    def test_directly_supported_requirements_can_be_confident(self):
        result = self.assess()
        self.assertEqual(result.outcome, "Confident")
        self.assertIn("SQL", result.matched_skills)
        self.assertTrue(result.requirements[0].fact_ids)

    def test_aws_and_spark_are_missing_not_inferred_from_sql(self):
        result = self.assess(job(descriptionPlain="Build reliable data pipelines.\nQualifications\nExperience with SQL, Excel and data quality.\nExperience with AWS and Spark is required."))
        self.assertEqual(result.outcome, "Reach")
        self.assertIn("AWS", result.missing_skills)
        self.assertIn("Spark", result.missing_skills)
        self.assertNotIn("AWS", result.matched_skills)

    def test_contracts_and_non_us_locations_are_rejected(self):
        for item in (job(employmentType="Contract"), job(title="Data Engineer (Contract-to-hire)"),
                     job(location="London", address={"postalAddress": {"addressCountry": "GBR"}})):
            self.assertEqual(self.assess(item).outcome, "Rejected")

    def test_us_remote_and_unknown_remote_are_distinct(self):
        self.assertEqual(self.assess(job(location="Remote, US", workplaceType="Remote")).outcome, "Confident")
        result = self.assess(job(location="Remote", workplaceType="Remote", address={}))
        self.assertEqual(result.outcome, "Needs Review")

    def test_unknown_employment_and_education_are_not_invented(self):
        self.assertEqual(self.assess(job(employmentType=None)).outcome, "Confident")
        result = self.assess(job(descriptionPlain=DESCRIPTION.replace("Benefits", "Bachelor's degree required.\nBenefits")))
        self.assertLess(result.score, self.assess(job()).score)
        self.assertTrue(any("education" in reason for reason in result.reasons))
        self.assertFalse(result.unverified)

    def test_missing_dates_and_older_dates_do_not_block_selection(self):
        unknown = self.assess(job(publishedAt=None))
        old = self.assess(job(publishedAt=(NOW - timedelta(days=50)).isoformat()))
        self.assertIsNone(unknown.age_days)
        self.assertEqual(unknown.freshness, "Original date unverified")
        self.assertEqual(old.freshness, "Older posting")
        self.assertEqual(old.outcome, "Confident")
        self.assertEqual(set(select_batch([("old", old), ("unknown", unknown)])), {"old","unknown"})

    def test_planned_and_ongoing_work_do_not_establish_completed_skills(self):
        _, facts = load_facts(self.engine.workspace, self.engine.db, self.profile.id)
        planned = [f.model_copy(update={"status": "planned"}) for f in facts]
        completed, ongoing = evidence_skills(planned)
        self.assertEqual(completed, {})
        self.assertEqual(ongoing, {})
        result = evaluate(job(), self.profile, planned, preferences(), clock=lambda: NOW)
        self.assertNotEqual(result.outcome, "Confident")
        in_progress = [f.model_copy(update={"status": "in_progress"}) for f in facts]
        completed, ongoing = evidence_skills(in_progress)
        self.assertEqual(completed, {})
        self.assertIn("SQL", ongoing)

    def test_salary_does_not_change_qualification(self):
        self.assertEqual(self.assess(job(compensation={"compensationTierSummary": "$1 - $2"})).outcome,
                         self.assess(job(compensation={"compensationTierSummary": "$900K"})).outcome)

    def test_batch_limits_mix_unique_ids_and_no_padding(self):
        strong = Qualification(outcome="Target", score=80, reasons=["fixture"], age_days=2, freshness="Recent", career_status="Eligible", geography_status="Eligible", eligibility_status="Eligible")
        reach = Qualification(outcome="Reach", score=60, reasons=["fixture"], age_days=2, freshness="Recent", career_status="Eligible", geography_status="Eligible", eligibility_status="Eligible")
        candidates = [("good" + str(i), strong) for i in range(35)] + [("reach" + str(i), reach) for i in range(30)]
        selected = select_batch(candidates + candidates, 50)
        self.assertEqual(len(selected), 50)
        self.assertEqual(sum(v.startswith("reach") for v in selected), 15)
        self.assertEqual(len(selected), len(set(selected)))
        self.assertEqual(select_batch([("reach", reach)]), ['reach'])
        self.assertEqual(len(select_batch(candidates[:2] + [("reach", reach)])), 3)
        self.assertEqual(len(select_batch(candidates, 51)),51)
        with self.assertRaises(ValueError):select_batch(candidates, 0)

    def test_recent_equal_matches_rank_before_stale(self):
        recent = Qualification(outcome="Target", score=80, reasons=["fixture"], age_days=2, freshness="Recent", career_status="Eligible", geography_status="Eligible", eligibility_status="Eligible")
        stale = recent.model_copy(update={"age_days": 60})
        self.assertEqual(select_batch([("old", stale), ("recent", recent)], 1), ["recent"])

    def test_real_source_heading_variants_preserve_skills_and_stop_at_perks(self):
        text = "Build reliable data pipelines.\nWhat skills and experiences will help you?\n- Strong SQL and Excel skills\n- Data quality experience\nWHY JOIN OUR COMPANY?\n- AWS training stipend"
        lines = requirement_lines(text)
        self.assertEqual(len(lines), 2)
        result = self.assess(job(descriptionPlain=text))
        self.assertEqual(result.outcome, "Confident")
        self.assertNotIn("AWS", result.missing_skills)

    def test_partial_recognized_skills_form_a_truthful_fit(self):
        result = self.assess(job(descriptionPlain="Build reliable data pipelines.\nQualifications\nStrong SQL skills and experience owning distributed production systems."))
        self.assertEqual((result.outcome, result.score), ("Reach", 49))

    def test_year_ranges_use_lower_bound_without_inventing_tool_tenure(self):
        dated = self.profile.model_copy(update={"roles": [self.profile.roles[0].model_copy(update={"dates": "Jan 2023 to Present"})]})
        _, facts = load_facts(self.engine.workspace, self.engine.db, self.profile.id)
        description = DESCRIPTION.replace("Benefits", "3-5 years in analytics or a similar technical role.\nBenefits")
        result = evaluate(job(descriptionPlain=description), dated, facts, preferences(), clock=lambda: NOW)
        self.assertEqual(result.outcome, "Confident")
        self.assertEqual(result.unverified, [])
        specific = evaluate(job(descriptionPlain=description.replace("in analytics", "with SQL")), dated, facts, preferences(), clock=lambda: NOW)
        self.assertEqual(specific.outcome, "Target")
        self.assertTrue(any('Role-specific years' in reason for reason in specific.reasons))

    def test_explicit_living_bank_status_is_preserved_by_parser(self):
        for marker, expected in (("Planned", "planned"), ("In progress", "in_progress")):
            bank = BANK.replace("### What I Built", "### Status\n- " + marker + "\n### What I Built")
            facts = parse_bank(bank, self.profile, "fixture-revision")
            self.assertTrue(all(f.status == expected for f in facts))
            self.assertEqual(evidence_skills(facts)[0], {})


def fixed_workflow_setup(self):
    fixtures.EngineTests.setUp(self)
    # These stored postings have fixed original dates. Wall-clock aging must
    # not make queue/preparation tests start failing as real days pass.
    fixed = patch('ai_job_engine.workflow.evaluate',
                  side_effect=lambda *args, **kwargs: evaluate(*args, **{**kwargs, 'clock': lambda: NOW}))
    fixed.start()
    self.addCleanup(fixed.stop)


class DiscoveryWorkflowTests(unittest.TestCase):
    setUp = fixed_workflow_setup

    def configured(self, source=None, **updates):
        self.engine.set_search_preferences(self.profile.id, preferences(**updates))
        source = source or FakeSource()
        batch = self.engine.start_discovery(self.profile.id, source=source)
        return batch, source

    def test_pipeline_populates_persistent_dashboard_and_gated_queue(self):
        batch, source = self.configured()
        summary = self.engine.run_discovery(batch, self.profile.id, source=source)
        self.assertEqual((summary["discovered"], summary["processed"], summary["qualified"]), (1, 1, 1))
        row = self.engine.db.discovery_rows(batch, self.profile.id)[0]
        self.assertEqual(row["queue_status"], "GATED")
        self.assertIsNone(row["preparation_status"])
        self.assertEqual(row["submission_status"], "NOT_ATTEMPTED")
        with self.assertRaisesRegex(ValueError, "gated"):
            self.engine.prepare_discovered(batch, self.profile.id, row["job_id"])
        self.assertEqual(self.engine.db.history(self.profile.id), [])

    def test_discovered_job_handoff_uses_existing_preparation_without_reentry(self):
        from ai_job_engine.providers import DemoWriter
        batch, source = self.configured()
        self.engine.run_discovery(batch, self.profile.id, source=source)
        row = self.engine.db.discovery_rows(batch, self.profile.id)[0]
        result = self.engine.prepare_discovered(batch, self.profile.id, row["job_id"], writer=DemoWriter())
        self.assertEqual(result["job_id"], row["job_id"])
        self.assertEqual(result["status"], "NEEDS_REVIEW")
        self.assertEqual(self.engine.db.discovery_rows(batch, self.profile.id)[0]["queue_status"], "PREPARED")

    def test_source_id_and_url_dedup_preserve_original_job_snapshots(self):
        original = job()
        batch, source = self.configured(FakeSource([original, original]))
        self.engine.run_discovery(batch, self.profile.id, source=source)
        changed = original.model_copy(update={"description": DESCRIPTION + "\nAdditional SQL responsibility."})
        next_batch = self.engine.start_discovery(self.profile.id, source=source)
        self.engine.run_discovery(next_batch, self.profile.id, source=FakeSource([changed]))
        with self.engine.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM job_observations").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT description FROM jobs").fetchone()[0], DESCRIPTION)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM processing_queue").fetchone()[0], 1)

    def test_processing_queue_survives_an_empty_later_batch(self):
        batch, source = self.configured()
        self.engine.run_discovery(batch, self.profile.id, source=source)
        queued = self.engine.db.processing_rows(self.profile.id)
        later = self.engine.start_discovery(self.profile.id, source=source)
        self.engine.run_discovery(later, self.profile.id, source=FakeSource([]))
        self.assertEqual(self.engine.db.discovery_rows(later, self.profile.id), [])
        self.assertEqual(self.engine.db.processing_rows(self.profile.id), queued)
        other = profile("Other Applicant", "9ddf80e2-445e-46db-b757-a14ca3cff444")
        bank = self.home / "other-bank.md"
        bank.write_text(BANK.replace("Example Applicant", "Other Applicant"), encoding="utf-8")
        import_bank(self.engine.workspace, self.engine.db, other, bank, "Fixture approval")
        self.assertEqual(self.engine.db.processing_rows(other.id), [])

    def test_failed_board_recovery_reuses_successful_fetches(self):
        specs = [{"board": "example", "company": "One"}, {"board": "second", "company": "Two"}]
        batch, source = self.configured(FakeSource(failures={"second"}), sources=specs)
        first = self.engine.run_discovery(batch, self.profile.id, source=source)
        self.assertEqual(first["source_errors"], 1)
        self.assertEqual(self.engine.db.discovery_batch(batch, self.profile.id)["status"], "FAILED")
        recovery = FakeSource([job(2)])
        self.engine.run_discovery(batch, self.profile.id, source=recovery)
        self.assertEqual(recovery.calls, ["second"])
        self.assertEqual(self.engine.db.discovery_summary(batch, self.profile.id)["processed"], 2)

    def test_old_owner_lease_blocks_duplicate_worker_then_allows_recovery(self):
        batch, source = self.configured()
        self.engine.db.claim_discovery(batch, self.profile.id, "interrupted-process")
        with self.assertRaisesRegex(ValueError, "owns"):
            self.engine.run_discovery(batch, self.profile.id, source=source)
        with self.engine.db.connect(transaction=True) as conn:
            conn.execute("UPDATE discovery_batches SET lease_until=0 WHERE id=?", (batch,))
        recovered = Engine(Workspace(self.home, "dev"))
        self.assertEqual(recovered.run_discovery(batch, self.profile.id, source=source)["processed"], 1)

    def test_pause_resume_and_stop_are_cooperative_and_persistent(self):
        started, release = threading.Event(), threading.Event()
        class Slow(FakeSource):
            def fetch(inner, specification):
                started.set()
                release.wait(3)
                return super().fetch(specification)
        batch, source = self.configured(Slow())
        errors = []
        def run():
            try:
                self.engine.run_discovery(batch, self.profile.id, source=source)
            except Exception as error:
                errors.append(error)
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        try:
            self.assertTrue(started.wait(2))
            self.engine.control_discovery(batch, self.profile.id, "pause")
            release.set()
            time.sleep(0.15)
            self.assertEqual(self.engine.db.discovery_batch(batch, self.profile.id)["status"], "PAUSED")
            self.assertEqual(self.engine.db.discovery_summary(batch, self.profile.id)["processed"], 0)
            self.engine.control_discovery(batch, self.profile.id, "resume")
            worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(self.engine.db.discovery_batch(batch, self.profile.id)["status"], "COMPLETED")
        finally:
            release.set()
            if worker.is_alive():
                self.engine.control_discovery(batch, self.profile.id, "stop")
                worker.join(3)
        next_batch, next_source = self.configured()
        self.engine.control_discovery(next_batch, self.profile.id, "stop")
        self.assertEqual(self.engine.db.discovery_batch(next_batch, self.profile.id)["status"], "STOPPED")

    def test_new_applicants_get_no_primary_preferences_and_batches_are_isolated(self):
        self.assertEqual(profile().search_preferences.target_titles, [])
        with self.assertRaisesRegex(ValueError, "Configure"):
            self.engine.start_discovery(self.profile.id, source=FakeSource())
        batch, _ = self.configured()
        with self.assertRaises(ValueError):
            self.engine.db.discovery_batch(batch, "different-applicant")
        self.assertEqual(example_search().max_qualified, 50)

    def test_stop_during_source_request_preserves_fetch_without_processing(self):
        class StopDuringFetch(FakeSource):
            def fetch(inner, specification):
                self.engine.control_discovery(batch, self.profile.id, "stop")
                return super().fetch(specification)
        batch, source = self.configured(StopDuringFetch())
        summary = self.engine.run_discovery(batch, self.profile.id, source=source)
        self.assertEqual(summary["processed"], 0)
        self.assertEqual(self.engine.db.discovery_batch(batch, self.profile.id)["status"], "STOPPED")
        self.assertIsNotNone(self.engine.db.discovery_fetch(batch, "example")["result_json"])

    def test_late_stop_cannot_be_overwritten_by_completion(self):
        batch, _ = self.configured()
        self.engine.db.claim_discovery(batch, self.profile.id, "fixture-owner")
        self.engine.control_discovery(batch, self.profile.id, "stop")
        self.engine.db.finish_discovery(batch, "fixture-owner", "COMPLETED")
        self.assertEqual(self.engine.db.discovery_batch(batch, self.profile.id)["status"], "STOPPED")

    def test_failed_search_cannot_resume_while_another_batch_is_active(self):
        failed, source = self.configured(FakeSource(failures={"example"}))
        self.engine.run_discovery(failed, self.profile.id, source=source)
        active, _ = self.configured()
        with self.assertRaisesRegex(ValueError, "Another search"):
            self.engine.run_discovery(failed, self.profile.id, source=FakeSource())
        self.assertEqual(self.engine.db.discovery_batch(active, self.profile.id)["status"], "RUNNING")

    def test_existing_failed_preparation_never_counts_as_prepared(self):
        from ai_job_engine.providers import DemoWriter
        batch, source = self.configured()
        self.engine.run_discovery(batch, self.profile.id, source=source)
        row = self.engine.db.discovery_rows(batch, self.profile.id)[0]
        writer = DemoWriter()
        with patch.object(writer, "write", side_effect=RuntimeError("Fixture provider failed")):
            with self.assertRaises(RuntimeError):
                self.engine.prepare_discovered(batch, self.profile.id, row["job_id"], writer=writer)
        result = self.engine.prepare_discovered(batch, self.profile.id, row["job_id"], writer=DemoWriter())
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(self.engine.db.discovery_rows(batch, self.profile.id)[0]["queue_status"], "FAILED")

    def test_living_bank_revisions_preserve_historical_qualification(self):
        batch, source = self.configured()
        self.engine.run_discovery(batch, self.profile.id, source=source)
        before = self.engine.db.discovery_rows(batch, self.profile.id)[0]
        self.source.write_text(BANK + "- SQL documentation.\n", encoding="utf-8")
        new_revision = import_bank(self.engine.workspace, self.engine.db, self.profile, self.source, "Fixture reviewer")
        self.assertNotEqual(new_revision, self.revision)
        after = self.engine.db.discovery_rows(batch, self.profile.id)[0]
        self.assertEqual(before["qualification_json"], after["qualification_json"])
        self.assertEqual(self.engine.db.discovery_batch(batch, self.profile.id)["revision_id"], self.revision)
        with self.assertRaisesRegex(ValueError, "newer approved revision"):
            self.engine.prepare_discovered(batch, self.profile.id, before["job_id"])


class MigrationTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp

    def legacy(self):
        workspace = Workspace(self.home / "legacy", "dev")
        workspace.initialize()
        with closing(sqlite3.connect(workspace.database)) as conn, conn:
            conn.executescript(SCHEMA)
            conn.execute("CREATE TABLE environment(name TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO environment VALUES ('dev')")
            conn.execute("INSERT INTO applicants VALUES (?,?,?,?,?)", (self.profile.id, self.profile.name, self.profile.model_dump_json(), None, "2026-01-01"))
            conn.execute("PRAGMA user_version=1")
        return workspace

    def test_schema1_migrates_without_losing_profiles_and_creates_rollback_copy(self):
        workspace = self.legacy()
        migrated = Engine(workspace)
        self.assertEqual(migrated.db.profile(self.profile.id).name, self.profile.name)
        with migrated.db.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 9)
        backups = list(workspace.root.glob("*.schema1-*.backup"))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
        migrated.db.initialize()
        self.assertEqual(len(list(workspace.root.glob("*.schema1-*.backup"))), 1)

    def test_failed_migration_rolls_back_schema_changes(self):
        workspace = self.legacy()
        from ai_job_engine.database import DISCOVERY_SCHEMA
        with patch("ai_job_engine.database.DISCOVERY_SCHEMA", DISCOVERY_SCHEMA + "THIS IS INVALID SQL;"):
            with self.assertRaises(sqlite3.OperationalError):
                Database(workspace.database, "dev").initialize()
        with closing(sqlite3.connect(workspace.database)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='job_sources'").fetchone())


def greenhouse_posting(identifier=1234, **updates):
    value = {"id": identifier, "internal_job_id": 900, "title": "Data Engineer",
        "absolute_url": f"https://job-boards.greenhouse.io/example/jobs/{identifier}",
        "location": {"name": "New York, NY, United States"},
        "first_published": NOW.isoformat(), "updated_at": (NOW + timedelta(days=2)).isoformat(),
        "metadata": [{"name": "Employment Type", "value": "Full Time"}],
        "content": "&lt;p&gt;Build reliable SQL data pipelines.&lt;/p&gt;&lt;h2&gt;Qualifications&lt;/h2&gt;&lt;p&gt;Experience with SQL and Excel.&lt;/p&gt;&lt;p&gt;Knowledge of data quality.&lt;/p&gt;"}
    value.update(updates)
    return value


def lever_posting(index=1, **updates):
    identifier = posting(index)["id"]
    value = {"id": identifier, "text": "Data Engineer", "descriptionPlain": "Build and maintain reliable SQL reporting data pipelines.",
        "categories": {"commitment": "Full-time", "location": "Remote, USA", "allLocations": ["Remote, USA"]},
        "country": "US", "workplaceType": "remote", "createdAt": int(NOW.timestamp() * 1000),
        "lists": [{"text": "What We Require", "content": "<li>Experience with SQL and Excel.</li><li>Knowledge of data quality.</li>"}],
        "hostedUrl": f"https://jobs.lever.co/example/{identifier}",
        "applyUrl": f"https://jobs.lever.co/example/{identifier}/apply"}
    value.update(updates)
    return value


class MultiSourceTests(unittest.TestCase):
    def test_legacy_preferences_and_source_cache_keys_are_compatible(self):
        legacy = SourceSpec(board="example", company="Example")
        self.assertEqual(legacy.source, "ashby")
        self.assertEqual(legacy.cache_key, "example")
        gh = SourceSpec(source="greenhouse", board="example", company="Example")
        self.assertEqual(gh.cache_key, "greenhouse:example")
        preferences(sources=[legacy, gh]).check_ready()
        with self.assertRaises(ValueError):
            preferences(sources=[gh, gh]).check_ready()

    def test_greenhouse_decodes_html_and_preserves_first_published_separately(self):
        item = normalize_greenhouse(greenhouse_posting(), SourceSpec(source="greenhouse", board="example", company="Example"), NOW)
        self.assertIn("Qualifications\nExperience with SQL", item.description)
        self.assertNotIn("<p>", item.description)
        self.assertEqual(item.published_at, NOW)
        self.assertEqual(item.source_updated_at, NOW + timedelta(days=2))
        self.assertEqual(item.publication_basis, "First published")
        self.assertEqual(item.employment_type, "FullTime")
        self.assertEqual(item.requisition_id, "900")

    def test_greenhouse_updated_date_and_employee_benefits_do_not_invent_eligibility(self):
        item = normalize_greenhouse(greenhouse_posting(first_published=None, metadata=[],
            content="<p>Build SQL reports and data quality checks.</p><p>For our full-time employees, benefits include insurance.</p>"),
            SourceSpec(source="greenhouse", board="example", company="Example"), NOW)
        self.assertIsNone(item.published_at)
        self.assertEqual(item.employment_type, "Unknown")
        self.assertEqual(item.workplace, "Unknown")

    def test_source_supplied_greenhouse_http_url_is_preserved_without_inventing_https(self):
        raw = greenhouse_posting(absolute_url="http://example.test/careers?gh_jid=1234")
        item = normalize_greenhouse(raw, SourceSpec(source="greenhouse", board="example", company="Example"), NOW)
        self.assertEqual(item.apply_url, raw["absolute_url"])
        with self.assertRaises(ValueError):
            canonical_url(raw["absolute_url"])

    def test_greenhouse_get_excludes_prospects_and_reports_malformed_jobs(self):
        requests = []
        def transport(request, timeout):
            requests.append(request)
            return io.BytesIO(json.dumps({"jobs": [greenhouse_posting(), greenhouse_posting(2, internal_job_id=None), {"id": 4}], "meta": {"total": 3}}).encode())
        result = GreenhouseSource(transport=transport, clock=lambda: NOW, is_live=False).fetch(SourceSpec(source="greenhouse", board="example", company="Example"))
        self.assertEqual((len(result.jobs), result.skipped_unlisted, result.malformed), (1, 1, 1))
        self.assertIn("content=true", requests[0].full_url)
        self.assertEqual(requests[0].get_method(), "GET")
        self.assertIsNone(requests[0].data)
        self.assertFalse(requests[0].has_header("Authorization"))

    def test_incomplete_greenhouse_response_is_not_a_successful_board(self):
        source = GreenhouseSource(transport=lambda *a, **k: io.BytesIO(b'{"jobs": [], "meta": {"total": 10}}'), is_live=False)
        with self.assertRaisesRegex(DiscoveryError, "incomplete"):
            source.fetch(SourceSpec(source="greenhouse", board="example", company="Example"))

    def test_lever_preserves_requirements_commitment_and_creation_date_without_publication(self):
        item = normalize_lever(lever_posting(), SourceSpec(source="lever", board="example", company="Example"), NOW)
        self.assertIn("What We Require\nExperience with SQL", item.description)
        self.assertEqual(item.employment_type, "FullTime")
        self.assertEqual(item.workplace, "Remote")
        self.assertIsNone(item.published_at)
        self.assertEqual(item.source_created_at, NOW)
        self.assertEqual(item.countries, ["US"])

    def test_lever_paginates_past_one_hundred_jobs(self):
        requests = []
        def transport(request, timeout):
            requests.append(request)
            values = [lever_posting(i) for i in range(100)] if len(requests) == 1 else [lever_posting(100)]
            return io.BytesIO(json.dumps(values).encode())
        result = LeverSource(transport=transport, clock=lambda: NOW, is_live=False).fetch(SourceSpec(source="lever", board="example", company="Example"))
        self.assertEqual(len(result.jobs), 101)
        self.assertIn("skip=100", requests[1].full_url)
        self.assertTrue(all(r.get_method() == "GET" and r.data is None for r in requests))

    def test_repeated_lever_page_fails_instead_of_looping_or_claiming_complete_results(self):
        payload = json.dumps([lever_posting(i) for i in range(100)]).encode()
        source = LeverSource(transport=lambda *a, **k: io.BytesIO(payload), is_live=False)
        with self.assertRaisesRegex(DiscoveryError, "pagination repeated"):
            source.fetch(SourceSpec(source="lever", board="example", company="Example"))

    def test_paginated_source_checks_stop_and_lease_between_requests(self):
        calls, checkpoints = [], []
        def checkpoint():
            checkpoints.append(1)
            return len(checkpoints) < 2
        def transport(*args, **kwargs):
            calls.append(1)
            return io.BytesIO(json.dumps([lever_posting(i) for i in range(100)]).encode())
        source = LeverSource(transport=transport, checkpoint=checkpoint, is_live=False)
        with self.assertRaises(InterruptedError):
            source.fetch(SourceSpec(source="lever", board="example", company="Example"))
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(checkpoints), 2)

    def test_injected_multi_source_adapter_remains_labeled_test(self):
        fake = FakeSource()
        router = PublicJobSources({"greenhouse": fake})
        self.assertFalse(router.is_live)
        router.fetch(SourceSpec(source="greenhouse", board="example", company="Example"))
        self.assertEqual(fake.calls, ["example"])


class QualificationQualityTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp

    def assess(self, description=DESCRIPTION, **updates):
        _, facts = load_facts(self.engine.workspace, self.engine.db, self.profile.id)
        return evaluate(job(descriptionPlain=description, **updates), self.engine.db.profile(self.profile.id), facts, preferences(), clock=lambda: NOW)

    def test_unpunctuated_degree_bullet_is_not_mistaken_for_a_heading(self):
        description = DESCRIPTION.replace("Benefits", "Bachelor's degree in Data Science required\nBenefits")
        before = self.assess(description)
        self.assertTrue(any("education" in reason for reason in before.reasons))
        self.engine.set_education(self.profile.id, [{"degree": "Bachelor of Science in Data Science", "school": "Example University", "year": "2023", "gpa": "3.50"}])
        self.assertGreater(self.assess(description).score, before.score)

    def test_inline_preference_never_demotes_following_required_requirements(self):
        lines = requirement_lines("What We Value\nExperience with SQL; Excel experience preferred\nExperience with AWS and Spark is required\nSalary\nA generous Python training stipend")
        aws = next(priority for quote, priority in lines if "AWS" in quote)
        self.assertEqual(aws, "required")
        self.assertFalse(any("stipend" in quote for quote, _ in lines))

    def test_excel_at_a_skill_is_not_excel_software_experience(self):
        _, facts = load_facts(self.engine.workspace, self.engine.db, self.profile.id)
        result = evaluate(job(descriptionPlain="Build reliable data pipelines.\nQualifications\nStrong SQL skills and data quality experience.\nYou excel at communication."), self.profile, facts, preferences(), clock=lambda: NOW)
        self.assertNotIn("Excel", result.matched_skills)

    def test_approved_bachelors_never_establishes_masters_or_unrelated_specialty(self):
        self.engine.set_education(self.profile.id, [{"degree": "Bachelor of Science in Data Science", "school": "Example University"}])
        for required in ("Master's degree in Data Science required", "Bachelor's degree in Nursing or a related field required"):
            result = self.assess(DESCRIPTION.replace("Benefits", required + "\nBenefits"))
            self.assertLess(result.score, self.assess().score)
            self.assertTrue(any("education" in reason for reason in result.reasons))

    def test_n_of_m_tools_is_one_counted_requirement_not_all_examples_required(self):
        result = self.assess(DESCRIPTION + "\nQualifications\nProfessional experience with at least 2 of the following tools: Snowflake, dbt, Hex, PostHog.")
        self.assertEqual(result.outcome, "Reach")
        self.assertTrue({"Snowflake", "dbt", "Hex"} <= set(result.missing_skills))

    def test_explicit_equivalent_tool_uses_transferable_evidence_without_claiming_dbt(self):
        self.source.write_text(BANK + "\n## Example Analytics - Alteryx Transformations\n### What I Built\n- Built Alteryx data pipelines and transformation workflows.\n", encoding="utf-8")
        import_bank(self.engine.workspace, self.engine.db, self.profile, self.source, "Fixture reviewer")
        result = self.assess(DESCRIPTION + "\nQualifications\nExperience building models in dbt or a similar transformation framework.")
        self.assertEqual(result.outcome, "Confident")
        self.assertNotIn("dbt", result.matched_skills)
        self.assertIn("Alteryx", result.matched_skills)
        self.assertTrue(any(r.transferable for r in result.requirements))

    def test_unrelated_or_does_not_waive_mandatory_aws_and_spark(self):
        result = self.assess(DESCRIPTION + "\nQualifications\nWork with analysts or engineers using AWS and Spark; both technologies are required.")
        self.assertTrue({"AWS", "Spark"} <= set(result.missing_skills))
        self.assertNotEqual(result.outcome, "Confident")

    def test_cloud_example_group_does_not_erase_an_independent_spark_requirement(self):
        _, facts = load_facts(self.engine.workspace, self.engine.db, self.profile.id)
        cloud = facts[0].model_copy(update={"id": "fact_aws", "text": "Built AWS services."})
        result = evaluate(job(descriptionPlain=DESCRIPTION + "\nQualifications\nExperience with cloud platforms such as AWS or Azure and Spark is required."), self.profile, [*facts, cloud], preferences(), clock=lambda: NOW)
        self.assertIn("Spark", result.missing_skills)
        self.assertLess(result.score, self.assess().score)

    def test_azure_never_establishes_specifically_required_aws_or_gcp(self):
        _, facts = load_facts(self.engine.workspace, self.engine.db, self.profile.id)
        cloud = facts[0].model_copy(update={"id": "fact_azure", "text": "Built Azure services."})
        result = evaluate(job(descriptionPlain=DESCRIPTION + "\nQualifications\nExperience with cloud platforms AWS or GCP is required."), self.profile, [*facts, cloud], preferences(), clock=lambda: NOW)
        self.assertLess(result.score, self.assess().score)
        self.assertNotIn("AWS", result.matched_skills)
        self.assertNotIn("GCP", result.matched_skills)

    def test_small_general_tenure_gap_is_stretch_and_never_credited_as_met(self):
        dated = self.profile.model_copy(update={"roles": [self.profile.roles[0].model_copy(update={"dates": "Jan 2023 to Present"})]})
        _, facts = load_facts(self.engine.workspace, self.engine.db, self.profile.id)
        result = evaluate(job(descriptionPlain=DESCRIPTION + "\nQualifications\n4+ years in analytics or a similar technical role."), dated, facts, preferences(), clock=lambda: NOW)
        self.assertLess(result.score, self.assess().score)
        self.assertTrue(any("shorter" in r for r in result.reasons))

    def test_fresh_target_is_not_crowded_out_by_stale_confident_with_limited_capacity(self):
        fresh = Qualification(outcome="Target", score=90, reasons=["fixture"], age_days=2, location_priority=1, freshness="Recent", career_status="Eligible", geography_status="Eligible", eligibility_status="Eligible")
        stale = Qualification(outcome="Confident", score=100, reasons=["fixture"], age_days=90, location_priority=1, freshness="Outside automatic window", career_status="Eligible", geography_status="Eligible", eligibility_status="Eligible")
        self.assertEqual(select_batch([("stale", stale), ("fresh", fresh)], 1), ["stale"])
        self.assertEqual(len(select_batch([("stale", stale), ("fresh", fresh)])),2)

    def test_us_remote_and_known_foreign_remote_are_not_conflated(self):
        result = self.assess(location="Remote Canada", address={}, workplaceType="Remote")
        self.assertEqual(result.outcome, "Rejected")

    def test_dc_punctuation_and_unknown_unrestricted_workplace_do_not_false_reject(self):
        self.assertEqual(self.assess(location="Washington, D.C.").outcome, "Confident")
        self.assertEqual(self.assess(workplaceType=None).outcome, "Confident")

    def test_related_titles_are_discovered_from_actual_engineering_scope(self):
        from ai_job_engine.qualification import relevant_title
        configured = preferences(adjacent_titles=["data analyst"])
        self.assertTrue(relevant_title("Data Analyst", preferences(), "Build SQL data pipelines."))
        self.assertTrue(relevant_title("Data Analyst", configured, "Build SQL data pipelines."))
        self.assertFalse(relevant_title("Data Analyst", configured, "Present business strategy and interview customers."))

    def test_personal_project_does_not_prove_professional_python_requirement(self):
        _, facts = load_facts(self.engine.workspace, self.engine.db, self.profile.id)
        personal = facts[0].model_copy(update={"id": "fact_personal_python", "text": "Built Python tools.", "personal": True})
        result = evaluate(job(descriptionPlain=DESCRIPTION + "\nQualifications\nProfessional experience with Python is required."), self.profile, [*facts, personal], preferences(), clock=lambda: NOW)
        self.assertLess(result.score, self.assess().score)
        self.assertTrue(any("personal-project" in u for u in result.reasons))


class MultiSourceWorkflowTests(unittest.TestCase):
    setUp = fixed_workflow_setup

    def test_stop_inside_paginated_fetch_is_not_recorded_as_source_failure(self):
        def transport(*args, **kwargs):
            self.engine.control_discovery(batch, self.profile.id, "stop")
            return io.BytesIO(json.dumps([lever_posting(i) for i in range(100)]).encode())
        source = PublicJobSources({"lever": LeverSource(transport=transport, is_live=False)})
        spec = SourceSpec(source="lever", board="example", company="Example")
        self.engine.set_search_preferences(self.profile.id, preferences(sources=[spec]))
        batch = self.engine.start_discovery(self.profile.id, source=source)
        summary = self.engine.run_discovery(batch, self.profile.id, source=source)
        self.assertEqual(summary["source_errors"], 0)
        self.assertEqual(summary["processed"], 0)
        self.assertEqual(self.engine.db.discovery_batch(batch, self.profile.id)["status"], "STOPPED")

    def test_multiple_greenhouse_posts_dedup_one_requisition_and_choose_eligible_location(self):
        spec = SourceSpec(source="greenhouse", board="example", company="Example")
        foreign = normalize_greenhouse(greenhouse_posting(1, location={"name": "London, UK"}), spec, NOW)
        eligible = normalize_greenhouse(greenhouse_posting(2), spec, NOW)
        source = FakeSource([foreign, eligible])
        self.engine.set_search_preferences(self.profile.id, preferences(sources=[spec]))
        batch = self.engine.start_discovery(self.profile.id, source=source)
        summary = self.engine.run_discovery(batch, self.profile.id, source=source)
        self.assertEqual(summary["unique_jobs_collected"], 1)
        self.assertEqual(summary["processed"], 1)
        row = self.engine.db.discovery_rows(batch, self.profile.id)[0]
        self.assertEqual(json.loads(row["payload_json"])["source_id"], "2")
        self.assertEqual(summary["qualified"], 1)

    def test_two_ats_boards_with_same_name_do_not_overwrite_recovery_snapshots(self):
        specs = [SourceSpec(board="example", company="Ashby Example"), SourceSpec(source="lever", board="example", company="Lever Example")]
        class Mixed(FakeSource):
            def fetch(inner, spec):
                item = job() if spec.source == "ashby" else normalize_lever(lever_posting(), spec, NOW)
                return FetchResult(jobs=[item], raw_count=1, endpoint="https://example.test/public")
        source = Mixed()
        self.engine.set_search_preferences(self.profile.id, preferences(sources=specs))
        batch = self.engine.start_discovery(self.profile.id, source=source)
        summary = self.engine.run_discovery(batch, self.profile.id, source=source)
        self.assertEqual(summary["boards_succeeded"], 2)
        self.assertEqual(summary["processed"], 2)
        self.assertIsNotNone(self.engine.db.discovery_fetch(batch, "example"))
        self.assertIsNotNone(self.engine.db.discovery_fetch(batch, "lever:example"))

    def test_education_update_preserves_bank_and_historical_search_metadata(self):
        self.engine.set_search_preferences(self.profile.id, preferences())
        batch = self.engine.start_discovery(self.profile.id, source=FakeSource())
        before = self.engine.db.active_evidence(self.profile.id)
        education = [{"degree": "Bachelor of Science in Data Science", "school": "Example University", "location": "Example City", "year": "2023", "gpa": "3.50"}]
        self.engine.set_education(self.profile.id, education)
        self.assertEqual(self.engine.db.profile(self.profile.id).education[0].gpa, "3.50")
        self.assertEqual(before, self.engine.db.active_evidence(self.profile.id))
        self.assertEqual(json.loads(self.engine.db.discovery_batch(batch, self.profile.id)["profile_json"])["education"], [])
        self.assertEqual(profile().education, [])
