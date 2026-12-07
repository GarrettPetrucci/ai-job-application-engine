from hashlib import sha256
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen

from docx import Document

from ai_job_engine.database import Database
from ai_job_engine.demo import run_demo, synthetic_profile
from ai_job_engine.discovery import canonical_url, plain_description
from ai_job_engine.evidence import parse_bank
from ai_job_engine.models import Draft
from ai_job_engine.providers import strict_schema
from ai_job_engine.review import make_server


class ReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = TemporaryDirectory(prefix="aje-tests-")
        cls.addClassCleanup(cls.directory.cleanup)
        cls.root = Path(cls.directory.name) / "fixture"
        with patch("socket.create_connection", side_effect=AssertionError("Unexpected connection")),              patch("socket.getaddrinfo", side_effect=AssertionError("Unexpected DNS")),              patch("socket.socket", side_effect=AssertionError("Unexpected socket")):
            cls.result = run_demo(cls.root)
        cls.db = Database(cls.root / "dev/fixture.sqlite3")

    def test_replay_counts_and_filtering(self):
        self.assertEqual(self.result["intake"], {
            "input_rows": 7, "normalized": 5, "duplicates": 1, "retained_observations": 4,
            "unlisted": 1, "malformed": 1, "unique_jobs": 3,
        })
        self.assertEqual(self.result["network_requests"], 0)

    def test_no_live_state_tables_or_rows(self):
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT name FROM environment").fetchone()[0], "fixture")
            self.assertEqual(conn.execute("SELECT mode,status FROM discovery_batches").fetchone()[:], ("test", "COMPLETED"))
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertFalse(conn.execute("PRAGMA foreign_key_check").fetchall())
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertFalse(tables.intersection({"employer_sessions", "confirmed_submissions", "applicant_answers"}))

    def test_same_source_id_retains_altered_observation_without_rewriting_saved_job(self):
        with self.db.connect() as conn:
            job = conn.execute("SELECT id,description FROM jobs WHERE company='Copper Finch Systems'").fetchone()
            observations = conn.execute("SELECT payload_json FROM job_observations WHERE job_id=?", (job["id"],)).fetchall()
        self.assertEqual(len(observations), 2)
        self.assertIn("Implement data quality checks.", job["description"])
        self.assertTrue(any("Monitor data quality checks." in row[0] for row in observations))

    def test_qualification_links_to_selected_facts_and_keeps_unknown_gaps(self):
        results = {row["source"]: row["result"] for row in self.result["jobs"]}
        ashby = results["ashby"]
        self.assertGreater(ashby["score"], results["lever"]["score"])
        self.assertIn("SQL", ashby["matched_skills"])
        self.assertIn("Airflow", ashby["missing_skills"])
        cited = {fact for requirement in ashby["requirements"] for fact in requirement["fact_ids"]}
        self.assertTrue(cited)
        selected = {fact["id"] for fact in self.result["package"]["selected_facts"]}
        self.assertTrue(cited <= selected)
        self.assertIn("dbt", results["greenhouse"]["missing_skills"])
        self.assertIn("Kubernetes", results["lever"]["missing_skills"])

    def test_validated_publication_records_both_docx_hashes(self):
        package = self.result["package"]
        self.assertEqual(package["outcome"], "PASS")
        self.assertEqual(package["status"], "NEEDS_REVIEW")
        self.assertEqual({item["kind"] for item in package["documents"]}, {"resume", "cover_letter"})
        for item in package["documents"]:
            path = self.root / "dev" / item["relative_path"]
            self.assertEqual(sha256(path.read_bytes()).hexdigest(), item["sha256"])
            self.assertEqual(Document(path).core_properties.author, "Example Applicant")

    def test_unsupported_claim_cannot_inherit_supported_citation(self):
        package = self.result["package"]
        self.assertEqual(package["rejected_outcome"], "HARD_FAIL")
        self.assertTrue({"METRIC", "TECHNOLOGY"} <= {issue["rule"] for issue in package["rejected_issues"]})

    def test_model_request_schema_excludes_contact_information(self):
        package = self.result["package"]
        self.assertGreater(package["schema_field_count"], 4)
        self.assertFalse(package["request_has_contact"])
        self.assertTrue(all(fact["status"] == "completed" for fact in package["selected_facts"]))

    def test_owner_scoped_reads(self):
        with self.db.connect() as conn:
            app_id, run_id = conn.execute("SELECT id,latest_run_id FROM applications").fetchone()
        with self.assertRaisesRegex(ValueError, "does not belong"):
            self.db.application(app_id, "different-applicant")
        with self.assertRaisesRegex(ValueError, "ownership"):
            self.db.documents(run_id, "different-applicant")

    def test_transaction_rolls_back_incomplete_publication(self):
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db.connect(transaction=True) as conn:
                conn.execute("INSERT INTO environment VALUES ('temporary')")
                conn.execute("INSERT INTO documents VALUES ('missing-run','resume','bad','bad')")
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT name FROM environment").fetchall()[0][0], "fixture")
            self.assertEqual(conn.execute("SELECT count(*) FROM environment").fetchone()[0], 1)

    def test_run_refuses_reuse_of_existing_state_directory(self):
        with self.assertRaisesRegex(ValueError, "new fixture"):
            run_demo(self.root)

    def test_loopback_review_serves_two_read_only_pages(self):
        with make_server(self.result) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                host = f"http://127.0.0.1:{server.server_port}"
                for route, expected in [("/", "Normalized postings"), ("/grounding", "HARD FAIL")]:
                    with urlopen(host + route, timeout=4) as response:
                        self.assertIn("default-src 'none'", response.headers["Content-Security-Policy"])
                        self.assertIn(expected, response.read().decode())
                with self.assertRaises(HTTPError) as error:
                    urlopen(host + "/missing", timeout=4)
                self.assertEqual(error.exception.code, 404)
            finally:
                server.shutdown()
                thread.join(timeout=5)


class ContractTests(unittest.TestCase):
    def test_canonical_urls_drop_tracking_and_normalize_board_host(self):
        self.assertEqual(canonical_url("https://boards.greenhouse.io/demo/jobs/2?utm_source=feed#mark"),
                         "https://job-boards.greenhouse.io/demo/jobs/2")

    def test_canonical_urls_reject_credentials(self):
        with self.assertRaises(ValueError):
            canonical_url("https://user:pass@example.test/form")

    def test_encoded_html_is_normalized_and_script_text_dropped(self):
        self.assertEqual(plain_description({"descriptionHtml": "&lt;p&gt;One&lt;/p&gt;&lt;script&gt;Hidden&lt;/script&gt;"}), "One")

    def test_evidence_import_requires_matching_owner(self):
        with self.assertRaisesRegex(ValueError, "owner"):
            parse_bank("# Another Applicant - Synthetic Evidence", synthetic_profile(), "fixture")

    def test_strict_schema_recurses_to_claims(self):
        schema = strict_schema(Draft)
        self.assertEqual(set(schema["required"]), set(schema["properties"]))
        self.assertFalse(schema["additionalProperties"])
        self.assertFalse(schema["$defs"]["Claim"]["additionalProperties"])


if __name__ == "__main__":
    unittest.main()
