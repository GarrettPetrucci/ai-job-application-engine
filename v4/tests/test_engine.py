"""Deterministic tests: never import V1, use private profiles, or call a live model."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from uuid import uuid4

from docx import Document
from openpyxl import load_workbook

from ai_job_engine.config import AISettings, Workspace
from ai_job_engine.database import Database
from ai_job_engine.documents import export_excel
from ai_job_engine.evidence import import_bank, load_facts, parse_bank, retrieve
from ai_job_engine.models import Analysis, Claim, Draft, JobInput, Profile, Requirement, Status
from ai_job_engine.providers import (DemoWriter, DeterministicAnalyzer, OllamaAnalyzer, OpenAIWriter,
                                     ProviderError, request_json, strict_schema)
from ai_job_engine.validation import metrics, validate_analysis, validate_draft
from ai_job_engine.workflow import Engine


PROFILE_ID = "8ddf80e2-445e-46db-b757-a14ca3cff444"
BANK = """Example Applicant — Approved Career Bank
## Example Analytics — SQL Reporting
### What I Built
- Built SQL reports for 20 users and documented the reporting process for business analysts.
### Technologies
- SQL
- Excel
### Ownership
- Independently built SQL queries; a separate team maintained the source tables.
### Goal
- Deploy AWS pipelines for 999 users.
## Example Analytics — Quality Checks
### What I Built
- Created SQL data quality checks for duplicate records and missing values in recurring reports.
### Impact
- Documented the checks and made the validation process repeatable for other analysts.
### Technologies
- SQL
"""


def profile(name="Example Applicant", identifier=PROFILE_ID):
    return Profile(id=identifier, name=name, email="applicant@example.test", roles=[{
        "employer": "Example Analytics", "title": "Data Analyst", "dates": "2023 to Present", "location": "Remote"}])


JOB = JobInput(company="Example Company", title="Reporting Analyst",
               description="Build SQL reporting and data quality checks. Document reusable queries. Excel experience is preferred.")


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.engine = Engine(Workspace(self.home, "dev"))
        self.profile = profile()
        source = self.home / "source.md"
        source.write_text(BANK, encoding="utf-8")
        self.revision = import_bank(self.engine.workspace, self.engine.db, self.profile, source, "Fixture reviewer")
        self.source = source

    def prepare(self, **kwargs):
        return self.engine.prepare(self.profile.id, JOB, writer=DemoWriter(), analyzer=DeterministicAnalyzer(), **kwargs)

    def test_single_job_creates_readable_documents_and_review_state(self):
        app = self.prepare()
        self.assertEqual(app["status"], "NEEDS_REVIEW")
        paths = self.engine.document_paths(app["id"], self.profile.id)
        self.assertEqual(set(paths), {"resume", "cover_letter", "overview"})
        self.assertIn("No employer application was submitted", paths["overview"].read_text(encoding="utf-8"))
        for path in (paths["resume"], paths["cover_letter"]):
            doc = Document(path)
            self.assertTrue(doc.paragraphs)
            self.assertEqual(len(doc.tables), 0)
            self.assertIn("Example Applicant", "\n".join(p.text for p in doc.paragraphs))
        run = self.engine.db.run(app["latest_run_id"], self.profile.id)
        self.assertEqual(run["status"], "COMPLETE")
        self.assertIn("provider_response", json.loads(run["configuration_json"]))
        self.assertEqual(self.source.read_text(encoding="utf-8"), BANK)

    def test_duplicate_does_not_call_provider_or_create_run(self):
        first = self.prepare()
        writer = DemoWriter()
        with patch.object(writer, "write", side_effect=AssertionError("Duplicate called provider")):
            second = self.engine.prepare(self.profile.id, JOB, writer=writer)
        self.assertEqual(first["id"], second["id"])
        with self.engine.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 1)

    def test_retry_preserves_old_artifacts_and_creates_distinct_run(self):
        first = self.prepare()
        old = self.engine.document_paths(first["id"], self.profile.id, readable=False)["resume"]
        before = old.read_bytes()
        second = self.prepare(retry=True)
        self.assertEqual(first["id"], second["id"])
        self.assertNotEqual(first["latest_run_id"], second["latest_run_id"])
        self.assertEqual(old.read_bytes(), before)

    def test_profile_history_and_evidence_are_isolated(self):
        other = profile("Other Applicant", str(uuid4()))
        source = self.home / "other.md"
        source.write_text(BANK.replace("Example Applicant", "Other Applicant"), encoding="utf-8")
        import_bank(self.engine.workspace, self.engine.db, other, source, "Other reviewer")
        app = self.prepare()
        self.assertEqual(self.engine.db.history(other.id), [])
        with self.assertRaisesRegex(ValueError, "belong"):
            self.engine.db.application(app["id"], other.id)
        with self.assertRaises(ValueError):
            self.engine.db.run(app["latest_run_id"], other.id)
        with self.assertRaises(ValueError):
            import_bank(self.engine.workspace, self.engine.db, other, self.source, "Reviewer")
        _, first_facts = load_facts(self.engine.workspace, self.engine.db, self.profile.id)
        _, other_facts = load_facts(self.engine.workspace, self.engine.db, other.id)
        self.assertFalse({f.id for f in first_facts} & {f.id for f in other_facts})

    def test_import_is_idempotent_and_requires_approval(self):
        again = import_bank(self.engine.workspace, self.engine.db, self.profile, self.source, "Reviewer")
        self.assertEqual(again, self.revision)
        self.assertEqual(len(list(self.engine.workspace.path("evidence", self.profile.id).glob("*.md"))), 1)
        with self.assertRaises(ValueError):
            import_bank(self.engine.workspace, self.engine.db, self.profile, self.source, "")

    def test_reusing_an_applicant_id_for_another_name_is_rejected(self):
        other = profile("Different Applicant", self.profile.id)
        source = self.home / "other.md"
        source.write_text(BANK.replace("Example Applicant", "Different Applicant"), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "another name"):
            import_bank(self.engine.workspace, self.engine.db, other, source, "Reviewer")
        self.assertEqual(self.engine.db.profile(self.profile.id).name, self.profile.name)

    def test_new_bank_revision_preserves_previous_source(self):
        self.source.write_text(BANK + "- SQL reporting documentation.\n", encoding="utf-8")
        changed = import_bank(self.engine.workspace, self.engine.db, self.profile, self.source, "Reviewer")
        self.assertNotEqual(changed, self.revision)
        self.assertEqual(len(list(self.engine.workspace.path("evidence", self.profile.id).glob("*.md"))), 2)

    def test_tampered_approved_snapshot_blocks_generation(self):
        path = next(self.engine.workspace.path("evidence", self.profile.id).glob("*.md"))
        path.write_text("tampered", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.prepare()

    def test_goals_are_excluded_from_verified_facts(self):
        _, facts = load_facts(self.engine.workspace, self.engine.db, self.profile.id)
        self.assertNotIn("AWS", " ".join(f.text for f in facts))
        selected = retrieve(facts, DeterministicAnalyzer().analyze(JOB), JOB.description, 1)
        self.assertEqual(len(selected), 1)

    def test_provider_failure_is_saved_and_retry_recovers(self):
        class Broken:
            def write(self, *args):
                raise ProviderError("Service unavailable")
        with self.assertRaises(ProviderError):
            self.engine.prepare(self.profile.id, JOB, writer=Broken())
        app = self.engine.db.history(self.profile.id)[0]
        self.assertEqual(app["status"], "FAILED")
        self.assertIn("Service unavailable", app["error"])
        self.assertEqual(self.engine.document_paths(app["id"], self.profile.id), {})
        recovered = self.prepare(retry=True)
        self.assertEqual(recovered["status"], "NEEDS_REVIEW")

    def test_document_failure_does_not_publish_artifacts(self):
        with patch("ai_job_engine.workflow.create_documents", side_effect=OSError("disk unavailable")):
            with self.assertRaises(OSError):
                self.prepare()
        row = self.engine.db.history(self.profile.id)[0]
        self.assertEqual(row["status"], "FAILED")
        self.assertEqual(self.engine.document_paths(row["id"], self.profile.id), {})

    def test_factual_failure_blocks_word_documents(self):
        class Fabricating(DemoWriter):
            def write(self, *args):
                result = super().write(*args).model_dump()
                result["summary"]["text"] = "Built AWS reports for 999 users."
                return Draft.model_validate(result)
        with self.assertRaisesRegex(ValueError, "validation failed"):
            self.engine.prepare(self.profile.id, JOB, writer=Fabricating())
        row = self.engine.db.history(self.profile.id)[0]
        self.assertEqual(row["status"], "FAILED")
        self.assertFalse(list(self.engine.workspace.path("applications").rglob("*.docx")))
        report = json.loads(row["validation_json"])
        self.assertEqual(report["outcome"], "HARD_FAIL")

    def test_interrupted_run_requires_explicit_recovery(self):
        app_id, _ = self.engine.db.create_application(self.profile.id, JOB)
        self.engine.db.start_run(app_id, self.profile.id, self.revision, {})
        with self.assertRaisesRegex(ValueError, "transition"):
            self.prepare(retry=True)
        self.engine.recover(app_id, self.profile.id)
        self.assertEqual(self.engine.db.application(app_id, self.profile.id)["status"], "FAILED")
        self.assertEqual(self.prepare(retry=True)["status"], "NEEDS_REVIEW")

    def test_state_machine_has_no_submission_state(self):
        app_id, _ = self.engine.db.create_application(self.profile.id, JOB)
        with self.engine.db.connect(transaction=True) as conn:
            with self.assertRaises(ValueError):
                self.engine.db.transition(conn, app_id, Status.READY)
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE applications SET status='SUBMITTED' WHERE id=?", (app_id,))

    def test_review_checks_artifact_integrity(self):
        app = self.prepare()
        paths = self.engine.document_paths(app["id"], self.profile.id)
        paths["resume"].write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.engine.approve(app["id"], self.profile.id, "Reviewer")

    def test_review_marks_ready_only(self):
        app = self.prepare()
        self.engine.approve(app["id"], self.profile.id, "Reviewer")
        self.assertEqual(self.engine.db.application(app["id"], self.profile.id)["status"], "READY")

    def test_review_of_a_superseded_run_is_rejected(self):
        old = self.prepare()
        current = self.prepare(retry=True)
        with self.assertRaisesRegex(ValueError, "changed during review"):
            self.engine.db.approve(old["id"], self.profile.id, "Reviewer", old["latest_run_id"])
        self.assertEqual(self.engine.db.application(current["id"], self.profile.id)["status"], "NEEDS_REVIEW")

    def test_excel_rows_derive_from_database_and_export_is_idempotent(self):
        app = self.prepare()
        path = export_excel(self.engine.workspace, self.engine.db, self.profile.id)
        export_excel(self.engine.workspace, self.engine.db, self.profile.id)
        book = load_workbook(path, read_only=True)
        self.addCleanup(book.close)
        rows = list(book["Applications"].values)
        self.assertEqual(book.sheetnames, ["Discovered Jobs", "Applications"])
        self.assertEqual(len(rows), 1)  # Prepared documents do not establish submission.
        self.assertEqual(self.engine.db.application(app["id"],self.profile.id)["status"], "NEEDS_REVIEW")

    def test_locked_excel_does_not_lose_completed_application(self):
        with patch("ai_job_engine.workflow.export_excel", side_effect=PermissionError("locked")):
            app = self.prepare()
        self.assertEqual(app["status"], "NEEDS_REVIEW")
        self.assertEqual(set(self.engine.document_paths(app["id"], self.profile.id)), {"resume", "cover_letter", "overview"})
        self.assertTrue(export_excel(self.engine.workspace, self.engine.db, self.profile.id).exists())

    def test_job_normalization_and_url_snapshot_conflict(self):
        one, _ = self.engine.db.create_application(self.profile.id, JOB)
        two, created = self.engine.db.create_application(self.profile.id, JOB.model_copy(update={"company": " EXAMPLE COMPANY "}))
        self.assertEqual(one, two)
        self.assertFalse(created)
        urljob = JOB.model_copy(update={"url": "https://example.test/jobs/123"})
        self.engine.db.create_application(self.profile.id, urljob)
        with self.assertRaisesRegex(ValueError, "different saved snapshot"):
            self.engine.db.create_application(self.profile.id, urljob.model_copy(update={"description": "Changed job description with SQL requirements."}))

    def test_concurrent_duplicate_claims_allow_one_run(self):
        app_id, _ = self.engine.db.create_application(self.profile.id, JOB)
        def claim():
            try:
                return self.engine.db.start_run(app_id, self.profile.id, self.revision, {})
            except ValueError:
                return None
        with ThreadPoolExecutor(max_workers=2) as executor:
            result = list(executor.map(lambda _: claim(), range(2)))
        self.assertEqual(sum(bool(r) for r in result), 1)

    def test_production_development_separation(self):
        prod = Engine(Workspace(self.home, "prod"))
        self.assertNotEqual(prod.workspace.database, self.engine.workspace.database)
        self.assertEqual(prod.db.profiles(), [])
        self.assertNotEqual(prod.workspace.path("applications"), self.engine.workspace.path("applications"))
        self.assertNotEqual(prod.workspace.path("config.json"), self.engine.workspace.path("config.json"))
        with self.assertRaises(ValueError):
            self.engine.workspace.path("..", "prod", "applications.sqlite3")
        with self.assertRaises(ValueError):
            Database(self.engine.workspace.database, "prod").initialize()

    def test_import_has_no_home_or_v1_side_effects(self):
        with self.assertRaises(ValueError):
            Workspace(self.home, "staging")
        self.assertFalse((self.home / "prod").exists())


class GroundingTests(unittest.TestCase):
    # Reuse fixture creation, without inheriting/rerunning the workflow test suite.
    setUp = EngineTests.setUp
    def draft_and_facts(self):
        _, facts = load_facts(self.engine.workspace, self.engine.db, self.profile.id)
        return DemoWriter().write(JOB, self.profile, DeterministicAnalyzer().analyze(JOB), facts), facts

    def test_unknown_fact_and_cross_employer_claims_fail(self):
        draft, facts = self.draft_and_facts()
        data = draft.model_dump()
        data["summary"]["fact_ids"] = ["invented"]
        self.assertEqual(validate_draft(Draft.model_validate(data), self.profile, facts).outcome, "HARD_FAIL")
        data = draft.model_dump()
        data["experience"][0]["employer"] = "Invented Employer"
        self.assertEqual(validate_draft(Draft.model_validate(data), self.profile, facts).outcome, "HARD_FAIL")

    def test_metric_units_and_responsibilities_are_enforced(self):
        draft, facts = self.draft_and_facts()
        for text in ("Built SQL reports for 20 teams.", "Managed SQL reporting.", "Built reports using UnknownTool."):
            data = draft.model_dump()
            data["summary"]["text"] = text
            self.assertEqual(validate_draft(Draft.model_validate(data), self.profile, facts).outcome, "HARD_FAIL")

    def test_unowned_facts_fail_even_when_ids_exist(self):
        draft, facts = self.draft_and_facts()
        wrong = [f.model_copy(update={"applicant_id": str(uuid4())}) for f in facts]
        self.assertEqual(validate_draft(draft, self.profile, wrong).outcome, "HARD_FAIL")

    def test_unjustified_two_pages_require_layout_review(self):
        draft, facts = self.draft_and_facts()
        data = draft.model_dump()
        data["page_target"] = 2
        report = validate_draft(Draft.model_validate(data), self.profile, facts)
        self.assertEqual(report.outcome, "REVIEW")
        self.assertTrue(any(i.rule == "PAGE_JUSTIFICATION" and i.severity == "REVIEW" for i in report.issues))

    def test_invented_job_analysis_fails(self):
        analysis = Analysis(requirements=[Requirement(phrase="AWS certification", priority="required")], keywords=["AWS"])
        with self.assertRaises(ValueError):
            validate_analysis(analysis, JOB.description)

    def test_pass_and_review_have_distinct_meanings(self):
        draft, facts = self.draft_and_facts()
        # A long direct source quotation is mechanically grounded. Its repeated
        # use here is solely a validator fixture, not professional writing QA.
        text = facts[0].text
        claims = [Claim(text=text, fact_ids=[facts[0].id]) for _ in range(4)]
        data = draft.model_dump()
        data["letter"] = [c.model_dump() for c in claims]
        report = validate_draft(Draft.model_validate(data), self.profile, facts)
        self.assertEqual(report.outcome, "PASS")
        data["summary"]["text"] = "Built SQL reports and documented reusable reporting."
        self.assertEqual(validate_draft(Draft.model_validate(data), self.profile, facts).outcome, "REVIEW")

    def test_personal_evidence_cannot_become_employment(self):
        draft, facts = self.draft_and_facts()
        personal = facts[0].model_copy(update={"personal": True, "employer": "Personal Projects"})
        self.assertEqual(validate_draft(draft, self.profile, [personal, *facts[1:]]).outcome, "HARD_FAIL")

    def test_metric_lower_bounds_and_approximation_are_not_exact_counts(self):
        self.assertEqual(metrics("200+ orders"), metrics("over 200 orders"))
        self.assertNotEqual(metrics("about 200 orders"), metrics("200 orders"))
        self.assertNotEqual(metrics("200+ orders"), metrics("200 orders"))
        self.assertNotEqual(metrics("1 million records"), metrics("1 billion records"))


class ProviderTests(unittest.TestCase):
    def test_hosted_configuration_is_required_and_no_call_is_made(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ProviderError, "OPENAI_API_KEY"):
                OpenAIWriter(AISettings(), transport=lambda *a, **k: self.fail("Network called")).write(JOB, profile(), None, [])

    def test_hosted_payload_and_completed_response(self):
        fact = parse_bank(BANK, profile(), "revision")[0]
        analysis = DeterministicAnalyzer().analyze(JOB)
        draft = DemoWriter().write(JOB, profile(), analysis, [fact])
        calls = []
        def transport(request, timeout):
            calls.append(json.loads(request.data))
            return io.BytesIO(json.dumps({"status": "completed", "model": "test-model", "output": [{
                "type": "message", "content": [{"type": "output_text", "text": draft.model_dump_json()}]}]}).encode())
        with patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-test-key", "AI_JOB_OPENAI_MODEL": "test-model"}):
            result = OpenAIWriter(AISettings(), transport=transport).write(JOB, profile(), analysis, [fact])
        self.assertEqual(result, draft)
        self.assertFalse(calls[0]["store"])
        self.assertTrue(calls[0]["text"]["format"]["strict"])
        self.assertNotIn("applicant@example.test", calls[0]["input"])

    def test_transport_retries_are_bounded(self):
        calls = []
        def broken(*args, **kwargs):
            calls.append(1)
            raise URLError("offline")
        with self.assertRaises(ProviderError):
            request_json("https://example.test", {}, settings=AISettings(retries=1), transport=broken, sleep=lambda _: None)
        self.assertEqual(len(calls), 2)

    def test_http_error_does_not_leak_response_body_or_key(self):
        def denied(*args, **kwargs):
            raise HTTPError("https://example.test", 401, "secret-test-key", {}, io.BytesIO(b"secret-test-key"))
        with self.assertRaises(ProviderError) as error:
            request_json("https://example.test", {}, settings=AISettings(), key="secret-test-key", transport=denied)
        self.assertNotIn("secret-test-key", str(error.exception))

    def test_ollama_incomplete_response_is_rejected(self):
        def transport(*args, **kwargs):
            return io.BytesIO(b'{"done":false,"response":"{}"}')
        with self.assertRaises(ProviderError):
            OllamaAnalyzer(AISettings(), transport=transport).analyze(JOB)

    def test_strict_schema_has_all_properties_required(self):
        schema = strict_schema(Draft)
        self.assertEqual(set(schema["required"]), set(schema["properties"]))
        self.assertNotIn("default", json.dumps(schema))


if __name__ == "__main__":
    unittest.main()
